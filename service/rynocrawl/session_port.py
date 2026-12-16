"""The session port on SESSION_PORT: who may open a session, the endpoints that
drive one, and the reaper that closes idle ones.
"""

import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import stat
import time

from aiohttp import web

from . import session_scan
from .api import unattended
from .base import ApiError, first_line, log, log_line, network_list, remote_ip, span, whole, write_json
from .body import url_shape
from .browser import holder, sessions
from .gate import note
from .loading import token
from .session import (
    ACTION_TIMEOUT_MS,
    GOTO_TIMEOUT_MS,
    KEY_S,
    NAV_TIMEOUT_MS,
    REPLY_S,
    SESSION_ACTION_MAX_S,
    SESSION_MAX_TABS,
    STOPPED_S,
    WAIT_OUT_S,
    Session,
    account_path,
)
from .actions import ACTIONS, Failed


SESSION_PORT = whole("SESSION_PORT", 0, 0, 65535)


SESSION_IDLE_S = whole("SESSION_IDLE_S", 300, 30, 30 * 86400)


SESSION_MAX_S = whole("SESSION_MAX_S", 1800, 60, 30 * 86400)


# How many sessions one token may have open at once. Each client holds the id of
# its own; one a client lost idles out.
SESSION_MAX_PER_CALLER = whole("SESSION_MAX_PER_CALLER", 3, 1, 1000)


# The longest each step of an action may take, in seconds, from the timeouts the
# steps themselves run under. An action is stopped at the sum of its steps plus
# MARGIN_S, and never later than LIMIT_S, so a page or a browser that stops
# answering cannot hold a session's lock, and its caller, for ever.
STEP_S = ACTION_TIMEOUT_MS / 1000


# A load: its turn at the Pacer and the load, a failure's error page, then a
# challenge waited out and the settle.
LOAD_S = GOTO_TIMEOUT_MS / 1000 + 2 + WAIT_OUT_S


# What follows an action that may have navigated: settle() waits for the load
# to start, then for it to finish, then a load's own waits.
SETTLE_S = 0.6 + LOAD_S + NAV_TIMEOUT_MS / 1000


# The reply: a snapshot tried twice.
STATE_S = 2 * STEP_S + 1


LAUNCH_S = 60  # a browser launched for the first session after a restart


MARGIN_S = 5


# Where every action and every open is stopped at the latest. What is left of
# SESSION_ACTION_MAX_S is for saying so.
LIMIT_S = SESSION_ACTION_MAX_S - STOPPED_S


# Sessions being closed after their caller was answered, held until done.
closing: set[asyncio.Task] = set()


NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def parse_callers(text):
    """SESSION_CALLERS: name:mode:sha256-of-token, space separated; mode is act or browse.

    A malformed entry is logged and left out rather than stopping the service,
    because scrapes share this process: a bad entry shuts out only its caller.
    """
    callers = {}
    for item in text.split():
        name, _, rest = item.partition(":")
        mode, _, digest = rest.partition(":")
        if (
            not NAME.fullmatch(name)
            or mode not in ("act", "browse")
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            log.warning("SESSION_CALLERS: %r is not name:act|browse:<sha256 hex>; left out", name)
            continue
        callers[name] = (mode, digest)
    return callers


SESSION_CALLERS = parse_callers(os.environ.get("SESSION_CALLERS", ""))


SESSION_SOURCES = network_list("SESSION_SOURCES")


ENDED_KEPT = 200


# id -> (caller, why) of the last ENDED_KEPT sessions closed, to say why an id is gone.
ended: dict[str, tuple[str, str]] = {}


def bound(name, body):
    """Seconds the action name may take with this body, its reply and the margin included."""
    if name in ("navigate", "back"):
        own = LOAD_S
    elif name in ("type", "type_secret"):
        text = body.get("text")
        own = 4 * STEP_S + (len(text) if isinstance(text, str) else 0) * KEY_S + SETTLE_S
    elif name in ("click", "press", "select", "scroll"):
        own = 2 * STEP_S + SETTLE_S
    elif name == "wait":
        ms = body.get("ms")
        own = (ms if isinstance(ms, int) and 0 <= ms <= 30000 else 10000) / 1000 + STEP_S
    else:  # snapshot, tabs, screenshot, and any action added without a bound of its own
        own = 3 * STEP_S
    return min(own + STATE_S + MARGIN_S, LIMIT_S)


def close_after(s, why):
    """Close a session without making its caller wait: it is out of the list at once, and
    its context, which may no longer answer, is closed behind the reply."""
    sessions.pop(s.id, None)
    task = asyncio.ensure_future(close_session(s, why))
    closing.add(task)
    task.add_done_callback(closing.discard)


async def within(s, work, limit):
    """Run work for at most limit seconds, its own waits told to end in time for the reply."""
    s.until = time.monotonic() + limit - REPLY_S
    try:
        return await asyncio.wait_for(work, limit)
    finally:
        s.until = None


def ages(s, now=None):
    now = time.monotonic() if now is None else now
    return {"age": int(now - s.opened), "idle": int(now - s.used)}


def limits():
    """This service's session limits, in every session reply, so a client quotes
    the ones in force and never its own idea of the defaults."""
    return {
        "idleS": SESSION_IDLE_S,
        "maxS": SESSION_MAX_S,
        "perToken": SESSION_MAX_PER_CALLER,
        "actionS": SESSION_ACTION_MAX_S,
        "maxTabs": SESSION_MAX_TABS,
    }


def open_for(caller):
    """The caller's open sessions, oldest first."""
    return sorted((s for s in sessions.values() if s.caller == caller), key=lambda s: s.opened)


def listed(mine):
    """Each session's age and idle time in words, never its id: a client learns only that
    others exist."""
    now = time.monotonic()
    return "; ".join("one %ds old and idle for %ds" % (now - s.opened, now - s.used) for s in mine)


async def close_session(s, why):
    """Close a session, keeping its cookies only when it was opened for a named account."""
    if s.closed:
        return False
    s.closed = True
    sessions.pop(s.id, None)
    ended[s.id] = (s.caller, why)
    while len(ended) > ENDED_KEPT:
        del ended[next(iter(ended))]
    saved = False
    if s.context is not None:
        if s.account and s.alive():
            try:
                path = account_path(s.caller, s.account)
                # Cookies that log a caller in: the directory is its owner's alone.
                # makedirs' mode is cut by the umask and leaves a directory that
                # exists as it is, so chmod sets it either way.
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                os.chmod(os.path.dirname(path), stat.S_IRWXU)
                write_json(path, await asyncio.wait_for(s.context.storage_state(), STEP_S))
                saved = True
            except Exception as exc:
                log.warning("session %s: could not save account %s: %s", s.tag, s.account, log_line(exc))
        # A context whose browser died is already gone, and one that hangs is left to it.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(s.context.close(), STEP_S)
    await s.guard.close()
    log.info("session %s closed after %ds: %s", s.tag, time.monotonic() - s.opened, why)
    # Its loads aged the browser, which could not be relaunched while it was open.
    holder.session_closed()
    return saved


def authorize(request):
    """(caller, mode) for a request from an allowed address with a known token."""
    source = remote_ip(request)
    if source is None or not any(source in net for net in SESSION_SOURCES):
        raise ApiError(403, "%s may not use sessions; SESSION_SOURCES says who may" % request.remote)
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "a bearer token is required")
    digest = hashlib.sha256(token.strip().encode()).hexdigest()
    for name, (mode, want) in SESSION_CALLERS.items():
        if hmac.compare_digest(digest, want):
            return name, mode
    raise ApiError(401, "unknown token")


async def read_body(request):
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except Exception:
        raise ApiError(400, "the body must be JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "the body must be a JSON object")
    return body


def find(caller, sid):
    """The caller's open session sid. Another token's id answers as one that never was."""
    if not isinstance(sid, str) or not sid:
        raise ApiError(404, "no open session (no id given)")
    s = sessions.get(sid)
    if s is not None and s.caller == caller and not s.closed:
        return s
    last = ended.get(sid)
    if last and last[0] == caller:
        raise ApiError(404, "session %s has closed: %s" % (sid, last[1]))
    raise ApiError(404, "no open session %s" % sid[:40])


@web.middleware
async def api_errors(request, handler):
    try:
        return await handler(request)
    except ApiError as exc:
        if exc.status in (401, 403):
            # Who was refused: a missing or unknown token, a source outside
            # SESSION_SOURCES, a browse token asked to type a secret. The rest are
            # answers an agent reads and acts on. One line a minute for each
            # refusal and caller, so "unknown token" is never held behind "no token".
            note(request, exc, key=(str(exc), request.remote), face="session API")
        return web.json_response(exc.body, status=exc.status)
    except web.HTTPException:
        raise
    except Exception as exc:
        log.warning("session API %s failed: %s", token(request.path), log_line(exc))
        return web.json_response({"error": first_line(exc)}, status=500)


async def session_open(request):
    caller, mode = authorize(request)
    body = await read_body(request)
    url, account = body.get("url"), body.get("account")
    if url is not None and not url_shape(url):
        raise ApiError(400, "`url` must be an http or https URL to a dotted host name or an IP address")
    if account is not None and (not isinstance(account, str) or not NAME.fullmatch(account)):
        raise ApiError(400, "`account` is a short lowercase name: letters, digits and hyphens")
    mine = open_for(caller)
    same = [s for s in mine if account and s.account == account]
    if same:
        raise ApiError(
            409,
            "account %s is already open in a session of %s's, %s; two would overwrite "
            "each other's cookies" % (account, caller, listed(same)[4:]),
            sessions=[ages(s) for s in same],
            limits=limits(),
        )
    if len(mine) >= SESSION_MAX_PER_CALLER:
        raise ApiError(
            409,
            "%s has %d sessions open, the most one token may have: %s. Each client closes "
            "its own, and an idle one closes after %s"
            % (caller, len(mine), listed(mine), span(SESSION_IDLE_S)),
            sessions=[ages(s) for s in mine],
            limits=limits(),
        )
    s = Session(caller, mode, account)
    # Listed before its browser is asked for, and with no await between: the
    # browser is not recycled while a session is listed, so one that is still
    # starting cannot lose it. close_session takes it out again if start fails.
    sessions[s.id] = s
    log.info("session %s opened (%s%s)", s.tag, mode, ", account " + account if account else "")
    try:
        async with s.lock:
            limit = min(LAUNCH_S + LOAD_S + STATE_S + MARGIN_S, LIMIT_S)
            reply = await within(s, first_page(s, url, unattended(request)), limit)
    except TimeoutError:
        close_after(s, "it did not open in time")
        raise ApiError(504, "the session did not open in %ds, and was closed" % limit) from None
    except BaseException:
        close_after(s, "it failed to open")
        raise
    s.used = time.monotonic()
    return web.json_response({**reply, "limits": limits()})


async def first_page(s, url, cut):
    await s.start(url)
    if url:
        await s.goto(s.current, url)
    return await s.state(snapshot=bool(url), cut=cut)


async def session_close(request):
    caller, _ = authorize(request)
    body = await read_body(request)
    s = find(caller, body.get("id"))
    saved = await close_session(s, "closed by %s" % caller)
    return web.json_response({"closed": s.id, "saved": saved})


async def session_get(request):
    caller, _ = authorize(request)
    mine = open_for(caller)
    if not mine:
        last = [(sid, why) for sid, (who, why) in ended.items() if who == caller]
        raise ApiError(404, "no open session" + (": %s %s" % last[-1] if last else ""))
    if len(mine) > 1:
        raise ApiError(
            409,
            "%d sessions are open; each client closes its own" % len(mine),
            sessions=[ages(s) for s in mine],
            limits=limits(),
        )
    s = mine[0]
    # The session's lock is not taken, so that a session in the middle of an
    # action still answers. What this caller is shown is this call's own.
    cut = unattended(request)
    try:
        state = await asyncio.wait_for(s.state(snapshot=False, drain=False, cut=cut), STATE_S)
    except TimeoutError:
        raise ApiError(504, "the session's page did not answer in time", id=s.id, **ages(s)) from None
    return web.json_response({**state, **ages(s), "limits": limits()})


async def session_list(request):
    """How many sessions the token has open and how old and idle each is. No ids: a
    client that lost its own waits for it to idle out."""
    caller, _ = authorize(request)
    return web.json_response(
        {"sessions": [ages(s) for s in open_for(caller)], "max": SESSION_MAX_PER_CALLER, "limits": limits()}
    )


async def session_action(request):
    name = request.match_info["action"]
    if name not in ACTIONS:
        raise ApiError(404, "no action %s; the actions are %s" % (name, ", ".join(sorted(ACTIONS))))
    caller, _ = authorize(request)
    body = await read_body(request)
    cut = unattended(request)
    if cut and name == "screenshot":
        # An image cannot be screened for prompt injection or cut, and a model that
        # reads it reads text the snapshot never carried.
        raise ApiError(
            403,
            "a screenshot is not offered to a caller that runs unattended "
            "(UNATTENDED_CALLERS), since an image cannot be screened for prompt injection; "
            "the snapshot carries the page's text",
            code="SCREENSHOT_REFUSED",
        )
    s = find(caller, body.get("id"))
    async with s.lock:
        if s.closed:
            find(caller, s.id)
        s.used = time.monotonic()
        limit = bound(name, body)
        try:
            reply = await within(s, acted(s, name, body, caller, cut), limit)
        except TimeoutError:
            await stopped(s, name, limit, cut)
        s.used = time.monotonic()
    return web.json_response(reply)


async def acted(s, name, body, caller, cut):
    """Run one action and build its reply. cut is set for a caller no human watches."""
    try:
        extra = await ACTIONS[name](s, body) or {}
    except ApiError:
        raise
    except Failed as exc:
        raise ApiError(422, str(exc), **(await s.state(snapshot=False, cut=cut))) from None
    except Exception as exc:
        if s.closed:
            find(caller, s.id)
        if not s.alive():
            await close_session(s, "the browser restarted under it")
            raise ApiError(410, "the browser restarted and the session went with it; open another") from None
        # Masked before it is shortened, so a cut never leaves half a secret.
        why = first_line(s.scrub(str(exc)))
        state = await s.state(snapshot=False, cut=cut)
        raise ApiError(422, "%s failed: %s" % (name, why), **state) from None
    reply = await s.state(snapshot=bool(body.get("snapshot", True)) and name != "screenshot", cut=cut)
    reply.update(extra)
    session_scan.scan_tabs(reply, cut)
    return reply


async def stopped(s, name, limit, cut):
    """Answer for an action that ran past its bound. The session stays if its page still
    answers; one that does not is closed, since nothing more can be done with it.

    Stopping the action stops only this side of it: the browser goes on with a
    load the action started. So the session's tabs are told to stop loading
    before the session's lock is let go, or the page would move under the next
    action, or under no action at all."""
    log.warning("session %s: %s was stopped after %ds", s.tag, name, limit)
    try:
        async with asyncio.timeout(STOPPED_S):
            await s.halt()
            state = await s.state(snapshot=False, cut=cut)
    except Exception:
        close_after(s, "its page stopped answering")
        raise ApiError(
            504,
            "%s did not finish in %ds and the page stopped answering; the session was closed" % (name, limit),
        ) from None
    raise ApiError(
        504, "%s did not finish in %ds and was stopped; the session is still open" % (name, limit), **state
    )


async def reap():
    """Close sessions left idle for SESSION_IDLE_S, and any older than SESSION_MAX_S."""
    while True:
        await asyncio.sleep(10)
        now = time.monotonic()
        for s in list(sessions.values()):
            try:
                if now - s.opened > SESSION_MAX_S:
                    await close_session(s, "it reached the limit of %s" % span(SESSION_MAX_S))
                elif now - s.used > SESSION_IDLE_S and not s.lock.locked():
                    await close_session(s, "it was idle for %s" % span(SESSION_IDLE_S))
            except Exception as exc:
                log.warning("reaper: %s", log_line(exc))


def session_app():
    app = web.Application(client_max_size=64 * 1024, middlewares=[api_errors])
    app.router.add_get("/session", session_get)
    app.router.add_get("/sessions", session_list)
    app.router.add_post("/session/open", session_open)
    app.router.add_post("/session/close", session_close)
    app.router.add_post("/session/{action}", session_action)
    return app
