"""The handoff port on HANDOFF_PORT: the door a person's browser comes through.

It listens only while a handoff is live. The first handoff binds it and the
end of the last one closes it, so a service nobody is handing off has no such
port at all.

  GET  /h/<id>          the view's page, whose script POSTs the link's fragment
                        to /claim: a GET spends nothing, so a link unfurler or
                        a preview cannot burn the link. The page is a file
                        anyone may have, and holds nothing of the session.
  POST /h/<id>/about    {token}: what the page shows while the claim opens the
                        view: the view, the reason and the site. It spends
                        nothing, and is refused and counted as a claim is.
  POST /h/<id>/claim    {token}: spends the link, once, and sets the cookie.
  GET  /h/<id>/info     what the page shows: the view, the reason, the site, the
                        tab's scheme and host, and the time left.
  GET  /h/<id>/ws       the view's WebSocket, handed to the view's serve().
  POST /h/<id>/done     "Hand back": the person ends it as completed.
  GET  /static/...      the files a view's page loads, by name.

Every request is checked before anything is served, an unknown path included:
its source is in HANDOFF_SOURCES, its Host is HANDOFF_URL's, and its Origin,
which a POST and a WebSocket must carry, is HANDOFF_URL's too. A link opened
from another site's page reaches GET /h/<id> alone (right_origin). Past the
claim, info, ws and done need the claim's cookie, from the address that claimed.
Each check is a function of its own, so a test can break one and prove the
refusal was that check's.

HANDOFF_SOURCES names the devices people open a link on, and no agent's: an
agent that can reach this port from an address in it holds its own link, and
could claim it. The claim refuses the asking address itself where the agent
would gain by it (Handoff.agents_own).

Behind a TLS proxy (HANDOFF_TLS=off) the source is the proxy's address, which
HANDOFF_SOURCES must then name, and the proxy must pass Host through as it
came. X-Forwarded-For is never read: a caller writes it. Every request then
comes from that one address, so it is the proxy that must let only people's
devices in, and the claim's rate limit and its address checks see one caller.
"""

import asyncio
import collections
import contextlib
import hmac
import os
import re
import time

from aiohttp import web

from . import handoff, live, tls
from .base import ApiError, log, log_line, remote_ip
from .gate import note
from .outcomes import token


# The cookie a claim sets: Secure, HttpOnly, SameSite=Strict, and sent only to
# its own handoff's paths. __Secure- has the browser refuse any copy of it that
# was not set over https.
COOKIE = "__Secure-handoff"


# The id in a link: 16 random bytes, as secrets.token_urlsafe writes them.
ID = r"{id:[A-Za-z0-9_-]{22}}"


# A link's token is 43 characters. Anything much longer is not one.
TOKEN_MAX = 100


# Refused claims an address may make in CLAIM_WINDOW_S. Past it every claim
# from that address is refused unread, a right one included, so a token cannot
# be guessed at more than a few tries a minute.
CLAIM_FAILS = 5


CLAIM_WINDOW_S = 60


# How many addresses' refused claims are remembered.
CLAIM_ADDRS_MAX = 1000


HEARTBEAT_S = 20


# All a caller is told of a failure inside the door. Its reason goes to the log.
FAILED = "The handoff port failed to answer. The service's log says why."


# The largest static file served.
STATIC_MAX = 8 * 1024 * 1024


# What a static file is served as, by its ending. A file of any other kind is not served.
TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


# One part of a static file's path: no dot first, so no hidden file and no "..".
PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")


CLAIM_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex">
<meta name="color-scheme" content="light dark">
<title>rynocrawl: handoff</title>
<link rel="icon" href="/static/mark-light.svg" type="image/svg+xml">
<link rel="icon" href="/static/mark-dark.svg" type="image/svg+xml" media="(prefers-color-scheme: dark)">
<link rel="stylesheet" href="/static/claim.css">
</head>
<body>
<main>
<picture>
<source srcset="/static/lockup-dark.svg" media="(prefers-color-scheme: dark)">
<img src="/static/lockup-light.svg" alt="rynocrawl" width="210" height="77">
</picture>
<h1 id="title">Opening the link</h1>
<p id="say">One moment.</p>
</main>
<script src="/static/claim.js"></script>
</body>
</html>
"""


# The token is the link's fragment, which no request carries. It leaves the
# address bar and the history first, then goes to the claim in a POST's body.
CLAIM_JS = """(function () {
  "use strict";
  var title = document.getElementById("title");
  var say = document.getElementById("say");
  function told(heading, text) {
    title.textContent = heading;
    say.textContent = text;
  }
  var token = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  if (!token) {
    told("This link isn't whole", "It was cut short, or opened here before. Ask the agent for a new one.");
    return;
  }
  fetch(location.pathname + "/claim", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({token: token}),
    credentials: "same-origin",
    cache: "no-store"
  }).then(function (reply) {
    if (reply.ok) {
      location.replace(location.pathname);
      return;
    }
    return reply.json().then(function (body) {
      told("This link can't be opened", body.error || "The link was refused.");
    }, function () {
      told("This link can't be opened", "The link was refused.");
    });
  }).catch(function () {
    told(
      "The handoff could not be reached",
      "The service did not answer. Check the connection, then reload this page."
    );
  });
})();
"""


# The colours are handoff.css's, the lockup's cream, ink and orange.
CLAIM_CSS = """:root {
  --bg: #f2ece0; --stage: #e3dbcb; --ink: #141317; --line: #d4c9b6;
  --shadow: 0 18px 40px rgba(20, 19, 23, 0.14), 0 2px 6px rgba(20, 19, 23, 0.08);
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #141317; --stage: #0a090c; --ink: #f2ece0; --line: #2f2d33;
    --shadow: 0 18px 40px rgba(0, 0, 0, 0.5), 0 2px 6px rgba(0, 0, 0, 0.4);
  }
}
html { height: 100%; }
body {
  display: grid; place-items: center; box-sizing: border-box; min-height: 100%; margin: 0;
  padding: 1.5rem; font: 15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
  color: var(--ink); background: var(--stage);
}
main {
  box-sizing: border-box; width: min(460px, 100%); padding: 1.75rem; text-align: center;
  background: var(--bg); border: 1px solid var(--line); border-radius: 16px; box-shadow: var(--shadow);
}
picture { display: block; width: 210px; margin: -0.6rem auto 0.4rem; }
img { display: block; width: 210px; height: auto; }
h1 { margin: 0.3rem 0 0.25rem; font-size: 1.3rem; line-height: 1.25; }
p { margin: 0.35rem 0; overflow-wrap: anywhere; }
"""


BUILT_IN = {"claim.js": ("text/javascript", CLAIM_JS), "claim.css": ("text/css", CLAIM_CSS)}


def headers():
    """What every answer carries. The page may load, and connect to, nothing but this
    origin, may be framed by nobody, tells no other site where it came from and
    is kept by no cache."""
    host = handoff.HANDOFF_URL.host if handoff.HANDOFF_URL else ""
    return {
        "Content-Security-Policy": (
            # 'self' covers the page's own wss: in current browsers, and older
            # ones want it named.
            "default-src 'self'; connect-src 'self' wss://%s; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'" % host
        ),
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
    }


async def add_headers(request, response):
    response.headers.update(headers())
    response.headers["Server"] = "rynocrawl"


# -- the checks every request passes ------------------------------------------------


def from_source(request):
    """Whether the request comes from an address in HANDOFF_SOURCES."""
    source = remote_ip(request)
    return source is not None and any(source in net for net in handoff.HANDOFF_SOURCES)


def right_host(request):
    """Whether the request names HANDOFF_URL's host and port, once. A page on another
    name that resolves here, which is DNS rebinding, does not."""
    hosts = request.headers.getall("Host", [])
    return (
        handoff.HANDOFF_URL is not None and len(hosts) == 1 and hosts[0].lower() == handoff.HANDOFF_URL.host
    )


def is_socket(request):
    return request.headers.get("Upgrade", "").lower() == "websocket"


def right_origin(request):
    """Whether the request was made by the handoff's own page. A POST and a WebSocket
    must say so with an Origin equal to HANDOFF_URL's. A plain GET, which a
    browser sends no Origin with when a link is opened, may leave it out, and
    spends nothing. Sec-Fetch-Site, where a browser sends it, must agree.

    A link clicked on another site's page, such as a chat's or a webmail's,
    opens the view's page as a cross-site or same-site navigation. That GET of
    /h/<id> alone is let through (opened_by_link). Everything else the page
    asks for comes from the page itself, and stays same-origin."""
    origins = request.headers.getall("Origin", [])
    reading = request.method in ("GET", "HEAD") and not is_socket(request)
    if handoff.HANDOFF_URL is None or len(origins) > 1:
        return False
    if origins:
        if origins[0].lower() != handoff.HANDOFF_URL.origin:
            return False
    elif not reading:
        return False
    fetched = request.headers.get("Sec-Fetch-Site")
    if fetched is None or fetched == "same-origin" or (fetched == "none" and reading):
        return True
    return fetched in ("cross-site", "same-site") and opened_by_link(request)


# The path of a view's page, which a link opens.
PAGE_PATH = re.compile(r"/h/[A-Za-z0-9_-]{22}")


def opened_by_link(request):
    """Whether the request is a browser opening a link to a view's page as a document:
    a GET of exactly /h/<id>, as a navigation, for a document. The page is a
    file anyone may have and spends nothing. A frame, a script's fetch and a
    preload each carry another mode or destination."""
    return (
        request.method == "GET"
        and not is_socket(request)
        and PAGE_PATH.fullmatch(request.path) is not None
        and request.headers.get("Sec-Fetch-Mode") == "navigate"
        and request.headers.get("Sec-Fetch-Dest") == "document"
    )


def check(request):
    """Refuse a request that is not from an allowed address to the handoff's own
    address by its own page."""
    if not from_source(request):
        raise ApiError(403, "%s may not open a handoff; HANDOFF_SOURCES says who may" % request.remote)
    if not right_host(request):
        raise ApiError(403, "this is not the handoff's address; HANDOFF_URL says what is")
    if not right_origin(request):
        raise ApiError(403, "the request did not come from the handoff's own page")


@web.middleware
async def fenced(request, handler):
    """check() in front of every route, the ones that do not exist included."""
    try:
        check(request)
        return await handler(request)
    except ApiError as exc:
        if exc.status in (403, 429):
            note(request, exc, key=(str(exc), request.remote), face="handoff port")
        return web.json_response(exc.body, status=exc.status)
    except web.HTTPException:
        raise
    except Exception as exc:
        # The caller may be anyone in HANDOFF_SOURCES, so the reason is the log's alone.
        log.warning("handoff port %s failed: %s", token(request.path), log_line(exc))
        return web.json_response({"error": FAILED}, status=500)


# -- the claim ----------------------------------------------------------------------


# address -> when each of its refused claims in the window was made.
refused: dict[object, collections.deque[float]] = {}


def over_limit(address, now=None):
    """Whether address has had CLAIM_FAILS claims refused in the last CLAIM_WINDOW_S."""
    now = time.monotonic() if now is None else now
    times = refused.get(address)
    if times is None:
        return False
    while times and now - times[0] >= CLAIM_WINDOW_S:
        times.popleft()
    if not times:
        del refused[address]
        return False
    return len(times) >= CLAIM_FAILS


def count_refused(address):
    """Count a refused claim against address. Returns what uncount() takes it back by."""
    now = time.monotonic()
    while len(refused) >= CLAIM_ADDRS_MAX:
        del refused[next(iter(refused))]
    refused.setdefault(address, collections.deque()).append(now)
    return now


def uncount(address, counted):
    """Take back the count a claim was given on arrival: it was a good one."""
    times = refused.get(address)
    if times is None:
        return
    with contextlib.suppress(ValueError):
        times.remove(counted)
    if not times:
        del refused[address]


def takes(h, link_token):
    """Whether the handoff h takes link_token as its link's."""
    return isinstance(link_token, str) and 0 < len(link_token) <= TOKEN_MAX and h.takes(link_token)


async def read_link(request):
    """(address, counted, token) of a claim or an about, once the address is under the
    limit of refused claims. counted is what uncount() takes back for a good one."""
    address = remote_ip(request)
    if over_limit(address):
        raise ApiError(
            429, "too many refused claims from this address; wait a minute and open the link again"
        )
    # Counted as refused on arrival, with no await since the limit was looked
    # at, and taken back only for a good claim. Counted after the body was
    # read, a burst of claims sent together would all pass the limit first,
    # each holding its body back until the rest had arrived.
    counted = count_refused(address)
    try:
        body = await request.json()
    except Exception:
        body = None
    return address, counted, body.get("token") if isinstance(body, dict) else None


def check_link(h: handoff.Handoff | None, link_token, address) -> handoff.Handoff:
    """h, once its link's token is checked: a token h does not take, and a claim that
    would be the agent's own, are refused. No await, so a claim's check and its
    spending of the token are one step."""
    if h is None or not takes(h, link_token):
        # One answer for a link that never was, was used, was replaced or ran out.
        raise ApiError(
            403, "This link is not valid: it was used, replaced, or has run out. Ask for a new one."
        )
    if h.agents_own(address):
        # The link is not spent: the person may still open it on their own device.
        raise ApiError(
            403,
            "This link was opened from the address that asked for it, by a session that browses only "
            "or runs unattended. A person opens it on a device of their own.",
            code="OWN_LINK",
        )
    return h


def shown(h):
    """What the person's page shows of h before its claim and after it. Never the link,
    the cookie or anything the agent read."""
    return {
        "view": h.view_type.name,
        "reason": h.reason,
        "site": None if h.on == "-" else h.on,
        "endsIn": int(h.lasts_for()),
        "idleS": handoff.HANDOFF_IDLE_S,
    }


async def about(request):
    """What the page shows while the claim opens the view, for the holder of the link's
    token, which it does not spend. The claim answers once the view is open,
    which for a VNC view takes half a minute, and the person is told why they
    are there in the meantime."""
    address, counted, link_token = await read_link(request)
    h = check_link(handoff.handoffs.get(request.match_info["id"]), link_token, address)
    uncount(address, counted)
    return web.json_response(shown(h))


def hung_up(request):
    """Whether the browser that sent request has gone. A handler runs to its end when
    its caller hangs up (Door.up), and the connection is gone under it."""
    transport = request.transport
    return transport is None or transport.is_closing()


async def claim(request):
    address, counted, link_token = await read_link(request)
    # No await from here to claim()'s first line, where the token is spent.
    h = check_link(handoff.handoffs.get(request.match_info["id"]), link_token, address)
    uncount(address, counted)
    value = await h.claim(address)
    if hung_up(request):
        # The page went while the view opened, as a reload does. Its token has
        # left the address bar, and the cookie would reach nobody. Left open,
        # the handoff would hold its view until HANDOFF_IDLE_S, and the agent
        # would wait that long to ask again.
        log.info("handoff of session %s: the page that claimed it went before the view opened", h.session.tag)
        await h.end("abandoned")
        raise ApiError(409, "The page went away while the view opened, and the handoff has ended.")
    reply = web.json_response({"view": h.view_type.name})
    reply.set_cookie(
        COOKIE,
        value,
        # As long as the handoff can last. The idle limit moves with every input,
        # and a cookie that kept to it at the claim was gone 3 minutes in, with
        # the person still at the page: their Hand back, and any reload, refused.
        max_age=int(h.lasts_for()) + 1,
        path="/h/%s" % h.id,
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return reply


# -- past the claim -----------------------------------------------------------------


def has_cookie(h, request):
    """Whether the request carries the cookie h's claim set."""
    value = request.cookies.get(COOKIE)
    return bool(value) and len(value) <= TOKEN_MAX and h.holds(value)


def same_address(h, request):
    """Whether the request comes from the address that claimed h."""
    address = remote_ip(request)
    return address is not None and h.address is not None and hmac.compare_digest(str(address), str(h.address))


def held(request):
    """The open handoff a request is for, by its cookie, or None."""
    h = handoff.handoffs.get(request.match_info["id"])
    if h is None or not has_cookie(h, request) or not same_address(h, request):
        return None
    return h


def holder(request):
    """held(), or the refusal: one answer for a handoff that never was, has ended, or is
    another browser's."""
    h = held(request)
    if h is None:
        raise ApiError(
            403, "This handoff is not open in this browser: it has ended, or another browser opened it."
        )
    return h


def read_file(path):
    with open(path, "rb") as f:
        body = f.read(STATIC_MAX + 1)
    if len(body) > STATIC_MAX:
        raise OSError("%s is larger than %d bytes" % (path, STATIC_MAX))
    return body


async def page(request):
    """The page of the handoff's view, which claims the link and opens the socket. For a
    link that never was or has ended, and a view with no page, the plain page
    that tries the claim and says what it was told."""
    h = handoff.handoffs.get(request.match_info["id"])
    if h is None or h.view_type.html is None:
        return web.Response(text=CLAIM_PAGE, content_type="text/html")
    path = os.path.join(h.view_type.static_dir, h.view_type.html)
    return web.Response(body=await asyncio.to_thread(read_file, path), content_type="text/html")


async def info(request):
    """What the page shows: shown(), the tab's scheme and host as the live view's where
    message gives them, the seconds until the limit that ends it next, and how
    long it has been held."""
    h = holder(request)
    where = {"text": "", "secure": False}
    with contextlib.suppress(Exception):
        told = live.where(h.session.current)
        where = {"text": h.session.scrub(told["text"]), "secure": told["secure"]}
    now = time.monotonic()
    return web.json_response(
        shown(h)
        | {
            "where": where,
            "expiresS": int(h.ends_in(now)),
            "heldS": int(now - (h.claimed or now)),
        }
    )


async def socket(request):
    h = holder(request)
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT_S, max_msg_size=h.view_type.msg_max, compress=False)
    if not ws.can_prepare(request).ok:
        raise ApiError(400, "a WebSocket is expected here")
    await ws.prepare(request)
    await h.serve(ws)
    return ws


async def done(request):
    h = holder(request)
    await h.end("completed")
    return web.json_response({"state": h.state})


def static_path(name):
    """The file served as /static/<name>, or None. Only what a view names: one of its
    assets, or a file under one of its trees as <view>/<key>/<path>, and never
    anything outside that directory."""
    parts = name.split("/")
    if not all(PART.fullmatch(p) for p in parts):
        return None
    if len(parts) == 1:
        for cls in handoff.VIEWS.values():
            if name in cls.assets:
                full = os.path.join(cls.static_dir, name)
                return full if os.path.isfile(full) else None
        return None
    view = handoff.VIEWS.get(parts[0])
    root = view.trees.get(parts[1]) if view is not None and len(parts) > 2 else None
    if root is None:
        return None
    root = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root, *parts[2:]))
    # A link inside the directory that leads out of it is not followed.
    if not full.startswith(root + os.sep):
        return None
    return full if os.path.isfile(full) else None


async def static(request):
    name = request.match_info["name"]
    if name in BUILT_IN:
        return web.Response(text=BUILT_IN[name][1], content_type=BUILT_IN[name][0])
    kind = TYPES.get(os.path.splitext(name)[1].lower())
    path = static_path(name) if kind else None
    if path is None:
        raise web.HTTPNotFound
    return web.Response(body=await asyncio.to_thread(read_file, path), content_type=kind)


def door_app():
    app = web.Application(client_max_size=4096, middlewares=[fenced])
    app.on_response_prepare.append(add_headers)
    app.router.add_get("/h/%s" % ID, page)
    app.router.add_post("/h/%s/about" % ID, about)
    app.router.add_post("/h/%s/claim" % ID, claim)
    app.router.add_get("/h/%s/info" % ID, info)
    app.router.add_get("/h/%s/ws" % ID, socket)
    app.router.add_post("/h/%s/done" % ID, done)
    app.router.add_get("/static/{name:.+}", static)
    return app


# -- the listener -------------------------------------------------------------------


# How long the port waits for its requests to finish when it closes.
SHUTDOWN_S = 5


class Door:
    """The listener: bound by the first live handoff, closed after the last."""

    def __init__(self):
        self.runner: web.AppRunner | None = None
        self.lock = asyncio.Lock()
        self.closing: set[asyncio.Task] = set()

    @property
    def listening(self):
        return self.runner is not None

    async def up(self):
        """Listen, if not already. Raises when the port cannot be bound."""
        async with self.lock:
            if self.runner is not None:
                return
            # A handler runs to its end when its caller hangs up, so a claim
            # whose browser left is still a claim that was spent.
            runner = web.AppRunner(door_app(), access_log=None, shutdown_timeout=SHUTDOWN_S)
            await runner.setup()
            try:
                # The certificate was made at start. Reading it is a thread's work.
                ctx = await asyncio.to_thread(tls.handoff_context, False)
                await web.TCPSite(runner, "0.0.0.0", handoff.HANDOFF_PORT, ssl_context=ctx).start()
            except BaseException:
                await runner.cleanup()
                raise
            self.runner = runner
            log.info("handoff port :%d is listening%s", handoff.HANDOFF_PORT, "" if ctx else ", plain HTTP")

    def settle(self):
        """A handoff ended: close the port, behind the caller, if none is left. The caller
        may be a request on this port, which closing it would wait for."""
        task = asyncio.ensure_future(self.down(idle_only=True))
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    async def down(self, idle_only=False):
        """Stop listening. With idle_only, only while no handoff is live."""
        async with self.lock:
            if self.runner is None or (idle_only and handoff.any_live()):
                return
            runner, self.runner = self.runner, None
            with contextlib.suppress(Exception):
                await runner.cleanup()
            log.info("handoff port :%d is closed", handoff.HANDOFF_PORT)


door = Door()


handoff.listener = door
