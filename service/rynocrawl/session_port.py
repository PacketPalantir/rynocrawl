"""The session port on SESSION_PORT: who may open a session, the endpoints that
drive one, and the reaper that closes idle ones.
"""

import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import time

from aiohttp import web

from .base import ApiError, first_line, log, remote_ip, valid_url, write_json
from .browser import sessions
from .guard import networks
from .session import Session, account_path
from .actions import ACTIONS


SESSION_PORT = int(os.environ.get("SESSION_PORT", "0"))


SESSION_IDLE_S = int(os.environ.get("SESSION_IDLE_S", "300"))


SESSION_MAX_S = int(os.environ.get("SESSION_MAX_S", "1800"))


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


SESSION_SOURCES = networks(os.environ.get("SESSION_SOURCES", ""))


ended: dict[str, tuple[str, str]] = {}  # caller -> (id, why) of its last session, to say why an id is gone


async def close_session(s, why):
    """Close a session, keeping its cookies only when it was opened for a named account."""
    if s.closed:
        return False
    s.closed = True
    caller = s.caller
    if sessions.get(caller) is s:
        del sessions[caller]
    ended[caller] = (s.id, why)
    saved = False
    if s.context is not None:
        if s.account and s.alive():
            try:
                path = account_path(s.caller, s.account)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                write_json(path, await s.context.storage_state())
                saved = True
            except Exception as exc:
                log.warning("session %s: could not save account %s: %s", s.caller, s.account, first_line(exc))
        # A context whose browser died is already gone.
        with contextlib.suppress(Exception):
            await s.context.close()
    await s.guard.close()
    log.info("session %s closed after %ds: %s", s.caller, time.monotonic() - s.opened, why)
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
    s = sessions.get(caller)
    if s is not None and s.id == sid and not s.closed:
        return s
    last = ended.get(caller)
    if last and last[0] == sid:
        raise ApiError(404, "session %s has closed: %s" % (sid, last[1]))
    raise ApiError(404, "no open session %s" % (sid or "(no id given)"))


@web.middleware
async def api_errors(request, handler):
    try:
        return await handler(request)
    except ApiError as exc:
        return web.json_response(exc.body, status=exc.status)
    except web.HTTPException:
        raise
    except Exception as exc:
        log.warning("session API %s failed: %s", request.path, first_line(exc))
        return web.json_response({"error": first_line(exc)}, status=500)


async def session_open(request):
    caller, mode = authorize(request)
    body = await read_body(request)
    url, account = body.get("url"), body.get("account")
    if url is not None and (not isinstance(url, str) or not valid_url(url)):
        raise ApiError(400, "`url` must be an http or https URL")
    if account is not None and (not isinstance(account, str) or not NAME.fullmatch(account)):
        raise ApiError(400, "`account` is a short lowercase name: letters, digits and hyphens")
    if caller in sessions:
        s = sessions[caller]
        raise ApiError(
            409,
            "%s already has session %s open, %ds old; use it or close it"
            % (caller, s.id, time.monotonic() - s.opened),
            id=s.id,
        )
    s = Session(caller, mode, account)
    sessions[caller] = s
    log.info("session %s opened (%s%s)", caller, mode, ", account " + account if account else "")
    try:
        async with s.lock:
            await s.start(url)
            if url:
                await s.goto(s.current, url)
            reply = await s.state(snapshot=bool(url))
    except BaseException:
        await close_session(s, "it failed to open")
        raise
    s.used = time.monotonic()
    return web.json_response(reply)


async def session_close(request):
    caller, _ = authorize(request)
    body = await read_body(request)
    s = find(caller, body.get("id"))
    saved = await close_session(s, "closed by %s" % caller)
    return web.json_response({"closed": s.id, "saved": saved})


async def session_get(request):
    caller, _ = authorize(request)
    s = sessions.get(caller)
    if s is None:
        last = ended.get(caller)
        raise ApiError(404, "no open session" + (": %s %s" % last if last else ""))
    return web.json_response(
        {
            **(await s.state(snapshot=False, drain=False)),
            "age": int(time.monotonic() - s.opened),
            "idle": int(time.monotonic() - s.used),
        }
    )


async def session_action(request):
    name = request.match_info["action"]
    fn = ACTIONS.get(name)
    if fn is None:
        raise ApiError(404, "no action %s; the actions are %s" % (name, ", ".join(sorted(ACTIONS))))
    caller, _ = authorize(request)
    body = await read_body(request)
    s = find(caller, body.get("id"))
    async with s.lock:
        if s.closed:
            find(caller, s.id)
        s.used = time.monotonic()
        try:
            extra = await fn(s, body) or {}
        except ApiError:
            raise
        except Exception as exc:
            if s.closed:
                find(caller, s.id)
            if not s.alive():
                await close_session(s, "the browser restarted under it")
                raise ApiError(
                    410, "the browser restarted and the session went with it; open another"
                ) from None
            raise ApiError(
                422, "%s failed: %s" % (name, s.scrub(first_line(exc))), **(await s.state(snapshot=False))
            ) from None
        reply = await s.state(snapshot=bool(body.get("snapshot", True)) and name != "screenshot")
        reply.update(extra)
        s.used = time.monotonic()
    return web.json_response(reply)


async def reap():
    """Close sessions left idle for SESSION_IDLE_S, and any older than SESSION_MAX_S."""
    while True:
        await asyncio.sleep(10)
        now = time.monotonic()
        for s in list(sessions.values()):
            try:
                if now - s.opened > SESSION_MAX_S:
                    await close_session(s, "it reached the %d-minute limit" % (SESSION_MAX_S // 60))
                elif now - s.used > SESSION_IDLE_S and not s.lock.locked():
                    await close_session(s, "it was idle for %d minutes" % (SESSION_IDLE_S // 60))
            except Exception as exc:
                log.warning("reaper: %s", first_line(exc))


def session_app():
    app = web.Application(client_max_size=64 * 1024, middlewares=[api_errors])
    app.router.add_get("/session", session_get)
    app.router.add_post("/session/open", session_open)
    app.router.add_post("/session/close", session_close)
    app.router.add_post("/session/{action}", session_action)
    return app
