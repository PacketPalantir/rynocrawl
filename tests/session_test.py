"""Tests for rynocrawl's session API, run inside its image against servers on 127.0.0.1.

Never against a real site. Run it in a throwaway container with no network, where
four names resolve to 127.0.0.1 (README.md has the command):

  site.test, other.test   the fixture site, which the test lets sessions reach
  inside.test             a stand-in for the private network, which must see no request
  denied.test             the fixture site under a name on the deny list

It runs /app/service.py and tests the rynocrawl package beside it, so it tests
exactly the code the image carries; SERVICE_FILE names another copy's entry, as
CI's service job does. It replaces only guard.address_allowed: the fixture's
port on 127.0.0.1 is let through, the real check decides the rest, and an
address that check would let through fails the run, so a test cannot reach a
real site even where the network is up.
"""

import asyncio
import base64
import hashlib
import importlib.util
import json
import logging
import os
import re
import ssl
import subprocess
import sys
import time
import traceback
from urllib.parse import quote_plus


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


os.environ.update(
    {
        "DATA_DIR": "/tmp/session-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s scout:browse:%s" % (sha("agent-token"), sha("scout-token")),
        "SESSION_SOURCES": "127.0.0.1/32",
        "SESSION_DENY_DOMAINS": "denied.test",
        "SITE_GAP_MIN_MS": "1500",
        "SITE_GAP_MAX_MS": "1600",
        "GLOBAL_PER_MINUTE": "100",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "2000",
        "SETTLE_MS": "500",
    }
)
os.makedirs("/tmp/session-test/sites", exist_ok=True)

spec = importlib.util.spec_from_file_location("service", os.environ.get("SERVICE_FILE", "/app/service.py"))
if spec is None or spec.loader is None or spec.origin is None:
    sys.exit("SERVICE_FILE does not name a Python file the service can be loaded from")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)

# The entry put the package beside it first on sys.path. Test that copy, no other.
from rynocrawl import actions, base, browser, guard, loading, pacing, session, session_port, tls

beside = os.path.join(os.path.dirname(os.path.abspath(spec.origin)), "rynocrawl")
if os.path.dirname(os.path.abspath(base.__file__)) != beside:
    sys.exit("the rynocrawl package imported is %s, not the one beside %s" % (base.__file__, spec.origin))

from aiohttp import ClientSession, web  # after the service, which pins it

SITE_PORT = INSIDE_PORT = 0  # main() sets them, and API, before any test
API = ""
real_allowed = guard.address_allowed
PUBLIC: list[str] = []


def allowed(addr, port):
    if str(addr) == "127.0.0.1" and port == SITE_PORT:
        return True
    if real_allowed(addr, port):
        # A public address the service would have connected to. The tests
        # never reach a real site, and CI's job has the internet, so refuse
        # it here and fail the run in main().
        PUBLIC.append("%s:%s" % (addr, port))
        return False
    return False


guard.address_allowed = allowed


def bound_port(tcp):
    """The port a started aiohttp site listens on."""
    server = tcp._server
    if not isinstance(server, asyncio.Server):
        raise RuntimeError("the site did not start")
    return server.sockets[0].getsockname()[1]


def site(path, host="site.test"):
    return "http://%s:%d%s" % (host, SITE_PORT, path)


def inside(path, host="inside.test"):
    return "http://%s:%d%s" % (host, INSIDE_PORT, path)


class Fixture:
    """An aiohttp server on 127.0.0.1 that records every request it is sent."""

    def __init__(self, handler):
        self.handler = handler
        self.seen = []  # (monotonic time, method, host, path)
        self.posts = []
        self.script_posts = []  # paths a page's script POSTed to
        self.runner = None
        self.port = 0

    async def start(self):
        async def record(request):
            self.seen.append((time.monotonic(), request.method, request.host.split(":")[0], request.path))
            return await self.handler(self, request)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", record)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        tcp = web.TCPSite(self.runner, "127.0.0.1", 0)
        await tcp.start()
        self.port = bound_port(tcp)

    def last(self, path, host="site.test"):
        times = [t for t, m, h, p in self.seen if p == path and h == host and m == "GET"]
        return times[-1] if times else None


PAGES = {
    "/": "<title>Home</title><h1>Home</h1><p><a href='/next'>Next page</a></p>"
    "<p><a href='/popup' target='_blank'>Open popup</a></p>",
    "/next": "<title>Next</title><h1>Second page</h1>",
    "/popup": "<title>Popup</title><h1>A popup</h1>",
    "/form": "<title>Form</title><form method='post' action='/submitted'>"
    "<input name='name' aria-label='Name'> "
    "<select name='colour' aria-label='Colour'><option value='r'>Red</option>"
    "<option value='g'>Green</option></select> "
    "<button type='submit'>Send</button></form>",
    "/login": "<title>Login</title><form method='post' action='/submitted'>"
    "<input name='user' aria-label='User'> "
    "<input name='pass' type='password' aria-label='Password'> "
    "<input name='code' aria-label='Code'> "
    "<button type='submit'>Sign in</button></form>",
    # A form that sends by GET, so the password lands in the next page's URL.
    "/getlogin": "<title>Get login</title><form method='get' action='/next'>"
    "<input name='pass' type='password' aria-label='Password'></form>",
    # A page that writes the password into its own text as it is typed.
    "/echo-pass": "<title>Echo</title><input type='password' aria-label='Password' "
    "oninput=\"document.getElementById('o').textContent = 'You typed ' + this.value\">"
    "<p id='o'></p>",
    "/long": "<title>Long</title><div style='height:6000px'>top</div><p>bottom</p>",
    "/late": "<title>Late</title><div id='x'></div><script>setTimeout(function () {"
    "document.getElementById('x').textContent = 'Late text'; }, 1200);</script>",
    "/alert": "<title>Alert</title><script>alert('hello from the page');</script>",
    # A page whose own script sends: a beacon on load, and a button for each kind
    # of request. Each button writes what came back into #s.
    "/app": "<title>App</title><p id='s'>idle</p>"
    "<button onclick=\"send('POST', '/api/like', 'Liked')\">Like</button>"
    "<button onclick=\"send('GET', '/api/read', 'Read')\">Read</button>"
    "<button onclick=\"send('POST', '/cdn-cgi/challenge-platform/answer', 'Solved')\">"
    "Solve</button><script>"
    "function send(method, path, done) {"
    " fetch(path, {method: method, body: method === 'POST' ? 'x=1' : undefined})"
    "  .then(function (r) { document.getElementById('s').textContent = done + ' ' + r.status; })"
    "  .catch(function () { document.getElementById('s').textContent = done + ' refused'; }); }"
    "navigator.sendBeacon('/api/beacon', 'loaded');</script>",
}


async def site_handler(fx, request):
    path = request.path

    def html(body, status=200, headers=None):
        return web.Response(
            text="<!doctype html><html><body>%s</body></html>" % body,
            status=status,
            content_type="text/html",
            headers=headers,
        )

    if path in PAGES:
        return html(PAGES[path])
    if path == "/submitted" and request.method == "POST":
        fx.posts.append(dict(await request.post()))
        return html("<title>Thanks</title><p>Thanks</p>")
    if path.startswith(("/api/", "/cdn-cgi/")):
        if request.method == "POST":
            fx.script_posts.append(path)
        return web.Response(text="ok")
    if path == "/cookie":
        return html("<title>Cookie</title><p>set</p>", headers={"Set-Cookie": "visited=yes; Path=/"})
    if path == "/echo":
        return html("<title>Echo</title><p>cookie=[%s]</p>" % request.headers.get("Cookie", ""))
    if path == "/wall":
        return html("<title>Just a moment...</title><p>checking</p>", status=403)
    if path == "/framed":
        return html(
            "<title>Framed</title><iframe title='Sign in' src='%s'></iframe>" % site("/login", "other.test")
        )
    if path == "/embeds":
        return html(
            "<title>Embeds</title><img src='%s'><img src='%s'><script>"
            "fetch('%s').catch(function () {});"
            "try { new WebSocket('%s'); } catch (e) {}</script>"
            % (
                inside("/img"),
                inside("/img2", "127.0.0.1"),
                inside("/fetch"),
                inside("/ws").replace("http", "ws"),
            )
        )
    redirects = {
        "/to-inside": inside("/secret"),
        "/to-literal": inside("/secret", "127.0.0.1"),
        "/to-denied": site("/", "denied.test"),
    }
    if path in redirects:
        raise web.HTTPFound(redirects[path])
    return html("<title>Missing</title>", status=404)


async def inside_handler(fx, request):
    return web.Response(text="secret")


class Fail(Exception):
    pass


def expect(cond, what):
    if not cond:
        raise Fail(what)


class Outcomes(logging.Handler):
    """The service's outcome lines while a with block runs, each as a dict of its fields."""

    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("outcome "):
            self.lines.append(dict(kv.split("=", 1) for kv in message.split()[1:]))

    def __enter__(self):
        self.was = base.log.level, base.log.propagate
        base.log.addHandler(self)
        base.log.setLevel(logging.INFO)
        base.log.propagate = False
        return self

    def __exit__(self, *exc):
        base.log.removeHandler(self)
        base.log.setLevel(self.was[0])
        base.log.propagate = self.was[1]


def expect_outcomes(lines, want):
    """Each line has the fields its want names, an ms, and no path or query."""
    expect(len(lines) == len(want), "outcome lines %s, wanted %s" % (lines, want))
    for line, w in zip(lines, want, strict=True):
        expect(all(line.get(k) == v for k, v in w.items()), "outcome line %s, wanted %s" % (line, w))
        expect(line.get("ms", "").isdigit(), "outcome line has no ms: %s" % line)
        expect("/" not in line.get("site", "/"), "outcome line carries a path: %s" % line)


def ref(snapshot, role, name):
    m = re.search(r'%s "%s"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]' % (role, re.escape(name)), snapshot or "")
    if m is None:
        raise Fail("no %s %r in the snapshot:\n%s" % (role, name, snapshot))
    return m.group(1)


async def call(http, path, body=None, token="agent-token", method="POST"):
    headers = {"Authorization": "Bearer " + token} if token else {}
    async with http.request(method, API + path, json=body, headers=headers) as r:
        return r.status, await r.json()


async def opened(http, body=None, token="agent-token"):
    st, b = await call(http, "/session/open", body or {}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    return b


async def act(http, name, sid, token="agent-token", want=200, **body):
    st, b = await call(http, "/session/" + name, {"id": sid, **body}, token)
    expect(st == want, "%s answered %s, wanted %s: %s" % (name, st, want, json.dumps(b)[:600]))
    return b


async def close(http, sid, token="agent-token"):
    st, b = await call(http, "/session/close", {"id": sid}, token)
    return b


# -- the tests --------------------------------------------------------------------


async def t_auth(http, fx):
    st, b = await call(http, "/session/open", {}, token=None)
    expect(st == 401, "no token: %s %s" % (st, b))
    st, b = await call(http, "/session/open", {}, token="wrong")
    expect(st == 401, "wrong token: %s %s" % (st, b))
    saved = session_port.SESSION_SOURCES
    session_port.SESSION_SOURCES = guard.networks("10.0.0.0/8")
    try:
        st, b = await call(http, "/session/open", {})
        expect(st == 403, "a source outside SESSION_SOURCES: %s %s" % (st, b))
    finally:
        session_port.SESSION_SOURCES = saved
    expect(not browser.sessions, "a refused open left a session")
    parsed = session_port.parse_callers(
        "claude-code:act:SESSION_HASH x:sudo:%s ok:browse:%s" % (sha("a"), sha("b"))
    )
    expect(list(parsed) == ["ok"], "malformed callers were not left out: %s" % list(parsed))


async def t_open_click_back(http, fx):
    with Outcomes() as seen:
        b = await opened(http, {"url": site("/")})
    sid = b["id"]
    try:
        expect(b["title"] == "Home" and b["status"] == 200, b)
        expect("[ref=" in b["snapshot"], "the snapshot carries no refs:\n" + b["snapshot"])
        expect(browser.pages._value == browser.MAX_PAGES, "a session took a scrape page")
        st, again = await call(http, "/session/open", {"url": site("/")})
        expect(st == 409 and again.get("id") == sid, "a second open: %s %s" % (st, again))
        scraped = await loading.render(site("/next"), loading.Load(timeout=15000))
        expect("Second page" in scraped["content"], "a scrape alongside a session failed")
        loads = len(pacing.pacer.recent)
        with Outcomes() as clicked:
            b = await act(http, "click", sid, ref=ref(b["snapshot"], "link", "Next page"))
        expect(b["url"].endswith("/next") and b["title"] == "Next", b)
        passed = {"site": "site.test", "result": "passed", "status": "200", "via": "session"}
        expect_outcomes(seen.lines + clicked.lines, [{**passed, "caller": "agent"}] * 2)
        expect(len(pacing.pacer.recent) == loads + 1, "the click's navigation took no Pacer turn")
        gap = fx.last("/next") - fx.last("/")
        expect(gap >= 1.4, "the click loaded /next %.2fs after /, inside the site gap" % gap)
        b = await act(http, "back", sid)
        expect(b["url"] == site("/"), b)
    finally:
        await close(http, sid)


async def t_form_act(http, fx):
    b = await opened(http, {"url": site("/form")})
    sid = b["id"]
    try:
        snap = b["snapshot"]
        await act(http, "type", sid, ref=ref(snap, "textbox", "Name"), text="Ada")
        await act(http, "select", sid, ref=ref(snap, "combobox", "Colour"), values=["Green"])
        b = await act(http, "click", sid, ref=ref(snap, "button", "Send"))
        expect(fx.posts == [{"name": "Ada", "colour": "g"}], "posted %s" % fx.posts)
        expect(b["title"] == "Thanks", b)
    finally:
        await close(http, sid)


async def t_form_browse(http, fx):
    before = len(fx.posts)
    b = await opened(http, {"url": site("/form")}, token="scout-token")
    sid = b["id"]
    try:
        expect(b["mode"] == "browse", b)
        snap = b["snapshot"]
        b = await act(
            http, "type", sid, "scout-token", ref=ref(snap, "textbox", "Name"), text="Eve", submit=True
        )
        expect(len(fx.posts) == before, "a browse-only session submitted a form: %s" % fx.posts)
        expect(any("browses only" in n for n in b["notes"]), "no note said why: %s" % b["notes"])
    finally:
        await close(http, sid, "scout-token")


async def t_script_browse(http, fx):
    """A browse session's page cannot POST from script either, except a challenge answer."""
    before = len(fx.script_posts)
    b = await opened(http, {"url": site("/app")}, token="scout-token")
    sid = b["id"]
    try:
        snap = b["snapshot"]
        notes = b["notes"]
        b = await act(http, "click", sid, "scout-token", ref=ref(snap, "button", "Like"))
        notes += b["notes"]
        b = await act(http, "wait", sid, "scout-token", text="Liked refused", ms=5000)
        notes += b["notes"]
        expect("Liked refused" in (b["snapshot"] or ""), "the like was not refused: %s" % b["snapshot"])
        expect(
            any("a script's POST" in n and "browses only" in n for n in notes), "no note said why: %s" % notes
        )
        await act(http, "click", sid, "scout-token", ref=ref(snap, "button", "Read"))
        b = await act(http, "wait", sid, "scout-token", text="Read 200", ms=5000)
        expect("Read 200" in (b["snapshot"] or ""), "a GET from script failed: %s" % b["snapshot"])
        await act(http, "click", sid, "scout-token", ref=ref(snap, "button", "Solve"))
        b = await act(http, "wait", sid, "scout-token", text="Solved 200", ms=5000)
        expect("Solved 200" in (b["snapshot"] or ""), "a challenge answer was refused: %s" % b["snapshot"])
        # The beacon on load is a script's POST too, so it never arrives.
        sent = fx.script_posts[before:]
        expect(sent == ["/cdn-cgi/challenge-platform/answer"], "a browse session POSTed %s" % sent)
        expect(b["url"] == site("/app"), "the page moved: %s" % b["url"])
    finally:
        await close(http, sid, "scout-token")
    for url, want in [
        ("https://challenges.cloudflare.com/turnstile/v0/x", True),
        ("https://geo.captcha-delivery.com/captcha/check", True),
        ("https://www.google.com/recaptcha/api2/reload", True),
        ("https://shop.example/cdn-cgi/challenge-platform/h/b/flow", True),
        ("https://www.google.com/search", False),
        ("https://evilcaptcha-delivery.com/", False),
        ("https://shop.example/api/cdn-cgi/challenge-platform/", False),
        ("https://shop.example/cart", False),
    ]:
        expect(session.challenge_post(url) == want, "challenge_post(%s) is not %s" % (url, want))


async def t_script_act(http, fx):
    """An act session's page POSTs from script as any page would, its beacon included."""
    before = len(fx.script_posts)
    b = await opened(http, {"url": site("/app")})
    sid = b["id"]
    try:
        await act(http, "click", sid, ref=ref(b["snapshot"], "button", "Like"))
        b = await act(http, "wait", sid, text="Liked 200", ms=5000)
        expect("Liked 200" in (b["snapshot"] or ""), "the like failed: %s" % b["snapshot"])
        sent = fx.script_posts[before:]
        expect("/api/like" in sent and "/api/beacon" in sent, "posts that arrived: %s" % sent)
    finally:
        await close(http, sid)


async def t_tabs(http, fx):
    b = await opened(http, {"url": site("/")})
    sid = b["id"]
    try:
        b = await act(http, "click", sid, ref=ref(b["snapshot"], "link", "Open popup"))
        expect(b["tabs"] == 2 and b["url"].endswith("/popup"), b)
        expect(any("new tab" in n for n in b["notes"]), b["notes"])
        b = await act(http, "tabs", sid, action="list")
        expect([t["current"] for t in b["list"]] == [False, True], b["list"])
        b = await act(http, "tabs", sid, action="close", index=2)
        expect(b["tabs"] == 1 and b["url"] == site("/"), b)
    finally:
        await close(http, sid)


async def t_actions(http, fx):
    b = await opened(http, {"url": site("/long")})
    sid = b["id"]
    try:
        await act(http, "scroll", sid, dy=1500)
        scrolled = await browser.sessions["agent"].page().evaluate("window.scrollY")
        expect(scrolled > 0, "scroll left scrollY at %s" % scrolled)
        await act(http, "press", sid, key="Home")
        await act(http, "navigate", sid, url=site("/late"))
        await act(http, "wait", sid, text="Late text", ms=5000)
        await act(http, "wait", sid, want=422, text="Never appears", ms=500)
        b = await act(http, "screenshot", sid)
        expect(base64.b64decode(b["screenshot"])[:2] == b"\xff\xd8", "the screenshot is not a JPEG")
        expect("snapshot" not in b, "a screenshot also sent a snapshot")
        await act(http, "click", sid, want=422, ref="e99999")
        await act(http, "click", sid, want=400, ref="e1 >> css=a")
        b = await act(http, "navigate", sid, url=site("/alert"))
        expect(any("dialog" in n for n in b["notes"]), "no note of the alert: %s" % b["notes"])
        st, b = await call(http, "/session/snapshot", {"id": "not-the-id"})
        expect(st == 404, "a wrong id: %s %s" % (st, b))
    finally:
        await close(http, sid)


async def t_guard(http, fx, inner):
    b = await opened(http)
    sid = b["id"]
    try:
        for url in (
            inside("/"),
            inside("/", "127.0.0.1"),
            site("/", "denied.test"),
            site("/", "localhost"),
            inside("/", "[::1]"),
        ):
            b = await act(http, "navigate", sid, url=url)
            expect(any(n.startswith("refused") for n in b["notes"]), "%s was not refused: %s" % (url, b))
        # A refused redirect leaves Firefox's error page at the target's URL, so
        # what counts is that nothing arrived there, and that a note says so.
        for path in ("/to-inside", "/to-literal", "/to-denied"):
            b = await act(http, "navigate", sid, url=site(path))
            expect(
                not inner.seen,
                "the redirect from %s reached the private-network stand-in: %s" % (path, inner.seen),
            )
            expect(
                any(n.startswith("refused") for n in b["notes"]),
                "the redirect from %s was not refused: %s" % (path, b),
            )
        await act(http, "navigate", sid, url=site("/embeds"))
        await asyncio.sleep(2)
        expect(not inner.seen, "the private-network stand-in was reached: %s" % inner.seen)
        hosts = {h for _, _, h, _ in fx.seen}
        expect(not hosts & {"denied.test", "localhost"}, "a denied name reached the site: %s" % hosts)
    finally:
        await close(http, sid)


async def t_jars(http, fx):
    jar = browser.jar_path("site.test")
    b = await opened(http, {"url": site("/cookie")})
    b = await close(http, b["id"])
    expect(b["saved"] is False, b)
    expect(not os.path.exists(jar), "a session wrote the site's jar")
    b = await opened(http, {"url": site("/cookie"), "account": "test-acct"})
    b = await close(http, b["id"])
    expect(b["saved"] is True, b)
    with open(session.account_path("agent", "test-acct"), encoding="utf-8") as f:
        kept = json.load(f)
    expect(any(c["name"] == "visited" for c in kept["cookies"]), "the account jar lost the cookie")
    b = await opened(http, {"url": site("/echo"), "account": "test-acct"})
    await close(http, b["id"])
    expect("visited=yes" in b["snapshot"], "the account's cookie was not sent: " + b["snapshot"])
    b = await opened(http, {"url": site("/echo")})
    await close(http, b["id"])
    expect("visited" not in b["snapshot"], "a session without an account had the account's cookie")


async def t_cooldown(http, fx):
    with Outcomes() as seen:
        b = await opened(http, {"url": site("/wall", "other.test")})
        sid = b["id"]
        try:
            expect(any("blocked" in n for n in b["notes"]), "no note of the wall: %s" % b["notes"])
            expect(pacing.pacer.cooling_left("other.test") > 0, "the wall started no cooldown")
            b = await act(http, "navigate", sid, url=site("/", "other.test"))
            expect(any("cooling down" in n for n in b["notes"]), b["notes"])
            expect(fx.last("/", "other.test") is None, "a cooling site was loaded")
        finally:
            await close(http, sid)
    expect_outcomes(
        seen.lines,
        [
            {"site": "other.test", "result": "walled", "status": "403", "via": "session", "caller": "agent"},
            {"site": "other.test", "result": "cooling", "ms": "0", "via": "session", "caller": "agent"},
        ],
    )


SECRET = "p@ss w0rd!"  # a space, an @ and a ! so its URL-encoded forms differ


async def field_value(name):
    page = browser.sessions["agent"].page()
    return await page.evaluate("n => document.querySelector('[name=' + n + ']').value", name)


async def secret_refused(http, sid, snap, pw):
    """Refused for another site, over http, into a button and when too short; nothing typed."""
    await act(http, "type_secret", sid, want=403, ref=pw, text=SECRET, sites=["other.test"])
    # A suffix that does not start at a label is another site.
    await act(http, "type_secret", sid, want=403, ref=pw, text=SECRET, sites=["ite.test"])
    actions.SECRET_SCHEMES = ("https",)
    b = await act(http, "type_secret", sid, want=403, ref=pw, text=SECRET, sites=["site.test"])
    expect("not https" in b["error"], b)
    actions.SECRET_SCHEMES = ("https", "http")
    await act(
        http,
        "type_secret",
        sid,
        want=400,
        ref=ref(snap, "button", "Sign in"),
        text=SECRET,
        sites=["site.test"],
    )
    await act(http, "type_secret", sid, want=400, ref=pw, text="abc", sites=["site.test"])
    expect(await field_value("pass") == "", "a refused secret was typed")


async def secret_typed(http, fx, sid, snap, pw):
    """Typed for the item's site, masked in every reply, and posted with the form."""
    await act(
        http,
        "type_secret",
        sid,
        ref=ref(snap, "textbox", "User"),
        text="ada",
        sites=["site.test"],
        concealed=False,
    )
    # www. on the item's URL still means the site.
    b = await act(http, "type_secret", sid, ref=pw, text=SECRET, sites=["www.site.test"])
    expect(await field_value("pass") == SECRET, "the secret was not typed")
    expect(SECRET not in json.dumps(b), "the reply carries the secret: %s" % b["snapshot"])
    raw = await browser.sessions["agent"].snapshot(browser.sessions["agent"].current)
    print(
        "info  the aria snapshot %s a password field's value"
        % ("shows" if SECRET in raw else "does not show"),
        flush=True,
    )
    await act(http, "screenshot", sid)  # a password field shows dots

    b = await act(
        http, "type_secret", sid, ref=ref(snap, "textbox", "Code"), text=SECRET, sites=["site.test"]
    )
    expect(SECRET not in json.dumps(b), "the reply carries the secret: %s" % b["snapshot"])
    expect("[secret]" in b["snapshot"], "a text field's value is not masked:\n" + b["snapshot"])
    await act(http, "screenshot", sid, want=409)
    b = await act(http, "type_secret", sid, ref=pw, text=SECRET, sites=["site.test"], submit=True)
    expect(fx.posts[-1] == {"user": "ada", "pass": SECRET, "code": SECRET}, "posted %s" % fx.posts[-1:])
    expect(b["title"] == "Thanks", b)
    await act(http, "screenshot", sid)  # gone from the page with the navigation


async def secret_in_urls(http, sid):
    """Kept out of the URL a GET form puts it in, and out of a page that echoes it."""
    b = await act(http, "navigate", sid, url=site("/getlogin"))
    b = await act(
        http,
        "type_secret",
        sid,
        ref=ref(b["snapshot"], "textbox", "Password"),
        text=SECRET,
        sites=["site.test"],
        submit=True,
    )
    t = await act(http, "tabs", sid, action="list", snapshot=False)
    for out in (b, t):
        text = json.dumps(out)
        expect(SECRET not in text and quote_plus(SECRET) not in text, "a URL carries it: %s" % text)
    expect(b["url"].endswith("/next?pass=[secret]"), b["url"])

    b = await act(http, "navigate", sid, url=site("/echo-pass"))
    b = await act(
        http,
        "type_secret",
        sid,
        ref=ref(b["snapshot"], "textbox", "Password"),
        text=SECRET,
        sites=["site.test"],
    )
    expect(SECRET not in json.dumps(b), "the page's echo was sent back: %s" % b["snapshot"])
    expect("You typed [secret]" in b["snapshot"], b["snapshot"])
    await act(http, "screenshot", sid, want=409)


async def secret_in_frames(http, sid):
    """A field in another site's frame: refused for the frame on the page's item,
    and for the page on the frame's."""
    b = await act(http, "navigate", sid, url=site("/framed"))
    framed = ref(b["snapshot"], "textbox", "Password")
    b = await act(http, "type_secret", sid, want=403, ref=framed, text=SECRET, sites=["site.test"])
    expect("frame" in b["error"], b)
    b = await act(http, "type_secret", sid, want=403, ref=framed, text=SECRET, sites=["other.test"])
    expect("the page" in b["error"], b)


async def t_secret(http, fx):
    """type_secret: only an act token, only the item's site over https, and never sent back."""
    logged = []

    class Keep(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())

    keep = Keep()
    base.log.addHandler(keep)
    base.log.setLevel(logging.INFO)
    base.log.propagate = False
    actions.SECRET_SCHEMES = ("https", "http")  # the fixture site is http
    try:
        b = await opened(http, {"url": site("/login")}, token="scout-token")
        try:
            await act(
                http,
                "type_secret",
                b["id"],
                token="scout-token",
                want=403,
                ref=ref(b["snapshot"], "textbox", "Password"),
                text=SECRET,
                sites=["site.test"],
            )
        finally:
            await close(http, b["id"], token="scout-token")

        b = await opened(http, {"url": site("/login")})
        sid, snap = b["id"], b["snapshot"]
        pw = ref(snap, "textbox", "Password")
        try:
            await secret_refused(http, sid, snap, pw)
            await secret_typed(http, fx, sid, snap, pw)
            await secret_in_urls(http, sid)
            await secret_in_frames(http, sid)
        finally:
            await close(http, sid)
        leaked = [m for m in logged if SECRET in m or quote_plus(SECRET) in m]
        expect(not leaked, "the log carries the secret: %s" % leaked)
        expect(any("at site.test typed a secret" in m for m in logged), "no log line of the typing")
    finally:
        actions.SECRET_SCHEMES = ("https",)
        base.log.removeHandler(keep)
        base.log.setLevel(logging.NOTSET)
        base.log.propagate = True


async def t_tls(http, fx):
    """The session port's TLS: a kept key, TLS 1.3 only, and the pin the clients check."""
    ctx = tls.tls_context()
    key = os.path.join(base.DATA_DIR, "session-tls", "key.pem")
    with open(key, "rb") as f:
        first = hashlib.sha256(f.read()).hexdigest()
    tls.tls_files()
    with open(key, "rb") as f:
        expect(hashlib.sha256(f.read()).hexdigest() == first, "a second start made a new key")
    expect(os.stat(key).st_mode & 0o777 == 0o600, "the key is mode %o" % (os.stat(key).st_mode & 0o777))
    runner = web.AppRunner(session_port.session_app(), access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx)
    await tcp.start()
    port = bound_port(tcp)
    try:
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client.check_hostname = False
        client.verify_mode = ssl.CERT_NONE
        _, w = await asyncio.open_connection("127.0.0.1", port, ssl=client)
        peer = w.get_extra_info("ssl_object")
        der, version = peer.getpeercert(binary_form=True), peer.version()
        w.close()
        expect(version == "TLSv1.3", "negotiated %s" % version)
        pem = subprocess.run(
            ["openssl", "x509", "-inform", "DER", "-pubkey", "-noout"],
            input=der,
            capture_output=True,
            check=True,
        ).stdout
        spki = subprocess.run(
            ["openssl", "pkey", "-pubin", "-outform", "DER"], input=pem, capture_output=True, check=True
        ).stdout
        pin = "sha256//" + base64.b64encode(hashlib.sha256(spki).digest()).decode()
        expect(pin == tls.tls_pin(), "the served key is %s, tls_pin says %s" % (pin, tls.tls_pin()))
        old = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        old.check_hostname = False
        old.verify_mode = ssl.CERT_NONE
        old.maximum_version = ssl.TLSVersion.TLSv1_2
        try:
            _, w = await asyncio.open_connection("127.0.0.1", port, ssl=old)
            w.close()
            raise Fail("a TLS 1.2 client was let in")
        except (ssl.SSLError, ConnectionResetError):  # refused in the handshake, either way
            pass
        async with http.get("https://127.0.0.1:%d/session" % port, ssl=client) as r:
            expect(r.status == 401, "over TLS without a token: %s" % r.status)
    finally:
        await runner.cleanup()


async def t_reaper(http, fx):
    session_port.SESSION_IDLE_S = 1
    try:
        b = await opened(http)
        await asyncio.sleep(12)
        st, gone = await call(http, "/session/snapshot", {"id": b["id"]})
        expect(st == 404 and "idle" in gone["error"], "after idling: %s %s" % (st, gone))
        expect(not browser.sessions, "the reaper left the session open")
    finally:
        session_port.SESSION_IDLE_S = 300


async def main():
    global SITE_PORT, INSIDE_PORT, API
    fx = Fixture(site_handler)
    inner = Fixture(inside_handler)
    await fx.start()
    await inner.start()
    SITE_PORT, INSIDE_PORT = fx.port, inner.port
    runner = web.AppRunner(session_port.session_app(), access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    API = "http://127.0.0.1:%d" % bound_port(tcp)
    await browser.holder.ensure()
    reaper = asyncio.create_task(session_port.reap())
    tests = [
        ("auth", t_auth),
        ("open, click, back", t_open_click_back),
        ("a form, act", t_form_act),
        ("a form, browse only", t_form_browse),
        ("a script's POST, browse only", t_script_browse),
        ("a script's POST, act", t_script_act),
        ("tabs", t_tabs),
        ("scroll, press, wait, screenshot, refs", t_actions),
        ("the guard", lambda h, f: t_guard(h, f, inner)),
        ("type_secret", t_secret),
        ("the session port's TLS", t_tls),
        ("cookie jars", t_jars),
        ("a bot wall's cooldown", t_cooldown),
        ("the idle reaper", t_reaper),
    ]
    failed = 0
    only = os.environ.get("ONLY")
    tests = [t for t in tests if not only or only in t[0]]
    async with ClientSession() as http:
        for name, test in tests:
            try:
                await test(http, fx)
                print("ok    %s" % name, flush=True)
            except Exception as exc:
                failed += 1
                print("FAIL  %s: %s" % (name, exc), flush=True)
                if not isinstance(exc, Fail):
                    traceback.print_exc()
            for s in list(browser.sessions.values()):
                await session_port.close_session(s, "test cleanup")
    reaper.cancel()
    await runner.cleanup()
    await browser.holder.close()
    if PUBLIC:
        failed += 1
        print(
            "FAIL  a test asked for a public address, refused: %s" % ", ".join(sorted(set(PUBLIC))),
            flush=True,
        )
    print("%d of %d failed" % (failed, len(tests)) if failed else "all %d passed" % len(tests))
    return 1 if failed else 0


if __name__ == "__main__":
    import logging

    logging.basicConfig(
        level=os.environ.get("LOG", "WARNING"), format="%(levelname)s %(message)s", stream=sys.stdout
    )
    sys.exit(asyncio.run(main()))
