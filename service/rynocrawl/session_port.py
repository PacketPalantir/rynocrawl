"""The session port on SESSION_PORT: who may open a session, the endpoints that
drive one, the agent's side of a handoff, and the reaper that closes idle ones.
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

from . import handoff, session_scan, tls
from .api import API_BODY_MAX, root_reply, v2_app
from .callers import unattended
from .base import (
    ApiError,
    first_line,
    log,
    log_line,
    network_list,
    registrable_domain,
    remote_ip,
    span,
    whole,
    write_json,
)
from .body import url_shape
from .browser import holder, sessions
from .gate import note
from .handoff_settings import caller_names
from .loading import CHALLENGE_STATUS, finishable
from .outcomes import token
from .pacing import named, pacer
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
# its own. One whose id a client lost can be closed by its opening name, or idles out.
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


LAUNCH_S = 60  # an open's wait for a browser that died, aged out or loads nothing to be relaunched


MARGIN_S = 5


# Where every action and every open is stopped at the latest. The STOPPED_S left of
# SESSION_ACTION_MAX_S are for the answer.
LIMIT_S = SESSION_ACTION_MAX_S - STOPPED_S


# Sessions being closed after their caller was answered, held until done.
closing: set[asyncio.Task] = set()


# (caller, account) of each session that is closing and has not saved its account yet.
# One opened now would start from the cookies before the save, and write them over
# it at its own close.
saving: set[tuple[str, str]] = set()


NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


# The name a client gives one open, to close the session by when the answer is lost.
OPENING = re.compile(r"[A-Za-z0-9_-]{16,64}")


def parse_callers(text):
    """SESSION_CALLERS: name:mode:sha256-of-token, space separated; mode is act or browse.

    A malformed entry is logged and left out rather than stopping the service,
    because scrapes share this process: a bad entry shuts out only its caller.
    The log names it by its place, since any part of it may be a pasted token.
    """
    callers = {}
    for number, item in enumerate(text.split(), 1):
        name, _, rest = item.partition(":")
        mode, _, digest = rest.partition(":")
        if (
            not NAME.fullmatch(name)
            or mode not in ("act", "browse")
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            log.warning("SESSION_CALLERS: entry %d is not name:act|browse:<sha256 hex>; left out", number)
            continue
        callers[name] = (mode, digest)
    return callers


SESSION_CALLERS = parse_callers(os.environ.get("SESSION_CALLERS", ""))


SESSION_SOURCES = network_list("SESSION_SOURCES")


# The tokens that may also use the /v2 API, on this port and over its TLS, by name. It is
# a grant of its own: the API searches, calls the json format's model and loads pages with
# the cookies that scrapes share, and a session does none of these.
API_CALLERS = caller_names("API_CALLERS")


# How often a /v2 call on this port checks that its caller is still there, in seconds.
HUNG_UP_S = 1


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


def unlist(s):
    """Take s off the list of open sessions. The browser stays until close_session() is done.
    Its account can be opened again once close_session() has saved it."""
    if sessions.pop(s.id, None) is not None:
        holder.session_leaving(s.id)
        if s.account:
            saving.add((s.caller, s.account))


def close_after(s, why):
    """Close a session without making its caller wait: it is out of the list at once, and
    its context, which may no longer answer, is closed behind the reply."""
    unlist(s)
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
    unlist(s)
    ended[s.id] = (s.caller, why)
    while len(ended) > ENDED_KEPT:
        del ended[next(iter(ended))]
    try:
        try:
            # Its handoff ends with it: the link, the cookie and the person's socket go
            # before the context does.
            try:
                await handoff.close_for(s)
            except Exception as exc:
                log.warning("session %s: its handoff did not end cleanly: %s", s.tag, log_line(exc))
            saved = await save_account(s)
        finally:
            # The account is free from here on, whether or not the save went through. This is
            # the one place that frees it: by the time the context is closed, another session
            # may have opened the account and be saving it.
            saving.discard((s.caller, s.account))
        if s.context is not None:
            # A context whose browser died is already gone, and one that hangs is left to it.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(s.context.close(), STEP_S)
        await s.guard.close()
        log.info("session %s closed after %ds: %s", s.tag, time.monotonic() - s.opened, why)
    finally:
        # Its loads aged the browser, which could not be relaunched while it was open.
        holder.session_closed(s.id)
    return saved


async def save_account(s):
    """Keep a closing session's cookies for its named account. Whether they were kept."""
    if s.context is None or not s.account or not s.alive():
        return False
    try:
        path = account_path(s.caller, s.account)
        # Cookies that log a caller in: the directory is its owner's alone.
        # makedirs' mode is cut by the umask and leaves a directory that
        # exists as it is, so chmod sets it either way.
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        os.chmod(os.path.dirname(path), stat.S_IRWXU)
        write_json(path, await asyncio.wait_for(s.context.storage_state(), STEP_S))
    except Exception as exc:
        log.warning("session %s: could not save account %s: %s", s.tag, s.account, log_line(exc))
        return False
    return True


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


def authorize_api(request):
    """authorize(), for a token API_CALLERS names."""
    caller, _ = authorize(request)
    if caller not in API_CALLERS:
        raise ApiError(
            403, "%s may not use the API here; API_CALLERS says who may" % caller, code="API_REFUSED"
        )


@web.middleware
async def api_door(request, handler):
    """Lets a token API_CALLERS names through to /v2, and stops the call when the caller hangs up.

    On the API's own port aiohttp stops a handler whose caller is gone. On this one it does
    not, because a session's action runs to its end (main.on_startup), and a crawl would go
    on loading pages for nobody."""
    authorize_api(request)
    work = asyncio.ensure_future(handler(request.clone(client_max_size=API_BODY_MAX)))
    try:
        while not work.done():
            await asyncio.wait({work}, timeout=HUNG_UP_S)
            if request.transport is None:
                work.cancel()
    finally:
        work.cancel()
    # Nobody reads the answer to a call that was stopped.
    return web.Response(status=499) if work.cancelled() else work.result()


async def service_root(request):
    """GET / as the API answers it, for a client that reaches the service on this port alone.
    The token is the caller's key here, so API_KEYS is not asked."""
    authorize_api(request)
    return await root_reply(True)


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


def find_opening(caller, opening):
    """The caller's open session that was opened with this name. A client whose open got no
    answer has no id to close it by, and the token's other sessions are not its own."""
    for s in open_for(caller):
        if s.opening is not None and s.opening == opening:
            return s
    raise ApiError(404, "no open session was opened with that name", code="NO_SUCH_OPENING")


@web.middleware
async def api_errors(request, handler):
    try:
        return await handler(request)
    except ApiError as exc:
        if exc.status in (401, 403):
            # Every 401 and 403 is logged, and no other refusal: the rest are answers an
            # agent reads and acts on. One line a minute for each message and address,
            # so "unknown token" is never held behind "no token".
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
    url, account, opening = body.get("url"), body.get("account"), body.get("opening")
    if url is not None and not url_shape(url):
        raise ApiError(400, "`url` must be an http or https URL to a dotted host name or an IP address")
    if account is not None and (not isinstance(account, str) or not NAME.fullmatch(account)):
        raise ApiError(400, "`account` is a short lowercase name: letters, digits and hyphens")
    if opening is not None and (not isinstance(opening, str) or not OPENING.fullmatch(opening)):
        raise ApiError(400, "`opening` is 16 to 64 letters, digits, hyphens and underscores")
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
    if (caller, account) in saving:
        raise ApiError(
            409,
            "account %s is still being saved by a session of %s's that is closing; try again in "
            "a few seconds" % (account, caller),
            code="ACCOUNT_SAVING",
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
    s.opening = opening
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
    if body.get("id") is None and body.get("opening") is not None:
        s = find_opening(caller, body["opening"])
    else:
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
    h = handoff.latest(s)
    told = {"handoff": h.described()} if h is not None else {}
    if s.unswept or (h is not None and h.live):
        # Nothing of the page. While a person holds the session, where they are
        # and what the page is titled are theirs until the handoff's end has
        # masked what they typed. After an end whose sweep failed, the page may
        # hold it unmasked.
        return web.json_response({"id": s.id, **ages(s), **told, "limits": limits()})
    if not s.alive() and not s.lock.locked():
        await gone(s)
    # The session's lock is not taken, so that a session in the middle of an
    # action still answers. What this caller is shown is this call's own.
    cut = unattended(request)
    try:
        state = await asyncio.wait_for(s.state(snapshot=False, drain=False, cut=cut), STATE_S)
    except TimeoutError:
        raise ApiError(504, "the session's page did not answer in time", id=s.id, **ages(s)) from None
    return web.json_response({**state, **ages(s), **told, "limits": limits()})


async def session_list(request):
    """How many sessions the token has open and how old and idle each is. No ids: a
    client that lost its own closes it by its opening name."""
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
    handed_off(s)
    if s.lock.locked():
        # Waiting would put this action's whole bound after the other's, past
        # SESSION_ACTION_MAX_S from its request. Its client would give up on it
        # first. The service would then click or submit for nobody.
        raise ApiError(
            409,
            "another call on this session is still running; wait for its answer, then send this one",
            code="SESSION_BUSY",
            id=s.id,
        )
    async with s.lock:
        if s.closed:
            find(caller, s.id)
        # Again, for an action that queued for the lock behind a handoff call.
        handed_off(s)
        if not s.alive():
            # Its browser died, and may have been relaunched since. A navigate,
            # back, snapshot or tabs on a dead context raises nothing, so acted()
            # would answer 200 for it.
            await gone(s)
        s.used = time.monotonic()
        limit = bound(name, body)
        try:
            reply = await within(s, acted(s, name, body, caller, cut), limit)
        except TimeoutError:
            await stopped(s, name, limit, cut)
        s.used = time.monotonic()
    return web.json_response(reply)


def way_on(s):
    """What an agent can do when its session's page could not be checked. A bot wall's
    challenge is often such a page, and its wall note is withheld with the rest,
    so a page a handoff could still clear is named here: from the Pacer, the
    response's status and headers and the tab's address, and nothing the page
    says. A plain 429 or 503 is no such page (loading.finishable)."""
    page = s.current
    if page is not None and page.url.startswith("http") and s.may_hand_off():
        site, doc = registrable_domain(page.url), s.docs.get(page)
        left = pacer.held_left(site, s.id)
        walled = doc is not None and doc.status in CHALLENGE_STATUS and finishable(doc, None)
        if (left or walled) and pacer.handoff_can_hold(site, s.id):
            return "%s reads as a bot wall: ask for a handoff with view vnc%s, or navigate elsewhere" % (
                named(site),
                " within %ds" % left if left else "",
            )
    return "Ask again, navigate elsewhere, or close the session and open another"


async def swept_or_refused(s):
    """Run the sweep on a session that needs it, and refuse to go on when it fails.

    A session whose last handoff ended with its fields unread (Session.unswept)
    may hold what the person typed unmasked. Each action tries the sweep
    again, and the first that succeeds lets the session go on. GET /session
    runs no sweep, and returns nothing of the page of such a session.

    On a session a person has typed into (handoff.typed_into), a document that
    came since the last sweep may hold a field the browser filled again with
    what they typed. The sweep runs before each action, since a page can load
    itself again between two of them and the action would then edit a field
    nothing watches, and before each reply, for what the action itself
    brought. A sweep that fails withholds the page, as one that fails at a
    handoff's end does. A session whose browser is gone is left to say so
    itself."""
    if not (s.unswept or handoff.typed_into(s)) or s.closed or not s.alive():
        return
    try:
        await handoff.sweep(s)
    except Exception:
        raise unread(s) from None


def unread(s):
    """Withhold s's pages until a sweep succeeds, and return the 409 that says so."""
    s.unswept = True
    said = "%s. %s" % (handoff.UNSWEPT.capitalize(), way_on(s))
    return ApiError(409, said, code="UNSWEPT", id=s.id, **ages(s))


def handed_off(s):
    """Refuse an action on a session a person holds through a handoff. Until the person is
    done, the agent can read its status, make the handoff's own two calls, or close
    the session, which cancels the handoff."""
    h = s.handoff()
    if h is not None:
        raise ApiError(
            409,
            "a person holds this session through a handoff (%s); wait for it with GET "
            "/session/handoff, or cancel it" % h.state,
            code="HANDOFF_LIVE",
            handoff=h.described(),
        )


async def gone(s):
    """Close a session whose browser is gone, and answer 410 for it. The session cannot
    come back: its context, its pages and its handlers were the dead browser's."""
    await close_session(s, "the browser restarted under it")
    raise ApiError(410, "the browser restarted and the session went with it; open another") from None


async def state_of(s, snapshot, cut):
    """s.state(), for a reply to the agent, behind swept_or_refused(): the action may
    have brought a document the sweep has not read."""
    await swept_or_refused(s)
    return await s.state(snapshot=snapshot, cut=cut)


async def acted(s, name, body, caller, cut):
    """Run one action and build its reply. cut is set for a caller no human watches.

    The sweep before the action runs here, inside the action's bound."""
    try:
        await swept_or_refused(s)
    except ApiError:
        # Navigating leaves the page that cannot be read. The reply is still behind
        # the sweep, of the page that came.
        if name != "navigate":
            raise
    try:
        extra = await ACTIONS[name](s, body) or {}
    except ApiError:
        raise
    except Failed as exc:
        raise ApiError(422, str(exc), **(await state_of(s, False, cut))) from None
    except Exception as exc:
        if s.closed:
            find(caller, s.id)
        if not s.alive():
            await gone(s)
        # Masked before it is shortened, so a cut never leaves half a secret.
        why = first_line(s.scrub(str(exc)))
        state = await state_of(s, False, cut)
        raise ApiError(422, "%s failed: %s" % (name, why), **state) from None
    reply = await state_of(s, bool(body.get("snapshot", True)) and name != "screenshot", cut)
    reply.update(extra)
    session_scan.scan_tabs(reply, cut)
    return reply


async def stopped(s, name, limit, cut):
    """Answer for an action that ran past its bound. The session stays if its page still
    answers; one that does not is closed, since nothing more can be done with it.

    Stopping the action stops only this side of it: the browser goes on with a
    load the action started. So the session's tabs are told to stop loading
    before the session's lock is let go, or the page would move under the next
    action, or under no action at all.

    Everything here shares STOPPED_S, so that the answer comes within
    SESSION_ACTION_MAX_S, which clients wait for. A sweep that does not fit is a 409
    UNSWEPT, as one that fails is. A state that does not fit is left out. The session
    stays in both cases: its page answered the halt."""
    log.warning("session %s: %s was stopped after %ds", s.tag, name, limit)
    closed = ApiError(
        504,
        "%s did not finish in %ds and the page stopped answering; the session was closed" % (name, limit),
        id=s.id,
        closed=True,
    )
    until = asyncio.get_running_loop().time() + STOPPED_S
    try:
        async with asyncio.timeout_at(until):
            await s.halt()
    except Exception:
        close_after(s, "its page stopped answering")
        raise closed from None
    try:
        async with asyncio.timeout_at(until):
            await swept_or_refused(s)
    except TimeoutError:
        raise unread(s) from None
    state = {"id": s.id, **ages(s)}
    try:
        async with asyncio.timeout_at(until):
            state = await s.state(snapshot=False, cut=cut)
    except TimeoutError:
        pass
    except Exception:
        close_after(s, "its page stopped answering")
        raise closed from None
    raise ApiError(
        504, "%s did not finish in %ds and was stopped; the session is still open" % (name, limit), **state
    )


# Seconds between the reaper's looks at the open sessions.
REAP_S = 10


async def reap():
    """Close sessions left idle for SESSION_IDLE_S, any older than SESSION_MAX_S, and any
    whose browser is gone."""
    while True:
        await asyncio.sleep(REAP_S)
        now = time.monotonic()
        for s in list(sessions.values()):
            try:
                if s.handoff() is not None:
                    # The person's time is not the session's: the handoff has its
                    # own limits, and gives the time back when it ends.
                    continue
                if not s.alive() and not s.lock.locked():
                    # It holds one of its caller's sessions, and its account.
                    await close_session(s, "the browser restarted under it")
                elif now - s.opened > SESSION_MAX_S:
                    await close_session(s, "it reached the limit of %s" % span(SESSION_MAX_S))
                elif now - s.used > SESSION_IDLE_S and not s.lock.locked():
                    await close_session(s, "it was idle for %s" % span(SESSION_IDLE_S))
            except Exception as exc:
                log.warning("reaper: %s", log_line(exc))


# -- the agent's side of a handoff --------------------------------------------------


# The longest GET /session/handoff waits for the state to change, in seconds.
HANDOFF_WAIT_MAX_S = 50


def may_handoff(caller):
    """Whether the token named caller may hand a session to a person: a grant per token,
    since an address cannot say whether a person is there."""
    return caller in handoff.HANDOFF_CALLERS


def handoff_caller(request):
    """The caller of a handoff request, which must hold a token HANDOFF_CALLERS names."""
    caller, _ = authorize(request)
    if not handoff.HANDOFF_PORT:
        raise ApiError(501, "the handoff is off: this service has no HANDOFF_PORT", code="HANDOFF_OFF")
    if not may_handoff(caller):
        raise ApiError(
            403,
            "%s may not hand a session to a person; HANDOFF_CALLERS says which tokens may" % caller,
            code="HANDOFF_REFUSED",
        )
    return caller


async def session_handoff_authority(request):
    """The certificate each device must trust to open a handoff link, for the MCP client to save.
    The client has checked this port's key against its pin, so nothing on the path can have
    changed it. null when the deployment has a certificate of its own."""
    handoff_caller(request)
    fingerprint = tls.authority_fingerprint()
    if fingerprint is None:
        return web.json_response({"certificate": None, "fingerprint": None})
    with open(tls.handoff_ca_file(), encoding="ascii") as f:
        return web.json_response({"certificate": f.read(), "fingerprint": fingerprint})


async def session_handoff(request):
    """POST /session/handoff {id, view, reason}: make a link a person opens to take the
    session, and answer with it, its expiry and the fingerprint of the authority the
    service made, or null when it made none (tls.authority_fingerprint).
    {id, cancel: true} ends the session's handoff."""
    caller = handoff_caller(request)
    body = await read_body(request)
    s = find(caller, body.get("id"))
    if body.get("cancel") is True:
        h = handoff.latest(s)
        if h is None:
            raise ApiError(404, "this session has had no handoff to cancel")
        await h.end("cancelled")
        return web.json_response({"id": s.id, **h.described()})
    if "cancel" in body and body["cancel"] is not False:
        raise ApiError(400, "`cancel` is true or false")
    view = body.get("view", "live")
    if not isinstance(view, str):
        raise ApiError(400, "`view` is %s" % " or ".join(handoff.VIEW_MODULES))
    reason = handoff.cleaned_reason(body.get("reason"))
    # A new link ends the session's own unclaimed one, which does not count against the view's cap.
    current = handoff.live_for(s)
    cls = handoff.view_named(view, current if current is not None and current.state == "pending" else None)
    # Behind the action in hand, if there is one, so the person never takes a
    # page the agent is still acting on.
    async with s.lock:
        if s.closed:
            find(caller, s.id)
        h, link = await handoff.begin(s, cls, reason, remote_ip(request), unattended(request))
    told = {**h.described(), "link": link, "fingerprint": tls.authority_fingerprint()}
    return web.json_response({"id": s.id, **told})


async def session_handoff_state(request):
    """GET /session/handoff?id=&wait=: the handoff's state, waited for up to wait seconds
    while it is live: pending, open, or how it ended. An ended one comes with the
    session's state, and a completed one with its snapshot, masked and scanned
    as every reply's is."""
    caller = handoff_caller(request)
    s = find(caller, request.query.get("id"))
    raw = request.query.get("wait", "0")
    if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) > HANDOFF_WAIT_MAX_S:
        raise ApiError(400, "`wait` is a whole number of seconds from 0 to %d" % HANDOFF_WAIT_MAX_S)
    h = handoff.latest(s)
    if h is None:
        raise ApiError(404, "this session has had no handoff; POST /session/handoff starts one")
    await h.wait(int(raw))
    # The one waited for may have been replaced by a new link meanwhile.
    h = handoff.latest(s) or h
    if h.live:
        return web.json_response({"id": s.id, **h.described()})
    cut = unattended(request)
    async with s.lock:
        if s.closed:
            find(caller, s.id)
        # A new link ends the old one and takes its place under this lock, so the
        # handoff read before the lock may be the one replaced.
        h = handoff.latest(s) or h
        if h.live:
            return web.json_response({"id": s.id, **h.described()})
        limit = min(STATE_S + MARGIN_S, LIMIT_S)
        try:
            reply = await within(s, handed_back(s, h.state == "completed", cut), limit)
        except ApiError:  # its sweep failed
            # How it ended is still the agent's to know. The page is not.
            return web.json_response({"id": s.id, **h.described()})
        except TimeoutError:
            raise ApiError(
                504, "the session's page did not answer in time", id=s.id, handoff=h.described()
            ) from None
    return web.json_response({**reply, **h.described()})


async def handed_back(s, snapshot, cut):
    """The session's state after a handoff, as an action's reply carries it."""
    reply = await state_of(s, snapshot, cut)
    session_scan.scan_tabs(reply, cut)
    return reply


def session_app():
    app = web.Application(client_max_size=64 * 1024, middlewares=[api_errors])
    app.router.add_get("/", service_root)
    app.add_subapp("/v2", v2_app(api_door))
    app.router.add_get("/session", session_get)
    app.router.add_get("/sessions", session_list)
    app.router.add_post("/session/open", session_open)
    app.router.add_post("/session/close", session_close)
    app.router.add_post("/session/handoff", session_handoff)
    app.router.add_get("/session/handoff", session_handoff_state)
    app.router.add_get("/session/handoff/authority", session_handoff_authority)
    app.router.add_post("/session/{action}", session_action)
    return app
