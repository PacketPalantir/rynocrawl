"""Tests for a handoff's life, its door and the agent's side of it: handoff.py,
handoff_port.py, tls.py's handoff certificate and session_port.py's two calls.

Run inside the image against servers on 127.0.0.1, never a real site:
tests/harness.py says how the tests are kept off them, and tests/run.sh runs
this file. The handoff port is the service's own, on :3011 over its own
certificate for site.test, which this test's client verifies as a browser would.

A stub View stands in for the live view: it relays what the test sends over
its WebSocket into the session's page, calling the core's sweep before each
click or Enter, as a view must.

A refusal is trusted only once it is shown to be the check's own doing:
bites() makes the request, sees it refused, breaks the one check, and sees the
same request go through.
"""

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import ssl
import sys
import time
from typing import Any
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import (
    Fail,
    Fixture,
    LinkLost,
    Outcomes,
    act,
    call,
    expect,
    link_lost,
    page_clean,
    sha,
    site,
    trust,
)


DATA = "/tmp/handoff-door-test"
PORT = 3011
DOOR = "https://site.test:%d" % PORT

harness.load_service(
    {
        "DATA_DIR": DATA,
        "SESSION_PORT": "0",
        # agent and scout may hand off. other holds a good session token and may not.
        "SESSION_CALLERS": "agent:act:%s scout:browse:%s other:act:%s"
        % (sha("agent-token"), sha("scout-token"), sha("other-token")),
        "SESSION_SOURCES": "127.0.0.1/32",
        "HANDOFF_PORT": str(PORT),
        "HANDOFF_URL": DOOR,
        "HANDOFF_SOURCES": "127.0.0.1/32",
        "HANDOFF_CALLERS": "agent scout",
        "SITE_GAP_MIN_MS": "200",
        "SITE_GAP_MAX_MS": "300",
        "GLOBAL_PER_MINUTE": "1000",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "300",
    }
)

from rynocrawl import (
    actions,
    base,
    browser,
    guard,
    handoff,
    handoff_port,
    handoff_settings,
    handoff_shown,
    handoff_sweep,
    handoff_view,
    pacing,
    session,
    session_port,
    tls,
)

import aiohttp
from aiohttp import web
from camoufox.async_api import AsyncCamoufox
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from playwright.async_api import Browser

SECRET = "hunter2 Tr0ub4dor&3"

CODE = "804213"

PAGES = {
    "/": "<title>Home</title><h1>Home</h1>",
    "/next": "<title>Next</title><h1>Second page</h1>",
    "/form": "<title>Form</title><form method='post' action='/submitted'>"
    "<input name='name' aria-label='Name' value='Ada'> "
    "<button type='submit' id='send'>Send</button></form>",
    # A page that writes what is typed into its own text, so only a mask keeps it from a reply.
    "/echo-pass": "<title>Echo</title>"
    "<input type='password' id='pw' aria-label='Password' oninput='say()'>"
    "<input id='otc' autocomplete='one-time-code' aria-label='Code' oninput='say()'>"
    "<p id='o'></p><script>function say() { document.getElementById('o').textContent = "
    "'You typed ' + document.getElementById('pw').value + ' and ' + "
    "document.getElementById('otc').value; }</script>",
    # A password field with a switch that shows what is typed, as a login form has.
    "/show": "<title>Show</title>"
    "<input type='password' id='pw' name='password' aria-label='Password'>"
    "<button type='button' id='show' onclick=\"document.getElementById('pw').type='text'\">Show</button>"
    "<p id='o'>Nothing yet</p>",
    # The same with nothing but its type to say the field holds a password, and
    # a page that writes what is typed into its own text.
    "/show-plain": "<title>Show</title>"
    "<input type='password' id='pw' aria-label='Field' oninput='say()'>"
    "<button type='button' id='show' onclick=\"document.getElementById('pw').type='text'\">Show</button>"
    "<p id='o'>Nothing yet</p><script>function say() { document.getElementById('o').textContent = "
    "'You typed ' + document.getElementById('pw').value; }</script>",
    # More password fields than one sweep reads, and as many as it does.
    "/many": "<title>Many</title>" + "<input type='password'>" * 51,
    "/fifty": "<title>Fifty</title>" + "<input type='password'>" * 50,
    # A form that sends by GET, so the password lands in the next page's URL.
    "/getlogin": "<title>Get login</title><form method='get' action='/next'>"
    "<input name='pass' type='password' id='pw' aria-label='Password'></form>",
    # A login form whose password field can show its text, and a line the page
    # may write the user name into.
    "/login": "<title>Login</title>"
    "<input type='password' id='pw' aria-label='Password' style='display:block;width:300px;height:40px'>"
    "<button type='button' id='eye' style='display:block;width:200px;height:50px' "
    "onclick=\"document.getElementById('pw').type='text'\">Show</button>"
    "<input id='user' aria-label='User' style='display:block;width:300px;height:40px'>"
    "<p id='o'>Nothing yet</p>",
}

WALL = (
    "<title>Just a moment...</title><p>checking</p><button id='solve' onclick='solve()'>I am human</button>"
    "<script>function solve() { fetch('/cdn-cgi/challenge-platform/answer', {method: 'POST', body: 'x=1'})"
    ".then(function () { location.reload(); }); }</script>"
)


class Site(Fixture):
    def __init__(self, handler):
        super().__init__(handler)
        self.posts = []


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
    if path == "/getlong":
        # /getlogin with a field of n characters before the password, so the
        # password sits where n puts it in the next page's address.
        pad = "p" * int(request.query.get("n", "0"))
        return html(
            "<title>Get long</title><form method='get' action='/next'>"
            "<input type='hidden' name='pad' value='%s'>"
            "<input name='pass' type='password' id='pw' aria-label='Password'></form>" % pad
        )
    if path == "/submitted" and request.method == "POST":
        fx.posts.append(dict(await request.post()))
        return html("<title>Thanks</title><p>Thanks</p>")
    if path == "/wall":
        # A wall until the challenge's answer has set its cookie.
        if "cf_clearance=ok" in request.headers.get("Cookie", ""):
            return html("<title>Welcome</title><h1>Welcome</h1>")
        return html(WALL, status=403)
    if path == "/cdn-cgi/challenge-platform/answer" and request.method == "POST":
        # The wall's cookie, and beside it one that logs the person in.
        reply = web.Response(text="ok")
        reply.headers.add("Set-Cookie", "cf_clearance=ok; Path=/")
        reply.headers.add("Set-Cookie", "sid=the-person; Path=/")
        return reply
    return html("<title>Missing</title>", status=404)


async def inside_handler(fx, request):
    return web.Response(text="secret")


# -- the stub view ------------------------------------------------------------------

STATIC = os.path.join(DATA, "stub-static")


class Stub(handoff.View):
    """What the live view does, as far as the core can tell: it relays input into the
    session's tab and calls the sweep before each click or Enter."""

    name = "live"
    html = "stub.html"
    assets = ("stub.js",)
    static_dir = STATIC
    trees = {"lib": os.path.join(STATIC, "lib")}
    made: list["Stub"] = []
    fail_open = False
    slow_open = 0.0  # seconds open() takes, as the VNC view's start does

    def __init__(self, s, sweep):
        super().__init__(s, sweep)
        self.opened = 0
        self.ends: list[str] = []
        self.sockets = 0
        Stub.made.append(self)

    async def open(self):
        if Stub.fail_open:
            raise RuntimeError("the stub was told not to open")
        await asyncio.sleep(Stub.slow_open)
        self.opened += 1

    async def serve(self, ws):
        self.sockets += 1
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            cmd = json.loads(msg.data)
            page = self.session.page()
            self.last_input = time.monotonic()
            try:
                if cmd["do"] == "click":
                    await self.sweep()
                    await page.click(cmd["sel"])
                elif cmd["do"] == "type":
                    await page.click(cmd["sel"])
                    await page.keyboard.type(cmd["text"])
                elif cmd["do"] == "press":
                    if cmd["key"] == "Enter":
                        await self.sweep()
                    await page.keyboard.press(cmd["key"])
                elif cmd["do"] == "title":
                    await page.wait_for_function("t => document.title === t", arg=cmd["is"], timeout=15000)
                elif cmd["do"] == "run":
                    await page.evaluate(cmd["js"])
                elif cmd["do"] == "hand-back":
                    self.handed_back = True
                    return
                await ws.send_json({"ok": True})
            except Exception as exc:
                await ws.send_json({"ok": False, "error": str(exc)[:300]})

    async def close(self, end):
        self.ends.append(end)

    def url(self):
        page = self.session.current
        return page.url if page is not None else None


def write_static():
    os.makedirs(os.path.join(STATIC, "lib"), exist_ok=True)
    files = {
        "stub.html": "<!doctype html><title>Stub view</title><script src='/static/stub.js'></script>",
        "stub.js": "// the stub view's script\n",
        "lib/a.js": "// a file under a directory\n",
        "lib/notes.txt": "a kind of file that is not served\n",
        "secret.js": "// beside the served files, and not one of them\n",
    }
    for name, text in files.items():
        with open(os.path.join(STATIC, name), "w", encoding="utf-8") as f:
            f.write(text)
    link = os.path.join(STATIC, "lib", "out.js")
    if not os.path.islink(link):
        os.symlink(os.path.join(STATIC, "secret.js"), link)


# -- the agent, over the session port -----------------------------------------------


async def opened(http, url=None, token="agent-token"):
    st, b = await call(http, "/session/open", {"url": url} if url else {}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    return b


async def ask(http, sid, token="agent-token", want=200, **body):
    """POST /session/handoff, and its reply."""
    st, b = await call(http, "/session/handoff", {"id": sid, **body}, token)
    expect(st == want, "handoff answered %s, wanted %s: %s" % (st, want, json.dumps(b)[:600]))
    return b


async def state(http, sid, wait=0, token="agent-token", want=200):
    st, b = await call(http, "/session/handoff?id=%s&wait=%d" % (sid, wait), None, token, "GET")
    expect(st == want, "the handoff's state answered %s, wanted %s: %s" % (st, want, json.dumps(b)[:600]))
    return b


async def until(http, sid, wanted, within=20):
    """The reply of GET /session/handoff once the state is wanted."""
    deadline = time.monotonic() + within
    while True:
        b = await state(http, sid, wait=5)
        if b["state"] == wanted:
            return b
        if time.monotonic() > deadline:
            raise Fail("the handoff is %s after %ds, wanted %s" % (b["state"], within, wanted))


# -- the person, over the handoff port ----------------------------------------------


LINK = re.compile(r"https://site\.test:3011/h/([A-Za-z0-9_-]{22})#([A-Za-z0-9_-]{43})")


class Person:
    """One browser at the door: the link it was given and the cookie its claim set."""

    def __init__(self, link):
        m = LINK.fullmatch(link)
        if m is None:
            raise Fail("the link is %r" % link)
        self.id, self.token = m.groups()
        self.path = "/h/" + self.id
        self.cookie = None
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        self.sockets = []

    async def close(self):
        for ws in self.sockets:
            with contextlib.suppress(Exception):
                await ws.close()
        await self.http.close()

    def headers(self, origin=DOOR, host=None, cookie=True, extra=None):
        out = dict(extra or {})
        if origin:
            out["Origin"] = origin
        if host:
            out["Host"] = host
        if cookie is True and self.cookie:
            out["Cookie"] = "%s=%s" % (handoff_port.COOKIE, self.cookie)
        elif isinstance(cookie, str):
            out["Cookie"] = "%s=%s" % (handoff_port.COOKIE, cookie)
        return out

    async def get(self, path="", origin=None, **how):
        """(status, body text, headers) of a GET, which a browser sends no Origin with."""
        url = DOOR + (path if path.startswith("/static") or path.startswith("/x") else self.path + path)
        async with self.http.get(url, headers=self.headers(origin, **how), ssl=trust()) as r:
            return r.status, await r.text(), r.headers

    async def post(self, path, body=None, **how):
        async with self.http.post(
            DOOR + self.path + path, json=body, headers=self.headers(**how), ssl=trust()
        ) as r:
            return r.status, await r.text(), r

    async def about(self, token=None, **how):
        """(status, body text) of the page's /about, which reads the link and spends nothing."""
        st, text, _ = await self.post("/about", {"token": self.token if token is None else token}, **how)
        return st, text

    async def claim(self, token=None, **how):
        st, text, r = await self.post("/claim", {"token": self.token if token is None else token}, **how)
        if st == 200:
            morsel = r.cookies[handoff_port.COOKIE]
            self.cookie = morsel.value
            self.morsel = morsel
        return st, text

    async def ws(self, **how):
        ws = await self.http.ws_connect(
            DOOR.replace("https", "wss") + self.path + "/ws", headers=self.headers(**how), ssl=trust()
        )
        self.sockets.append(ws)
        return ws

    async def ws_status(self, **how):
        """The status a WebSocket's handshake is refused with, or 101."""
        try:
            ws = await self.ws(**how)
        except aiohttp.WSServerHandshakeError as exc:
            return exc.status
        await ws.close()
        return 101


async def do(ws, **cmd):
    await ws.send_json(cmd)
    reply = await asyncio.wait_for(ws.receive_json(), 30)
    expect(reply.get("ok"), "the stub could not %s: %s" % (cmd, reply))


# An address the agent asked from that is not the person's. Every request here
# comes from 127.0.0.1, and a browse session's link is refused to its asker.
ELSEWHERE = ipaddress.ip_address("192.0.2.7")


def asked_elsewhere(person):
    """Have person's handoff be one its agent asked for from another machine."""
    handoff.handoffs[person.id].asker = ELSEWHERE


async def taken(http, url=None, token="agent-token", **body):
    """A session with a handoff a person has claimed: (session id, the person, its Handoff)."""
    sid = (await opened(http, url, token))["id"]
    told = await ask(http, sid, token, **body)
    person = Person(told["link"])
    if token == "scout-token":
        asked_elsewhere(person)
    st, text = await person.claim()
    expect(st == 200, "the claim answered %s: %s" % (st, text))
    return sid, person, handoff.handoffs[person.id]


async def bites(owner, name, request, refused=403, broken=lambda *a, **k: True):
    """request() is refused, and with owner.name broken it is not: the refusal is that
    check's, and a test that passes on it would fail if the check were gone."""
    st = await request()
    expect(st == refused, "%s: answered %s, wanted the refusal %s" % (name, st, refused))
    real = getattr(owner, name)
    setattr(owner, name, broken)
    try:
        st = await request()
    finally:
        setattr(owner, name, real)
    expect(
        st != refused, "%s: still refused (%s) with the check broken: another check refuses it" % (name, st)
    )
    return st


async def shut_out(person):
    """Whether the person's cookie no longer opens anything: refused, or the port is gone."""
    try:
        st, _, _ = await person.get("/info")
    except aiohttp.ClientConnectorError:
        return True
    return st == 403


async def listening():
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", PORT), 3)
    except OSError:
        return False
    w.close()
    return True


async def closed_soon(what):
    for _ in range(50):
        if not await listening():
            return
        await asyncio.sleep(0.1)
    raise Fail("the handoff port still listens %s" % what)


# -- the tests ----------------------------------------------------------------------


def cert_names(cert):
    """(the names and addresses a certificate file is for, the days it has left)."""
    with open(cert, "rb") as f:
        made = x509.load_pem_x509_certificate(f.read())
    san = made.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    names = san.get_values_for_type(x509.DNSName) + [str(a) for a in san.get_values_for_type(x509.IPAddress)]
    return names, (made.not_valid_after_utc.timestamp() - time.time()) / 86400


def read(path):
    with open(path, "rb") as f:
        return f.read()


def loaded(path):
    return x509.load_pem_x509_certificate(read(path))


def spki(public):
    return public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def private_keys(folder):
    """The public half of every private key in a file under folder."""
    found = []
    for where, _, names in os.walk(folder):
        for name in names:
            with contextlib.suppress(OSError):
                data = read(os.path.join(where, name))
                if b"PRIVATE KEY" in data:
                    found.append(spki(serialization.load_pem_private_key(data, None).public_key()))
    return found


def verifies(ca, cert, kind=None, host=None):
    """Whether openssl takes cert as signed by ca, and as host's when one is given."""
    named = ("-verify_ip" if kind == "IP" else "-verify_hostname", host) if host else ()
    return tls.openssl("verify", "-CAfile", ca, *named, cert, check=False).returncode == 0


def signed(folder, name, authority, leaf):
    """An authority with the extensions the service gives one for authority, a (kind,
    host), and a certificate it signs for leaf: (the authority's file, the
    certificate's). The service keeps no authority's key, so this makes its own."""
    ca, key, request, cert = (os.path.join(folder, name + end) for end in (".ca", ".cakey", ".csr", ".pem"))
    tls.openssl("genpkey", "-algorithm", "EC", *tls.EC_KEY, "-out", key)
    tls.openssl(
        *("req", "-x509", "-new", "-key", key, "-days", "30", "-subj", "/CN=a test authority"),
        *tls.addext(tls.ca_extensions(*authority)),
        *("-out", ca),
    )
    tls.openssl(
        *("req", "-new", "-newkey", "ec", *tls.EC_KEY, "-nodes", "-subj", "/CN=a test leaf"),
        *tls.addext(tls.leaf_extensions(*leaf)),
        *("-keyout", cert + ".key", "-out", request),
    )
    tls.openssl(
        *("x509", "-req", "-in", request, "-CA", ca, "-CAkey", key, "-set_serial", "7", "-days", "30"),
        *("-copy_extensions", "copyall", "-out", cert),
    )
    return ca, cert


def t_authority():
    """The authority a device trusts signs for HANDOFF_URL's host alone, and its key is
    in no file."""
    key, cert = tls.handoff_tls_files()
    ca = tls.handoff_ca_file()
    folder = os.path.dirname(key)
    expect(
        sorted(os.listdir(folder)) == ["ca.pem", "cert.pem", "key.pem"], "it holds %s" % os.listdir(folder)
    )
    made, leaf = loaded(ca), loaded(cert)
    kept = private_keys(DATA) + private_keys("/tmp")
    expect(spki(leaf.public_key()) in kept, "the served certificate's key is not on the volume")
    expect(spki(made.public_key()) not in kept, "the authority's private key is in a file")
    basic = made.extensions.get_extension_for_class(x509.BasicConstraints)
    expect(basic.critical and basic.value.ca and basic.value.path_length == 0, "the authority: %s" % basic)
    names = made.extensions.get_extension_for_class(x509.NameConstraints)
    permitted = [n.value for n in names.value.permitted_subtrees or []]
    expect(names.critical and permitted == ["site.test"], "it may sign for %s" % permitted)
    expect(
        names.value.excluded_subtrees and len(names.value.excluded_subtrees) == 2, "addresses are not barred"
    )
    own = leaf.extensions.get_extension_for_class(x509.BasicConstraints)
    expect(own.critical and not own.value.ca, "the served certificate is an authority: %s" % own)
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    expect(list(usage) == [x509.oid.ExtendedKeyUsageOID.SERVER_AUTH], "it is for %s" % list(usage))
    expect(leaf.issuer == made.subject and leaf.subject != made.subject, "the authority did not sign it")
    # openssl takes the served certificate for the host, under the authority, and for no other name.
    expect(verifies(ca, cert, "DNS", "site.test"), "openssl does not take it for site.test")
    expect(not verifies(ca, cert, "DNS", "other.test"), "openssl takes it for other.test")
    expect(not verifies(cert, cert), "the served certificate verifies as its own authority")
    # An authority with the same extensions cannot sign for another name. Each
    # refusal is the constraint's: the same authority signs for its own host.
    work = os.path.join(DATA, "authority-test")
    os.makedirs(work, exist_ok=True)
    site_test, address = ("DNS", "site.test"), ("IP", "192.0.2.74")
    cases = [
        (site_test, site_test, True),
        (site_test, ("DNS", "accounts.example.com"), False),
        (site_test, address, False),
        (site_test, ("IP", "fd00::74"), False),
        (address, address, True),
        (address, ("IP", "192.0.2.75"), False),
        (address, ("IP", "fd00::74"), False),
        (address, ("DNS", "accounts.example.com"), False),
        (("IP", "fd00::74"), ("IP", "fd00::74"), True),
        (("IP", "fd00::74"), ("IP", "fd00::75"), False),
        (("IP", "fd00::74"), address, False),
    ]
    for i, (authority, name, good) in enumerate(cases):
        got = verifies(*signed(work, "case%d" % i, authority, name))
        expect(got == good, "an authority for %s signing for %s verifies: %s" % (authority[1], name[1], got))
    # With the authority's certificate gone, as in a volume an older build
    # left, the port reads nothing, and a start makes all three again.
    os.remove(ca)
    try:
        tls.handoff_tls_files(make=False)
    except RuntimeError:
        pass
    else:
        raise Fail("with make off a certificate with no authority was served")
    tls.handoff_tls_files()
    expect(os.path.exists(ca) and verifies(ca, cert, "DNS", "site.test"), "the authority was not made again")
    expect(spki(loaded(ca).public_key()) != spki(made.public_key()), "the same authority came back")


def t_made_whole():
    """The three files are made together or not at all: a key that is not the
    certificate's is made again, and a make that stops partway leaves a set
    the next start can serve."""
    key, cert = tls.handoff_tls_files()
    folder, ca = os.path.dirname(key), tls.handoff_ca_file()
    beside = os.path.dirname(folder)

    def unfinished():
        return [n for n in os.listdir(beside) if n.startswith("handoff-tls.")]

    # Another key beside the certificate, as a start that stopped mid-write once left.
    was = read(cert)
    tls.openssl("genpkey", "-algorithm", "EC", *tls.EC_KEY, "-out", key)
    expect(not tls.key_matches(key, cert), "a key of another pair matches the certificate")
    tls.handoff_context()
    expect(read(cert) != was and tls.key_matches(key, cert), "a mismatched pair was kept")
    expect(verifies(ca, cert, "DNS", "site.test"), "the pair made again does not verify")
    # openssl fails as it signs: what was served is served still, and nothing is left behind.
    held = {name: read(os.path.join(folder, name)) for name in os.listdir(folder)}
    real_openssl, calls = tls.openssl, []

    def failing(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 4:
            raise RuntimeError("openssl was stopped")
        return real_openssl(*args, **kwargs)

    with (
        mock.patch.object(tls, "openssl", failing),
        mock.patch.object(tls, "handoff_cert_good", lambda *a: False),
    ):
        try:
            tls.handoff_tls_files()
        except RuntimeError:
            pass
        else:
            raise Fail("a make whose signing failed passed")
    now = {name: read(os.path.join(folder, name)) for name in os.listdir(folder)}
    expect(
        now == held and sorted(now) == ["ca.pem", "cert.pem", "key.pem"],
        "a failed make left %s" % sorted(now),
    )
    expect(not unfinished(), "a failed make left %s beside it" % unfinished())
    tls.handoff_context()
    stopped_at_swap(key, cert, folder, unfinished)


def stopped_at_swap(key, cert, folder, unfinished):
    """The service stops between putting the old directory aside and the new one in
    place: the next start makes a whole set."""
    real_rename, renames = os.rename, []

    def stopped(src, dst):
        renames.append(dst)
        if len(renames) >= 2:
            raise OSError("the service was stopped")
        return real_rename(src, dst)

    with (
        mock.patch.object(os, "rename", stopped),
        mock.patch.object(tls, "handoff_cert_good", lambda *a: False),
    ):
        try:
            tls.handoff_tls_files()
        except OSError:
            pass
        else:
            raise Fail("a make stopped at its swap passed")
    expect(not os.path.exists(folder) and unfinished(), "stopped at the swap: %s" % unfinished())
    tls.handoff_context()
    held = sorted(os.listdir(folder))
    expect(held == ["ca.pem", "cert.pem", "key.pem"], "the next start made %s" % held)
    expect(not unfinished() and tls.key_matches(key, cert), "the next start left %s" % unfinished())
    expect(os.stat(folder).st_mode & 0o777 == 0o700, "its folder is %o" % (os.stat(folder).st_mode & 0o777))


async def t_tls(http, fx):
    """The handoff port's certificate: made once, for HANDOFF_URL's host, with a key
    only the service reads, and made again when the host changes or its time runs low."""
    expect(not await listening(), "the port listens before any handoff")
    await asyncio.to_thread(t_authority)
    await asyncio.to_thread(t_made_whole)
    key, cert = tls.handoff_tls_files()
    folder = os.path.dirname(key)
    expect(os.stat(key).st_mode & 0o777 == 0o600, "the key is mode %o" % (os.stat(key).st_mode & 0o777))
    expect(os.stat(folder).st_mode & 0o777 == 0o700, "its folder is %o" % (os.stat(folder).st_mode & 0o777))
    first = read(cert)
    tls.handoff_tls_files()
    expect(read(cert) == first, "a second start made a new certificate")
    names, days = cert_names(cert)
    expect(names == ["site.test"] and 824 < days <= 825, "the certificate: %s, %d days" % (names, days))
    real = handoff.HANDOFF_URL
    try:
        handoff.HANDOFF_URL = handoff_settings.parse_origin("https://192.0.2.74:3011")
        tls.handoff_tls_files()
        expect(cert_names(cert)[0] == ["192.0.2.74"], "for an address it names %s" % cert_names(cert)[0])
    finally:
        handoff.HANDOFF_URL = real
        tls.handoff_context()
    expect(cert_names(cert)[0] == ["site.test"], "back on site.test it names %s" % cert_names(cert)[0])
    # A certificate close to its end is made again.
    real_days = tls.HANDOFF_CERT_DAYS
    tls.HANDOFF_CERT_DAYS = 20
    try:
        os.remove(cert)
        tls.handoff_tls_files()
        expect(cert_names(cert)[1] < 21, "a 20-day certificate has %d days" % cert_names(cert)[1])
    finally:
        tls.HANDOFF_CERT_DAYS = real_days
    tls.handoff_context()
    expect(cert_names(cert)[1] > 824, "a certificate with 20 days left was kept")
    # The deployment's own pair is served as it is, and off is off.
    try:
        handoff.HANDOFF_TLS_CERT, handoff.HANDOFF_TLS_KEY = cert, key
        expect(tls.handoff_tls_files() == (key, cert), "HANDOFF_TLS_CERT and _KEY were not used")
        expect(tls.authority_fingerprint() is None, "the reply names an authority the service did not make")
    finally:
        handoff.HANDOFF_TLS_CERT = handoff.HANDOFF_TLS_KEY = None
    try:
        handoff.HANDOFF_TLS = False
        expect(tls.handoff_context() is None and tls.handoff_fingerprint() is None, "TLS off made a context")
    finally:
        handoff.HANDOFF_TLS = True
        tls.handoff_context()
    await tls_on_the_wire(http)


async def authority_for_a_client(http, fingerprint):
    """The authority's certificate as a client asks for it, for a token that may hand off."""
    path = "/session/handoff/authority"
    st, b = await call(http, path, method="GET")
    ca = read(tls.handoff_ca_file()).decode("ascii")
    expect((st, b) == (200, {"certificate": ca, "fingerprint": fingerprint}), "it got %s %s" % (st, b))
    st, b = await call(http, path, method="GET", token="other-token")
    expect(st == 403 and "certificate" not in b, "a token with no handoff got %s %s" % (st, b))
    handoff.HANDOFF_TLS_CERT = tls.handoff_ca_file()
    try:
        st, b = await call(http, path, method="GET")
        expect(st == 200 and b["certificate"] is None, "with a certificate of its own: %s %s" % (st, b))
    finally:
        handoff.HANDOFF_TLS_CERT = None


async def tls_on_the_wire(http):
    """TLS 1.3 only, the name checked, and the fingerprint the agent's reply carries."""
    sid = (await opened(http))["id"]
    told = await ask(http, sid)
    try:
        _, w = await asyncio.open_connection("site.test", PORT, ssl=trust())
        peer = w.get_extra_info("ssl_object")
        der, version = peer.getpeercert(binary_form=True), peer.version()
        w.close()
        expect(version == "TLSv1.3", "negotiated %s" % version)
        # The reply carries the fingerprint of what a device trusts: the authority,
        # which signed the certificate the port serves.
        ca = ssl.PEM_cert_to_DER_cert(read(tls.handoff_ca_file()).decode("ascii"))
        want = tls.colons(hashlib.sha256(ca).hexdigest().upper())
        expect(told["fingerprint"] == want, "the reply's fingerprint %s, the authority's %s" % (told, want))
        expect(re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", want), "the fingerprint reads %s" % want)
        await authority_for_a_client(http, want)
        expect(
            der != ca and der == ssl.PEM_cert_to_DER_cert(read(tls.handoff_tls_files()[1]).decode("ascii")),
            "the port serves something other than the certificate the authority signed",
        )
        old = trust()
        old.maximum_version = ssl.TLSVersion.TLSv1_2
        try:
            _, w = await asyncio.open_connection("site.test", PORT, ssl=old)
            w.close()
            raise Fail("a TLS 1.2 client was let in")
        except (ssl.SSLError, ConnectionResetError):
            pass
        try:
            _, w = await asyncio.open_connection("other.test", PORT, ssl=trust())
            w.close()
            raise Fail("the certificate passed for other.test")
        except ssl.SSLCertVerificationError:
            pass
    finally:
        await ask(http, sid, cancel=True)
    await closed_soon("after the cancel")


async def t_callers(http, fx):
    """Only a token HANDOFF_CALLERS names may ask, wait or cancel."""
    sid = (await opened(http, token="other-token"))["id"]
    b = await ask(http, sid, token="other-token", want=403)
    expect(b.get("code") == "HANDOFF_REFUSED" and "HANDOFF_CALLERS" in b["error"], b)
    await state(http, sid, token="other-token", want=403)
    await ask(http, sid, token="other-token", want=403, cancel=True)
    expect(not handoff.history and not await listening(), "a refused caller started something")
    st, b = await call(http, "/session/handoff", {"id": sid}, token="wrong")
    expect(st == 401, "an unknown token: %s %s" % (st, b))
    st, b = await call(http, "/session/handoff", {"id": sid}, token=None)
    expect(st == 401, "no token: %s %s" % (st, b))

    async def asked():
        st, _ = await call(http, "/session/handoff", {"id": sid}, token="other-token")
        return st

    expect(await bites(session_port, "may_handoff", asked) == 200, "with the check broken it did not start")
    await call(http, "/session/handoff", {"id": sid, "cancel": True}, token="agent-token")
    expect(handoff.live_for(browser.sessions[sid]) is not None, "another token cancelled it")
    real = session_port.may_handoff
    session_port.may_handoff = lambda caller: True
    try:
        await ask(http, sid, token="other-token", cancel=True)
    finally:
        session_port.may_handoff = real
    await asked_wrongly(http)


async def asked_wrongly(http):
    """What is asked for is checked before anything starts."""
    # Another token's session is no session at all, as for every session call.
    mine = (await opened(http))["id"]
    await ask(http, mine, token="scout-token", want=404)
    # With no HANDOFF_PORT there is no handoff to ask for.
    handoff.HANDOFF_PORT = 0
    try:
        b = await ask(http, mine, want=501)
        expect(b.get("code") == "HANDOFF_OFF", b)
    finally:
        handoff.HANDOFF_PORT = PORT
    await ask(http, mine, want=400, view="telnet")
    await ask(http, mine, want=400, view=7)
    await ask(http, mine, want=400, reason="x" * 501)
    await ask(http, mine, want=400, cancel="yes")
    b = await ask(http, mine, want=409, view="vnc")
    expect(b.get("code") == "VIEW_OFF", b)
    await state(http, mine, want=404)
    st, b = await call(http, "/session/handoff?id=%s&wait=51" % mine, None, method="GET")
    expect(st == 400, "wait=51: %s %s" % (st, b))
    expect(not handoff.history.get(mine), "a refused request left a handoff: %s" % handoff.history)


async def t_link(http, fx):
    """The link: a GET spends nothing, the first claim wins, and a second finds nothing."""
    sid = (await opened(http, site("/")))["id"]
    told = await ask(http, sid, reason="A CAPTCHA\non the\x00sign-in page")
    expect(told["state"] == "pending" and told["view"] == "live" and told["left"] == 2, told)
    expect(0 < told["expiresS"] <= 600 and 600 < told["endsS"] <= 900, told)
    person = Person(told["link"])
    other = Person(told["link"])
    try:
        await link_unclaimed(http, sid, person, other)
        await link_about(person, other)
        await link_claimed(http, sid, person, other)
        await link_static(person)

        async def again():
            st, _ = await other.claim(token=person.token)
            return st

        # The refused claims above are this address's, and the limit would answer first.
        handoff_port.refused.clear()
        expect(await bites(handoff_port, "takes", again) == 200, "with the check broken a second claim won")
    finally:
        await person.close()
        await other.close()
        await ask(http, sid, cancel=True)


async def link_unclaimed(http, sid, person, other):
    """GETs spend nothing, and a wrong token, a wrong shape and a wrong id claim nothing."""
    h = handoff.handoffs[person.id]
    # Kept as a hash: nothing in memory opens the door.
    expect(
        h.token == sha(person.token) and person.token not in repr(vars(h)), "the token is kept: %s" % vars(h)
    )
    for _ in range(3):
        st, text, headers = await person.get()
        expect(st == 200 and "Stub view" in text, "the view's page: %s %s" % (st, text[:200]))
    expect(person.token not in text and sid not in text, "the page carries more: %s" % text)
    # A link that never was has the plain page, which claims and says what it is told.
    async with person.http.get(DOOR + "/h/" + "B" * 22, ssl=trust()) as r:
        plain = await r.text()
        expect(
            r.status == 200 and "/static/claim.js" in plain and "Stub" not in plain,
            "the plain page: %s" % plain,
        )
    csp = headers.get("Content-Security-Policy", "")
    expect("default-src 'self'" in csp and "frame-ancestors 'none'" in csp, "CSP: %s" % csp)
    expect("unsafe" not in csp and "*" not in csp, "CSP: %s" % csp)
    expect(headers.get("Referrer-Policy") == "no-referrer", "Referrer-Policy: %s" % headers)
    expect(headers.get("Cache-Control") == "no-store", "Cache-Control: %s" % headers)
    expect(headers.get("X-Content-Type-Options") == "nosniff", "nosniff: %s" % headers)
    st, text, headers = await person.get("/static/claim.js")
    expect(st == 200 and "location.hash" in text, "claim.js: %s" % st)
    expect(headers.get("Content-Security-Policy") == csp, "a static file's headers: %s" % headers)
    expect((await state(http, sid))["state"] == "pending", "a GET spent the link")
    st, text = await other.claim(token="A" * 43)
    expect(st == 403 and "not valid" in text, "a wrong token: %s %s" % (st, text))
    st, text, _ = await other.post("/claim", ["not", "an", "object"])
    expect(st == 403, "a claim that is no object: %s %s" % (st, text))
    stranger = Person(DOOR + "/h/" + "B" * 22 + "#" + person.token)
    try:
        st, text = await stranger.claim()
        expect(st == 403 and "not valid" in text, "a right token for another id: %s %s" % (st, text))
    finally:
        await stranger.close()
    expect(h.state == "pending", "a refused claim opened it")


async def link_about(person, other):
    """/about tells the token's holder what the splash shows, spends nothing, and says
    no more. A wrong token is refused as a claim's is."""
    h = handoff.handoffs[person.id]
    st, text = await other.about(token="A" * 43)
    expect(st == 403 and "not valid" in text, "a wrong token's about: %s %s" % (st, text))
    st, text = await other.about(token=None, origin=None)
    expect(st == 403, "an about with no Origin: %s %s" % (st, text))
    for _ in range(2):
        st, text = await person.about()
        expect(st == 200, "the about: %s %s" % (st, text))
        about = json.loads(text)
        expect(
            about["view"] == "live" and about["reason"] == "A CAPTCHA on the sign-in page",
            "the about: %s" % about,
        )
        expect(
            about["site"] == "site.test" and about["idleS"] == handoff.HANDOFF_IDLE_S, "the about: %s" % about
        )
        expect(set(about) == {"view", "reason", "site", "endsIn", "idleS"}, "the about says more: %s" % about)
    expect(h.state == "pending" and h.token == sha(person.token), "the about spent the link")
    expect(person.cookie is None and person.token not in text, "the about: %s" % text)
    # The about's refusals above count as wrong claims. The claims that follow
    # count from none, as t_link's do.
    handoff_port.refused.clear()


async def link_claimed(http, sid, person, other):
    """The claim: the long poll hears of it, the cookie is the claimer's alone, and the
    link is spent."""
    h = handoff.handoffs[person.id]
    polling = asyncio.ensure_future(state(http, sid, wait=30))
    await asyncio.sleep(0.5)
    began = time.monotonic()
    st, text = await person.claim()
    expect(st == 200 and json.loads(text) == {"view": "live"}, "the claim: %s %s" % (st, text))
    b = await asyncio.wait_for(polling, 5)
    expect(b["state"] == "open", "the poll after the claim: %s" % b)
    expect(time.monotonic() - began < 4, "the poll took %.1fs to hear" % (time.monotonic() - began))
    m = person.morsel
    expect(m["httponly"] and m["secure"] and m["samesite"] == "Strict", "the cookie: %s" % m.OutputString())
    expect(m["path"] == person.path and m.key.startswith("__Secure-"), "the cookie: %s" % m.OutputString())
    # As long as the handoff can last. Kept to the idle limit, the cookie was gone
    # 3 minutes in with the person still at the page, and their Hand back refused.
    age = int(m["max-age"])
    expect(
        handoff.HANDOFF_IDLE_S < age <= 901, "the cookie's age is not the handoff's: %s" % m.OutputString()
    )
    expect(
        abs(age - (h.lasts_for() + 1)) <= 2, "the cookie's age %d, the handoff's %.0f" % (age, h.lasts_for())
    )
    expect(h.token is None and h.cookie == sha(person.cookie), "after the claim: %s %s" % (h.token, h.cookie))
    expect(person.cookie not in repr(vars(h)), "the cookie is kept: %s" % vars(h))
    expect(Stub.made[-1].opened == 1, "the view opened %d times" % Stub.made[-1].opened)
    # A second claim, by the same browser or another, finds nothing to take.
    st, text = await person.claim()
    expect(st == 403 and "not valid" in text, "the same browser's second claim: %s %s" % (st, text))
    st, text = await other.claim(token=person.token)
    expect(st == 403 and other.cookie is None, "another browser's claim of a spent link: %s" % st)
    expect(h.cookie == sha(person.cookie), "a refused claim changed the cookie")
    # The claimed browser has what the page shows, and its socket. No other has.
    st, text, _ = await other.get("/info")
    expect(st == 403, "a browser without the cookie read the handoff: %s %s" % (st, text))
    expect(await other.ws_status() == 403, "a browser without the cookie opened the socket")
    st, text, _ = await person.get("/info")
    info = json.loads(text)
    expect(info["reason"] == "A CAPTCHA on the sign-in page" and info["view"] == "live", info)
    # What the clock and the address in the page's header read.
    expect(info["site"] == "site.test" and info["idleS"] == handoff.HANDOFF_IDLE_S, info)
    expect(0 < info["expiresS"] <= handoff.HANDOFF_IDLE_S and info["expiresS"] <= info["endsIn"], info)
    expect(0 <= info["heldS"] < 30, "held for %ss" % info["heldS"])
    expect(info["where"]["text"].startswith("http://site.test") and info["where"]["secure"] is False, info)


async def link_static(person):
    """A view's files are served by name, and nothing beside or above them."""
    st, text, headers = await person.get("/static/stub.js")
    expect(st == 200 and "stub view's script" in text, "stub.js: %s" % st)
    expect(headers["Content-Type"].startswith("text/javascript"), headers["Content-Type"])
    st, text, _ = await person.get("/static/live/lib/a.js")
    expect(st == 200 and "under a directory" in text, "lib/a.js: %s" % st)
    for gone in (
        "/static/secret.js",  # in the view's directory, and not one of its assets
        "/static/stub.html",
        "/static/live/stub.js",
        "/static/live/secret.js",
        "/static/live/lib/out.js",  # a link that leads out of the directory
        "/static/live/lib/notes.txt",
        "/static/live/lib/%2e%2e/secret.js",
        "/static/live/lib/..%2fsecret.js",
        "/static/live/lib",
        "/static/live/lib/.hidden.js",
        "/static/%2e%2e/handoff.py",
        "/static/vnc/lib/a.js",
        "/static/nothing.js",
    ):
        url = aiohttp.client.URL(DOOR + gone, encoded=True)
        async with person.http.get(url, headers=person.headers(None), ssl=trust()) as r:
            expect(r.status == 404, "%s answered %s: %s" % (gone, r.status, (await r.text())[:100]))


def got(person, path="/info", **how):
    """A GET by person, as a request for bites()."""

    async def request():
        return (await person.get(path, **how))[0]

    return request


async def t_refused(http, fx):
    """A wrong source, Host, Origin or cookie is refused, on every path, and each refusal
    is its own check's."""
    sid, person, h = await taken(http, site("/"))
    sid2, second, h2 = await taken(http, site("/"))
    sid3 = (await opened(http, site("/")))["id"]
    pending = Person((await ask(http, sid3))["link"])
    try:
        expect(await got(person)() == 200, "the claimed browser is refused")
        await refused_source(person)
        await refused_host(person)
        await refused_origin(person, pending)
        expect(h.state == "open", "a refused POST ended the handoff")
        await refused_cookie(person, second)
        expect(h.state == "open" and h2.state == "open", "a refused request ended a handoff")
        await refused_address(person, h)
        expect(await person.ws_status() == 101, "the claimed browser's socket")
        expect(Stub.made[-2].sockets == 1, "the view was given %d sockets" % Stub.made[-2].sockets)
    finally:
        await person.close()
        await second.close()
        await pending.close()
        for s in (sid, sid2, sid3):
            await ask(http, s, cancel=True)


async def refused_source(person):
    real = handoff.HANDOFF_SOURCES
    handoff.HANDOFF_SOURCES = guard.networks("10.0.0.0/8")
    try:
        for path in ("", "/info", "/static/claim.js", "/x"):
            st, text, _ = await person.get(path)
            expect(st == 403 and "HANDOFF_SOURCES" in text, "%r from outside: %s %s" % (path, st, text))
        expect(await person.ws_status() == 403, "a socket from outside HANDOFF_SOURCES")
        expect(await bites(handoff_port, "from_source", got(person)) == 200, "the source check, broken")
    finally:
        handoff.HANDOFF_SOURCES = real


async def refused_host(person):
    """Another name for this address, the name with no port, another port, the address."""
    for host in ("evil.test:3011", "site.test", "site.test:3012", "127.0.0.1:3011"):
        for path in ("", "/info", "/static/claim.js", "/x"):
            st, text, _ = await person.get(path, host=host)
            expect(st == 403 and "HANDOFF_URL" in text, "Host %s, %r: %s %s" % (host, path, st, text))
        expect(await person.ws_status(host=host) == 403, "a socket to Host %s" % host)
    st = await bites(handoff_port, "right_host", got(person, host="evil.test:3011"))
    expect(st == 200, "the Host check, broken: %s" % st)
    st, text, _ = await person.get("/x")
    expect(st == 404, "an unknown path to the right address: %s %s" % (st, text))


async def refused_origin(person, pending):
    """Another site's page, and a POST or a socket that names no page. A link clicked on
    another site's page opens the view's page of pending, whose link is unclaimed, and
    spends nothing. Nothing else is opened that way."""
    for origin in ("https://evil.test", "http://site.test:3011", "https://site.test", "null"):
        st, text, _ = await person.get("/info", origin=origin)
        expect(st == 403 and "own page" in text, "Origin %s: %s %s" % (origin, st, text))
        st, text, _ = await person.post("/done", origin=origin)
        expect(st == 403 and "own page" in text, "POST from Origin %s: %s %s" % (origin, st, text))
        expect(await person.ws_status(origin=origin) == 403, "a socket from Origin %s" % origin)
    st, text, _ = await person.post("/done", origin=None)
    expect(st == 403 and "own page" in text, "a POST with no Origin: %s %s" % (st, text))
    expect(await person.ws_status(origin=None) == 403, "a socket with no Origin")
    st, text, _ = await person.get("/info", extra={"Sec-Fetch-Site": "cross-site"})
    expect(st == 403, "a cross-site fetch: %s %s" % (st, text))
    st, text, _ = await person.post("/done", extra={"Sec-Fetch-Site": "none"})
    expect(st == 403, "a POST no page made: %s %s" % (st, text))
    st = await bites(handoff_port, "right_origin", got(person, origin="https://evil.test"))
    expect(st == 200, "the Origin check, broken: %s" % st)
    await opened_from_a_link(person, pending)


# What a browser sends when a link on another site's page opens a page.
CLICKED = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


async def opened_from_a_link(person, pending):
    """The view's page, opened from a link on another site's page or a sibling's, and
    nothing past it."""
    h = handoff.handoffs[pending.id]
    for where in ("cross-site", "same-site"):
        clicked = CLICKED | {"Sec-Fetch-Site": where}
        for who in (pending, person):
            st, text, _ = await who.get("", extra=clicked)
            expect(st == 200 and "<title>" in text, "the page, opened %s: %s %s" % (where, st, text[:200]))
        expect(h.state == "pending" and h.token is not None, "the page's GET spent the link")
        for path in ("/info", "/static/claim.js", "/static/stub.js", "/x", "/"):
            st, text, _ = await person.get(path, extra=clicked)
            expect(st == 403 and "own page" in text, "%r, opened %s: %s %s" % (path, where, st, text))
        expect(await person.ws_status(extra=clicked) == 403, "a socket, opened %s" % where)
        link = {"token": pending.token}
        for path, body in (("/done", None), ("/about", link), ("/claim", link)):
            st, text, _ = await pending.post(path, body, extra=clicked)
            expect(st == 403 and "own page" in text, "POST %s, opened %s: %s %s" % (path, where, st, text))
        expect(h.state == "pending" and h.token is not None, "a refused POST spent the link")
    # A frame, a script's fetch, and a GET that is no navigation: refused.
    for dest, mode in (("iframe", "navigate"), ("document", "cors"), ("empty", "no-cors"), ("", "navigate")):
        how = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": mode}
        if dest:
            how["Sec-Fetch-Dest"] = dest
        st, text, _ = await pending.get("", extra=how)
        expect(st == 403, "the page as %s, %s: %s %s" % (dest, mode, st, text[:200]))
    framed = got(pending, path="", extra=CLICKED | {"Sec-Fetch-Dest": "iframe"})
    st = await bites(handoff_port, "opened_by_link", framed, broken=lambda request: True)
    expect(st == 200, "the page in a frame, the link check broken: %s" % st)


async def refused_cookie(person, second):
    """No cookie, a wrong one, an empty one, and another handoff's."""
    for cookie in (False, "A" * 43, second.cookie, ""):
        st, text, _ = await person.get("/info", cookie=cookie)
        expect(st == 403 and "not open in this browser" in text, "cookie %r: %s %s" % (cookie, st, text))
        st, text, _ = await person.post("/done", cookie=cookie)
        expect(st == 403, "POST with cookie %r: %s %s" % (cookie, st, text))
        expect(await person.ws_status(cookie=cookie) == 403, "a socket with cookie %r" % (cookie,))
    st = await bites(handoff_port, "has_cookie", got(person, cookie="A" * 43))
    expect(st == 200, "the cookie check, broken: %s" % st)


async def refused_address(person, h):
    """The right cookie from an address that did not claim."""
    claimed = h.address
    h.address = ipaddress.ip_address("127.0.0.2")
    try:
        expect(await person.ws_status() == 403, "a socket from another address")
        st, _, _ = await person.post("/done")
        expect(st == 403 and h.state == "open", "a POST from another address: %s" % st)
        expect(await bites(handoff_port, "same_address", got(person)) == 200, "the address check, broken")
    finally:
        h.address = claimed


async def t_claim_limit(http, fx):
    """Refused claims are counted by address, and past the limit a right one is refused too."""
    sid = (await opened(http))["id"]
    person = Person((await ask(http, sid))["link"])
    try:
        for n in range(handoff_port.CLAIM_FAILS):
            st, text = await person.claim(token="%043d" % n)
            expect(st == 403, "wrong claim %d: %s %s" % (n, st, text))

        async def right():
            return (await person.claim())[0]

        st = await right()
        expect(st == 429 and person.cookie is None, "the claim past the limit: %s" % st)
        st, text = await person.about()
        expect(st == 429, "the about past the limit: %s %s" % (st, text))
        expect(
            await bites(handoff_port, "over_limit", right, refused=429, broken=lambda *a: False) == 200,
            "broken",
        )
        # A burst sent together, each claim holding its body back until all have
        # arrived, is counted as it arrives: no more of it is read than the limit.
        handoff_port.refused.clear()
        sent = await burst(person, 3 * handoff_port.CLAIM_FAILS)
        read, limited = sent.count(403), sent.count(429)
        expect(
            read == handoff_port.CLAIM_FAILS and limited == len(sent) - read,
            "a burst of %d wrong claims was answered %s" % (len(sent), sent),
        )
        expect(await right() == 429, "the right claim after the burst")
        # A wrong token at /about is counted as a wrong claim.
        handoff_port.refused.clear()
        for n in range(handoff_port.CLAIM_FAILS):
            st, text = await person.about(token="%043d" % n)
            expect(st == 403 and "not valid" in text, "wrong about %d: %s %s" % (n, st, text))
        expect(await right() == 429, "the right claim after wrong abouts")
        # A good claim is not counted, and a token that is no text is a wrong one.
        handoff_port.refused.clear()
        await ask(http, sid, cancel=True)
        fresh = Person((await ask(http, sid))["link"])
        try:
            for bad in ("\ud800" + "a" * 42, "a" * 42 + "\udfff"):
                st, text = await fresh.claim(token=bad)
                expect(st == 403 and "not valid" in text, "half a surrogate pair: %s %s" % (st, text))
            counted = len(handoff_port.refused[ipaddress.ip_address("127.0.0.1")])
            expect(counted == 2, "%d refused claims are counted, of 2" % counted)
            h = handoff.handoffs[fresh.id]
            expect(not h.takes("\ud800") and not h.holds("\udcff\udcfe"), "half a surrogate pair was taken")
            st, text = await fresh.claim()
            expect(st == 200, "the right claim under the limit: %s %s" % (st, text))
            counted = len(handoff_port.refused[ipaddress.ip_address("127.0.0.1")])
            expect(counted == 2, "a good claim was counted: %d" % counted)
        finally:
            await fresh.close()
        # The window passes.
        handoff_port.refused.clear()
        for _ in range(handoff_port.CLAIM_FAILS):
            handoff_port.count_refused("a")
        expect(handoff_port.over_limit("a"), "five refusals are under the limit")
        expect(
            not handoff_port.over_limit("a", time.monotonic() + handoff_port.CLAIM_WINDOW_S), "a minute on"
        )
        expect("a" not in handoff_port.refused, "an address with nothing in the window is kept")
    finally:
        handoff_port.refused.clear()
        await person.close()
        await ask(http, sid, cancel=True)


async def burst(person, n):
    """The statuses of n wrong claims that all arrive before any sends its body. Each is
    written to its own connection by hand, so that its headers go out first."""
    go = asyncio.Event()
    body = json.dumps({"token": "x" * 43}).encode()
    head = (
        "POST %s/claim HTTP/1.1\r\nHost: site.test:%d\r\nOrigin: %s\r\n"
        "Content-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
        % (person.path, PORT, DOOR, len(body))
    ).encode()

    async def one():
        r, w = await asyncio.open_connection("site.test", PORT, ssl=trust())
        try:
            w.write(head)
            await w.drain()
            await go.wait()
            # A claim refused on arrival may have been answered and closed by now.
            with contextlib.suppress(OSError):
                w.write(body)
                await w.drain()
            line = await asyncio.wait_for(r.readline(), 15)
            return int(line.split()[1])
        finally:
            w.close()

    claims = [asyncio.create_task(one()) for _ in range(n)]
    await asyncio.sleep(2)
    go.set()
    return await asyncio.gather(*claims)


async def t_errors(http, fx):
    """A failure inside the door tells its caller nothing of the reason, and a handoff
    whose watch fails ends as failed."""
    sid = (await opened(http))["id"]
    person = Person((await ask(http, sid))["link"])
    h = handoff.handoffs[person.id]
    real = handoff_port.from_source

    def broken(request):
        raise RuntimeError("no such file: /data/handoff-tls/key.pem")

    handoff_port.from_source = broken
    try:
        st, text, _ = await person.get()
    finally:
        handoff_port.from_source = real
    try:
        expect(
            st == 500 and json.loads(text) == {"error": handoff_port.FAILED}, "a failure: %s %s" % (st, text)
        )
        expect(
            "key.pem" not in text and "RuntimeError" not in text, "the failure's reason is told: %s" % text
        )
        # Its limits are looked at by one task. When that fails, the handoff ends.
        expect(h.state == "pending", "the handoff is %s" % h.state)

        def lost(now):
            raise RuntimeError("the watch could not tell the time")

        h.overdue = lost  # type: ignore[method-assign]
        b = await until(http, sid, "failed", within=10)
        expect("lost track" in b.get("error", ""), "the end of a handoff whose watch failed: %s" % b)
        expect(person.id not in handoff.handoffs and h.token is None, "it left its link behind")
    finally:
        await person.close()
    await closed_soon("after the watch failed")


async def t_locked(http, fx):
    """While a handoff is live the agent has the session's status and the handoff's own
    calls, and every action answers 409."""
    b = await opened(http, site("/"))
    sid = b["id"]
    first = await ask(http, sid)
    for name, body in (
        ("snapshot", {}),
        ("navigate", {"url": site("/next")}),
        ("tabs", {}),
        ("wait", {"ms": 1}),
    ):
        b = await act(http, name, sid, want=409, **body)
        expect(b.get("code") == "HANDOFF_LIVE" and b["handoff"]["state"] == "pending", b)
    expect(fx.last("/next") is None, "a refused navigate loaded the page")
    st, b = await call(http, "/session", None, method="GET")
    expect(
        st == 200 and b["handoff"]["state"] == "pending" and "link" not in b["handoff"],
        "status: %s %s" % (st, b),
    )
    expect(set(b) == STATUS_KEYS and b["id"] == sid, "the status of a session handed off: %s" % b)
    expect("link" not in await state(http, sid), "the state carries the link")

    async def snap():
        st, _ = await call(http, "/session/snapshot", {"id": sid})
        return st

    expect(await bites(session_port, "handed_off", snap, refused=409, broken=lambda s: None) == 200, "broken")
    # A new link replaces an unclaimed one.
    second = await ask(http, sid)
    expect(second["left"] == 1 and second["link"] != first["link"], "the second link: %s" % second)
    old, person = Person(first["link"]), Person(second["link"])
    try:
        st, text = await old.claim()
        expect(st == 403, "the replaced link was claimed: %s %s" % (st, text))
        await locked_while_open(http, sid, person)
    finally:
        await old.close()
        await person.close()
    await closed_soon("after the last cancel")


async def t_replaced(http, fx):
    """A new link and the old one meet: a poll that waits on the old one through the change
    answers for the new one, and a person who opens the old one meanwhile keeps it."""
    sid = (await opened(http, site("/")))["id"]
    s = browser.sessions[sid]
    await ask(http, sid)
    old = handoff.live_for(s)
    real, waits = old.end, asyncio.Event()

    async def slow_end(end):
        # The old link has ended, and the new one does not have its place yet.
        await real(end)
        waits.set()
        await asyncio.sleep(0.5)

    old.end = slow_end
    polling = asyncio.ensure_future(state(http, sid, wait=20))
    await asyncio.sleep(0.2)
    await ask(http, sid)
    expect(waits.is_set(), "the old link was not ended")
    b = await asyncio.wait_for(polling, 10)
    expect(b["state"] == "pending" and "snapshot" not in b, "the poll through the change: %s" % b)
    await call(http, "/session/close", {"id": sid})

    sid = (await opened(http, site("/")))["id"]
    s = browser.sessions[sid]
    person = Person((await ask(http, sid))["link"])
    real_site, asked = handoff.walled_site, list[Any]()

    async def claimed_meanwhile(session):
        if not asked:
            asked.append(await person.claim())
        return await real_site(session)

    handoff.walled_site = claimed_meanwhile
    try:
        b = await ask(http, sid, want=409)
        expect(b.get("code") == "HANDOFF_LIVE" and b["handoff"]["state"] == "open", "the second ask: %s" % b)
        expect(asked[0][0] == 200, "the claim: %s" % (asked,))
        st, text, _ = await person.get("/info")
        expect(st == 200, "the person lost the page they had opened: %s %s" % (st, text))
    finally:
        handoff.walled_site = real_site
        await person.close()
        await call(http, "/session/close", {"id": sid})
    await closed_soon("after the replaced links")


# All GET /session says of a session a person holds: nothing of its page.
STATUS_KEYS = {"id", "age", "idle", "handoff", "limits"}


async def locked_while_open(http, sid, person):
    st, text = await person.claim()
    expect(st == 200, "the new link: %s %s" % (st, text))
    # The person moves on: where they are and what it is titled are not the agent's yet.
    await browser.sessions[sid].page().goto(site("/next"))
    st, b = await call(http, "/session", None, method="GET")
    expect(st == 200 and b["handoff"]["state"] == "open", "status: %s %s" % (st, b))
    expect(set(b) == STATUS_KEYS and "next" not in json.dumps(b).lower(), "the status while open: %s" % b)
    b = await act(http, "snapshot", sid, want=409)
    expect(b["handoff"]["state"] == "open", b)
    # A person has it: a new link would put them out, so it is refused.
    b = await ask(http, sid, want=409)
    expect(b.get("code") == "HANDOFF_LIVE" and handoff.handoffs.get(person.id) is not None, b)
    ws = await person.ws()
    b = await ask(http, sid, cancel=True)
    expect(b["state"] == "cancelled", "the cancel: %s" % b)
    msg = await asyncio.wait_for(ws.receive(), 5)
    expect(msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED), msg)
    expect(await shut_out(person), "the cookie still opens the handoff after the cancel")
    expect(Stub.made[-1].ends == ["cancelled"], "the view closed as %s" % Stub.made[-1].ends)
    expect((await ask(http, sid, cancel=True))["state"] == "cancelled", "a second cancel")
    b = await act(http, "snapshot", sid)
    expect(
        any("the handoff ended: cancelled" in n for n in b["notes"]), "no note of the end: %s" % b["notes"]
    )
    st, b = await call(http, "/session", None, method="GET")
    expect(st == 200 and b.get("title") == "Next", "the status once it has ended: %s %s" % (st, b))
    b = await state(http, sid)
    expect(b["state"] == "cancelled" and b["id"] == sid and "snapshot" not in b, b)
    # Three in a session's life.
    third = await ask(http, sid)
    expect(third["left"] == 0, third)
    await ask(http, sid, cancel=True)
    b = await ask(http, sid, want=429)
    expect(b.get("code") == "HANDOFF_LIMIT", b)


async def t_expiry(http, fx):
    """Each lifetime ends a handoff: unopened, idle, and in all."""
    saved = handoff.HANDOFF_OPEN_S, handoff.HANDOFF_IDLE_S, handoff.HANDOFF_TTL_S
    try:
        handoff.HANDOFF_OPEN_S = 2
        await expires_unopened(http)
        handoff.HANDOFF_OPEN_S = saved[0]
        handoff.HANDOFF_IDLE_S = 3
        await expires_idle(http)
        handoff.HANDOFF_IDLE_S = 2
        await idle_once_open(http)
        handoff.HANDOFF_IDLE_S = saved[1]
        handoff.HANDOFF_TTL_S = 4
        await expires_in_all(http)
    finally:
        handoff.HANDOFF_OPEN_S, handoff.HANDOFF_IDLE_S, handoff.HANDOFF_TTL_S = saved


async def expires_unopened(http):
    sid = (await opened(http, site("/")))["id"]
    began = time.monotonic()
    told = await ask(http, sid)
    expect(told["expiresS"] <= 2, told)
    person = Person(told["link"])
    h = handoff.handoffs[person.id]
    try:
        b = await state(http, sid, wait=20)
        took = time.monotonic() - began
        expect(b["state"] == "expired" and 1.5 < took < 6, "unopened: %s after %.1fs" % (b, took))
        expect(h.token is None and person.id not in handoff.handoffs, "the expired link is kept")
        expect(not h.takes(person.token), "the expired link still takes its token")
    finally:
        await person.close()
    await closed_soon("after the link expired")
    await act(http, "snapshot", sid)


async def expires_idle(http):
    """Input keeps it open, and its end is the person's abandoning it."""
    sid, person, h = await taken(http, site("/"))
    try:
        ws = await person.ws()
        for _ in range(5):
            await asyncio.sleep(1)
            await do(ws, do="ping")
        expect(h.state == "open", "input did not keep it open: %s" % h.state)
        began = time.monotonic()
        b = await state(http, sid, wait=20)
        took = time.monotonic() - began
        expect(b["state"] == "abandoned" and 2 < took < 7, "idle: %s after %.1fs" % (b, took))
        expect(Stub.made[-1].ends == ["abandoned"], "the view closed as %s" % Stub.made[-1].ends)
        expect(h.cookie is None and not h.holds(person.cookie), "the abandoned handoff keeps its cookie")
        msg = await asyncio.wait_for(ws.receive(), 5)
        expect(msg.type != aiohttp.WSMsgType.TEXT, "the socket is open: %s" % (msg,))
    finally:
        await person.close()
    await closed_soon("after it was abandoned")


async def idle_once_open(http):
    """The idle clock starts once the view has opened. A view slower to open than the
    idle limit, as the VNC view can be, is not abandoned while it opens."""
    sid = (await opened(http, site("/")))["id"]
    person = Person((await ask(http, sid))["link"])
    h = handoff.handoffs[person.id]
    Stub.slow_open = 4
    try:
        st, text = await person.claim()
        expect(st == 200 and h.state == "open", "opened slowly: %s %s, %s" % (st, text[:200], h.state))
        b = await state(http, sid, wait=20)
        expect(b["state"] == "abandoned", "left alone once open: %s" % b)
    finally:
        Stub.slow_open = 0.0
        await person.close()
    await closed_soon("after it was abandoned once open")
    # A token holds three sessions, and t_expiry opens one for each lifetime.
    await call(http, "/session/close", {"id": sid})


async def expires_in_all(http):
    """A busy person is still put out at the end."""
    sid, person, h = await taken(http, site("/"))
    try:
        ws = await person.ws()
        with contextlib.suppress(Exception):
            for _ in range(8):
                await asyncio.sleep(0.7)
                await do(ws, do="ping")
        b = await state(http, sid)
        took = (h.finished or time.monotonic()) - h.made
        expect(b["state"] == "expired" and 3.5 < took < 6, "in all: %s after %.1fs" % (b, took))
        expect(Stub.made[-1].ends == ["expired"], "the view closed as %s" % Stub.made[-1].ends)
        expect(h.cookie is None and not h.holds(person.cookie), "the expired handoff keeps its cookie")
    finally:
        await person.close()
    await closed_soon("after it expired")


def clean(b):
    text = json.dumps(b)
    expect(SECRET not in text and CODE not in text, "the reply carries what was typed: %s" % text[:1500])
    return text


async def t_secret(http, fx):
    """A password and a one-time code typed in the view come back to the agent as [secret]."""
    # Typed, and handed back with the fields still filled: the last sweep reads them.
    sid, person, h = await taken(http, site("/echo-pass"))
    try:
        ws = await person.ws()
        await do(ws, do="type", sel="#pw", text=SECRET)
        await do(ws, do="type", sel="#otc", text=CODE)
        st, text, _ = await person.post("/done")
        expect(st == 200 and json.loads(text) == {"state": "completed"}, "done: %s %s" % (st, text))
        b = await state(http, sid)
        expect(b["state"] == "completed" and "You typed [secret] and [secret]" in clean(b), b)
        expect(
            "snapshot" in b and b["url"] == site("/echo-pass"), "a completed handoff's reply: %s" % list(b)
        )
        clean(await act(http, "snapshot", sid))
        st, b = await call(http, "/session/screenshot", {"id": sid})
        expect(
            st != 200 and "screenshot" not in b, "a screenshot with the secret showing: %s %s" % (st, list(b))
        )
        clean(b)
    finally:
        await person.close()
    await secret_sent(http, sid)
    # With the sweep gone the same typing reaches the agent: the mask is the sweep's.
    real = handoff.sweep

    async def blind(s):
        return None

    handoff.sweep = blind
    try:
        sid, person, h = await taken(http, site("/echo-pass"))
        try:
            ws = await person.ws()
            await do(ws, do="type", sel="#pw", text=SECRET)
            await person.post("/done")
            b = await state(http, sid)
            expect(SECRET in json.dumps(b), "without the sweep the reply is still masked: %s" % b)
        finally:
            await person.close()
    finally:
        handoff.sweep = real


async def t_revealed(http, fx):
    """A password typed into a field that shows its text comes back as [secret]: the
    field is watched from the first sweep that sees it, empty or not, whatever
    its type becomes."""

    async def typed(path, *steps):
        sid, person, h = await taken(http, site(path))
        try:
            ws = await person.ws()
            for step in steps:
                await do(ws, **step)
            st, text, _ = await person.post("/done")
            expect(st == 200 and json.loads(text) == {"state": "completed"}, "done: %s %s" % (st, text))
            b = await state(http, sid)
            expect(b["state"] == "completed" and "[secret]" in clean(b), "%s: %s" % (path, b))
            clean(await act(http, "snapshot", sid))
        finally:
            await person.close()
            await call(http, "/session/close", {"id": sid})

    show = {"do": "click", "sel": "#show"}
    kind = {"do": "type", "sel": "#pw", "text": SECRET}
    flip = {"do": "run", "js": "document.getElementById('pw').type = 'text'"}
    # The field is switched to show its text while it is empty, then typed into.
    await typed("/show", show, kind, {"do": "click", "sel": "#o"})
    await typed("/show-plain", show, kind)
    # The page switches it itself, with no click for a sweep to come before.
    await typed("/show-plain", flip, kind)
    # It is typed into as a password field, and changes type afterwards.
    await typed("/show-plain", kind, flip)


async def t_many(http, fx):
    """A frame with more secret fields than a sweep reads fails the sweep. None is
    left out in silence."""
    sid = (await opened(http, site("/fifty")))["id"]
    s = browser.sessions[sid]
    await handoff.sweep(s)
    expect(len(s.fields) == 50, "of 50 password fields %d are watched" % len(s.fields))
    await handoff.sweep(s)
    expect(len(s.fields) == 50, "a second sweep watches %d" % len(s.fields))
    # The session has fields a sweep watches, so a sweep comes before each reply:
    # the page with one field too many is loaded, and withheld.
    b = await act(http, "navigate", sid, url=site("/many"), want=409)
    expect(b.get("code") == "UNSWEPT" and s.unswept, "the reply after the load: %s" % b)
    expect("snapshot" not in b and "url" not in b, "the withheld reply holds the page: %s" % b)
    try:
        await handoff.sweep(s)
    except handoff_sweep.Unread as exc:
        expect("more than 50" in str(exc), "the sweep failed with: %s" % exc)
    else:
        raise Fail("a sweep of 51 password fields passed")
    # A view's click is dropped for it.
    person = Person((await ask(http, sid))["link"])
    try:
        await person.claim()
        ws = await person.ws()
        await ws.send_json({"do": "click", "sel": "input"})
        reply = await asyncio.wait_for(ws.receive_json(), 30)
        expect(not reply.get("ok") and "more than 50" in reply.get("error", ""), "the click: %s" % reply)
        # And the handoff ends as failed, with the page withheld.
        st, text, _ = await person.post("/done")
        expect(st == 200 and json.loads(text) == {"state": "failed"}, "done: %s %s" % (st, text))
        b = await state(http, sid)
        expect(b["state"] == "failed" and "withheld" in b.get("error", ""), "it ended as %s" % b)
        b = await act(http, "snapshot", sid, want=409)
        expect(b.get("code") == "UNSWEPT", "a snapshot of it: %s" % b)
    finally:
        await person.close()


async def t_stopped_sweep(http, fx):
    """An action stopped at its bound, on a session a sweep comes before each reply of,
    keeps the session when that sweep is slow or fails: 409 UNSWEPT, as any reply
    whose sweep failed. The halt, the sweep and the state share STOPPED_S."""
    sid = (await opened(http, site("/")))["id"]
    s = browser.sessions[sid]
    s.unswept = True
    calls = []

    async def slow_sweep(_):
        calls.append(1)
        if len(calls) > 1:  # the one after the stop
            await asyncio.sleep(session_port.STOPPED_S + 1)
            raise handoff_sweep.Unread("the secret sweep did not finish")

    with (
        mock.patch.object(handoff, "sweep", slow_sweep),
        mock.patch.object(session_port, "bound", lambda n, b: 1),
    ):
        b = await act(http, "wait", sid, ms=3000, want=409)
    expect(b.get("code") == "UNSWEPT", "the stopped action's reply: %s" % b)
    expect(len(calls) == 2, "%d sweeps for the action and its stop" % len(calls))
    expect(not s.closed and sid in browser.sessions, "the session was closed for a slow sweep")
    s.unswept = False
    await call(http, "/session/close", {"id": sid})


@contextlib.contextmanager
def unread(frame, fails=None, hangs=False):
    """While this holds, frame cannot be asked for its fields: every try raises, or the
    first fails of them, or with hangs none answers."""
    calls = []
    real = frame.evaluate_handle

    async def broken(*args, **kwargs):
        calls.append(1)
        if hangs:
            await asyncio.sleep(60)
        if fails is None or len(calls) <= fails:
            raise RuntimeError("the frame did not answer")
        return await real(*args, **kwargs)

    frame.evaluate_handle = broken
    try:
        yield calls
    finally:
        del frame.evaluate_handle


async def t_fails_closed(http, fx):
    """A handoff whose last sweep fails ends as failed, and the agent is shown nothing of
    the session's pages until a sweep succeeds."""
    sid, person, h = await taken(http, site("/echo-pass"))
    s = browser.sessions[sid]
    frame = s.page().main_frame
    try:
        ws = await person.ws()
        await do(ws, do="type", sel="#pw", text=SECRET)
        await do(ws, do="type", sel="#otc", text=CODE)
        with unread(frame) as calls:
            st, text, _ = await person.post("/done")
            expect(st == 200 and json.loads(text) == {"state": "failed"}, "done: %s %s" % (st, text))
            expect(len(calls) == 2 * handoff_sweep.SWEEP_TRIES, "the frame was asked %d times" % len(calls))
            b = await state(http, sid)
            expect(b["state"] == "failed" and "withheld" in b.get("error", ""), "it ended as %s" % b)
            expect(not {"url", "title", "snapshot", "notes"} & set(b), "the reply holds the page: %s" % b)
            clean(b)
            for name in ("snapshot", "screenshot", "tabs", "back"):
                b = await act(http, name, sid, want=409)
                expect(b.get("code") == "UNSWEPT" and "screenshot" not in b, "%s: %s" % (name, b))
                clean(b)
            st, b = await call(http, "/session", None, method="GET")
            expect(st == 200 and b["handoff"]["state"] == "failed", "GET /session: %s %s" % (st, b))
            expect(not {"url", "title", "notes"} & set(b), "GET /session holds the page: %s" % b)
            expect(s.unswept, "the session does not know it is unread")
        # The fields answer again: the next request's sweep masks them, and the session goes on.
        b = await act(http, "snapshot", sid)
        expect("You typed [secret] and [secret]" in clean(b) and not s.unswept, "after a sweep: %s" % b)
    finally:
        await person.close()
        await call(http, "/session/close", {"id": sid})
    await fails_early(http)


async def fails_early(http):
    """A sweep that fails before the view closes, with the one after it good: failed,
    and nothing is withheld, since the last sweep read every field."""
    sid, person, h = await taken(http, site("/echo-pass"))
    s = browser.sessions[sid]
    try:
        ws = await person.ws()
        await do(ws, do="type", sel="#pw", text=SECRET)
        with unread(s.page().main_frame, fails=handoff_sweep.SWEEP_TRIES):
            await person.post("/done")
        b = await state(http, sid)
        expect(b["state"] == "failed" and "succeeded" in b.get("error", ""), "it ended as %s" % b)
        expect(not s.unswept and "url" in b, "a read page is withheld: %s" % b)
        clean(b)
        clean(await act(http, "snapshot", sid))
        # A sweep that does not finish in time fails as one that cannot read.
        real = handoff_sweep.SWEEP_S
        handoff_sweep.SWEEP_S = 1
        try:
            with unread(s.page().main_frame, hangs=True):
                try:
                    await handoff.sweep(s)
                except Exception as exc:
                    expect("did not finish" in str(exc), "the sweep failed with: %s" % exc)
                else:
                    raise Fail("a sweep that never finished passed")
        finally:
            handoff_sweep.SWEEP_S = real
    finally:
        await person.close()


async def t_kept(http, fx):
    """A watched field that fails to answer once is still the person's: it is not left
    as a field the agent filled, which would end the handoff when it shows its text."""
    sid, person, h = await taken(http, site("/show-plain"))
    s = browser.sessions[sid]
    try:
        ws = await person.ws()
        await do(ws, do="type", sel="#pw", text=SECRET)
        expect(len(s.swept_fields) == 1, "the sweep watches %d fields" % len(s.swept_fields))
        field = s.swept_fields[0][1]
        real, calls = field.evaluate, []

        async def once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("ElementHandle.evaluate: Timeout 10000ms exceeded.")
            return await real(*args, **kwargs)

        field.evaluate = once
        try:
            await handoff.sweep(s)
        finally:
            del field.evaluate
        expect(calls, "the field was never asked")
        expect([e[1] for e in s.swept_fields] == [field], "the field was dropped: %s" % s.swept_fields)
        expect(not handoff_shown.agent_fields(s), "the person's field counts as the agent's")
        # Shown in clear it is the person's own password, and ends nothing.
        await do(ws, do="click", sel="#show")
        await asyncio.sleep(2)
        expect(h.state == "open", "the person's own field ended the handoff: %s %s" % (h.state, h.error))
        # A field whose document went with a load is forgotten everywhere.
        await do(ws, do="run", js="location.reload()")
        await asyncio.sleep(1.5)
        await handoff.sweep(s)
        expect(all(e[1] is not field for e in s.fields), "a field of a document that is gone is kept")
        expect(not handoff_shown.agent_fields(s), "a field left behind counts as the agent's")
    finally:
        await person.close()


async def secret_sent(http, sid):
    """Enter sends the form, and the field is gone: the sweep before Enter read it."""
    await act(http, "navigate", sid, url=site("/getlogin"))
    person = Person((await ask(http, sid))["link"])
    try:
        await person.claim()
        ws = await person.ws()
        await do(ws, do="type", sel="#pw", text="correct horse 9!")
        await do(ws, do="press", key="Enter")
        await do(ws, do="title", **{"is": "Next"})
        await person.post("/done")
    finally:
        await person.close()
    b = await state(http, sid)
    text = json.dumps(b)
    expect("correct" not in text and "horse" not in text, "the password is in the reply: %s" % text[:1500])
    expect(b["url"].startswith(site("/next")) and "[secret]" in b["url"], "the address: %s" % b["url"])
    expect(any("The person was last on" in n and "[secret]" in n for n in b["notes"]), b["notes"])


async def t_note_cut(http, fx):
    """The note that says where the person was last is masked before it is cut to its
    300 characters, so a secret across the cut leaves nothing of itself."""
    head = site("/next") + "?pad="
    # The password's value starts 8 characters before the cut: "[secret]" fills them.
    n = 300 - 8 - len(head) - len("&pass=")
    sid = (await opened(http, site("/getlong?n=%d" % n)))["id"]
    try:
        person = Person((await ask(http, sid))["link"])
        try:
            await person.claim()
            ws = await person.ws()
            await do(ws, do="type", sel="#pw", text="correct horse 9!")
            await do(ws, do="press", key="Enter")
            await do(ws, do="title", **{"is": "Next"})
            await person.post("/done")
        finally:
            await person.close()
        b = await state(http, sid)
        said = [x for x in b["notes"] if "The person was last on" in x]
        expect(said and "[secret]" in said[0], "the note: %s" % b["notes"])
        expect("correct" not in json.dumps(b), "a piece of the password is in the reply: %s" % said)
    finally:
        await call(http, "/session/close", {"id": sid})


def jar_names(path):
    with open(path, encoding="utf-8") as f:
        return {c["name"]: c["value"] for c in json.load(f)["cookies"]}


async def walled(http):
    """A session on the wall, which the Pacer holds for it through its grace."""
    pacing.pacer.cooling.pop("other.test", None)
    pacing.pacer.held.pop("other.test", None)
    pacing.pacer.graced.pop("other.test", None)
    await asyncio.sleep(0.4)  # the site's gap since the last load
    b = await opened(http, site("/wall", "other.test"))
    expect(b["status"] == 403, "the wall answered %s" % b["status"])
    expect(any("A handoff can let a person finish it" in n for n in b["notes"]), "no note: %s" % b["notes"])
    held = pacing.pacer.held.get("other.test")
    expect(held is not None and held.owner == b["id"] and not held.handoff, "the grace: %s" % (held,))
    return b["id"]


async def cookie_names(sid):
    context = browser.sessions[sid].context
    if context is None:
        raise Fail("the session has no context")
    return {c["name"] for c in await context.cookies()}


def resting():
    """Whether other.test is left alone, with no session holding it."""
    return "other.test" not in pacing.pacer.held and pacing.pacer.cooling_left("other.test") > 800


async def t_hold_goes_on(http, fx):
    """A new link takes its old one's hold on a walled site only when it is for that site
    and starts. Otherwise the site is let go as the old link's end lets it go."""
    sid = await walled(http)
    try:
        await ask(http, sid)
        # The page left the wall on its own while the link waited.
        await browser.sessions[sid].page().goto(site("/next", "other.test"))
        await ask(http, sid)
        expect(resting(), "a link for no wall kept the old hold: %s" % (pacing.pacer.held.get("other.test"),))
    finally:
        await call(http, "/session/close", {"id": sid})
    sid = await walled(http)

    async def taken():
        raise OSError("the handoff port is taken")

    try:
        await ask(http, sid)
        with mock.patch.object(handoff.listener, "up", taken):
            await ask(http, sid, want=503)
        expect(
            resting(),
            "a link that did not start kept the old hold: %s" % (pacing.pacer.held.get("other.test"),),
        )
    finally:
        await call(http, "/session/close", {"id": sid})


async def t_ended_while_starting(http, fx):
    """A handoff cancelled, or whose session is closed, while its port opens takes no hold
    on the walled site, which nothing would release."""
    listener: Any = handoff.listener
    up = listener.up
    for how, want in (("cancel", 409), ("close", 410)):
        sid = await walled(http)
        entered, go = asyncio.Event(), asyncio.Event()

        async def slow(entered=entered, go=go):
            entered.set()
            await go.wait()
            await up()

        try:
            with mock.patch.object(handoff.listener, "up", slow):
                asking = asyncio.create_task(ask(http, sid, want=want))
                await asyncio.wait_for(entered.wait(), 20)
                if how == "cancel":
                    await ask(http, sid, cancel=True)
                else:
                    await call(http, "/session/close", {"id": sid})
                go.set()
                await asking
            held = pacing.pacer.held.get("other.test")
            expect(held is None, "after a %s the site is still held: %s" % (how, held))
        finally:
            go.set()
            await call(http, "/session/close", {"id": sid})


async def t_unclaimed(http, fx):
    """A link nobody claimed leaves nothing a person typed: no sweep runs before the
    agent's calls once it has gone."""
    sid = (await opened(http, site("/")))["id"]
    try:
        await ask(http, sid)
        await ask(http, sid, cancel=True)
        expect(not handoff.typed_into(browser.sessions[sid]), "a link nobody claimed counts as typed into")
    finally:
        await call(http, "/session/close", {"id": sid})


async def t_jar(http, fx):
    """A wall a person clears leaves the wall's cookie, and nothing else, in the site's
    jar, and frees the site. One they do not clear starts the site's rest."""
    jar = browser.jar_path("other.test")
    had = [
        {"name": "theme", "value": "dark", "domain": "other.test", "path": "/"},
        {"name": "cf_clearance", "value": "stale", "domain": "other.test", "path": "/"},
    ]
    with Outcomes() as seen:
        # Asked for and never opened. A new link keeps the hold, and a cancel ends it.
        sid = await walled(http)
        base.write_json(jar, {"cookies": had, "origins": []})
        await ask(http, sid)
        h = handoff.live_for(browser.sessions[sid])
        expect(
            h.site == "other.test" and pacing.pacer.held["other.test"].handoff, "the handoff holds no wall"
        )
        await ask(http, sid)
        held = pacing.pacer.held.get("other.test")
        expect(
            held is not None and held.owner == sid and held.handoff, "a new link lost the hold: %s" % (held,)
        )
        await ask(http, sid, cancel=True)
        expect(resting(), "a cancelled handoff did not start the site's rest")
        await call(http, "/session/close", {"id": sid})
        # Opened, and handed back with the wall still up.
        sid = await walled(http)
        person = Person((await ask(http, sid))["link"])
        try:
            await person.claim()
            await person.post("/done")
        finally:
            await person.close()
        b = await state(http, sid)
        expect(b["state"] == "completed" and b["status"] == 403, "handed back unsolved: %s" % b)
        expect(resting(), "an unsolved handoff did not start the site's rest")
        expect(jar_names(jar) == {"theme": "dark", "cf_clearance": "stale"}, "the jar: %s" % jar_names(jar))
        await call(http, "/session/close", {"id": sid})
        # Cleared: the person's own reload passes the hold, and the site is freed.
        sid = await walled(http)
        base.write_json(jar, {"cookies": had, "origins": []})
        await wall_cleared(http, sid)
        expect(
            "other.test" not in pacing.pacer.held and not pacing.pacer.cooling_left("other.test"),
            "a cleared wall left the site held or resting",
        )
    expect(
        jar_names(jar) == {"theme": "dark", "cf_clearance": "ok"},
        "the jar holds %s, wanted the wall's cookie beside what it had" % jar_names(jar),
    )
    mode = os.stat(jar).st_mode & 0o777
    expect(mode == 0o600, "the jar is mode %o" % mode)
    names = await cookie_names(sid)
    expect({"sid", "cf_clearance"} <= names, "the session lost the person's cookies: %s" % names)
    walled_line = {"site": "other.test", "result": "walled", "via": "session", "caller": "agent"}
    ended = {"site": "other.test", "via": "handoff", "caller": "agent"}
    want = [
        walled_line,
        {**ended, "result": "unanswered"},
        {**ended, "result": "unanswered"},
        walled_line,
        {**ended, "result": "unsolved", "status": "403"},
        walled_line,
        {**ended, "result": "handed", "status": "200", "wall": "cloudflare"},
    ]
    harness.expect_outcomes(seen.lines, want)
    await call(http, "/session/close", {"id": sid})
    # A new visit starts from the jar, past the wall.
    await asyncio.sleep(0.4)
    b = await opened(http, site("/wall", "other.test"))
    expect(b["status"] == 200 and b["title"] == "Welcome", "a new session from the jar: %s" % b["title"])
    await call(http, "/session/close", {"id": b["id"]})
    os.remove(jar)
    await jar_unfiltered(http, jar)
    wall_cookie_filter()


async def wall_cleared(http, sid):
    person = Person((await ask(http, sid))["link"])
    try:
        await person.claim()
        ws = await person.ws()
        await do(ws, do="click", sel="#solve")
        await do(ws, do="title", **{"is": "Welcome"})
        st, text, _ = await person.post("/done")
        expect(st == 200, "done: %s %s" % (st, text))
    finally:
        await person.close()
    b = await state(http, sid)
    expect(b["state"] == "completed" and b["title"] == "Welcome", "after the wall: %s" % b)


async def jar_unfiltered(http, jar):
    """With the filter gone the person's login reaches the jar: the filter is what keeps it out."""
    real = handoff.wall_cookies
    handoff.wall_cookies = lambda cookies, where: cookies
    try:
        sid = await walled(http)
        person = Person((await ask(http, sid))["link"])
        try:
            await person.claim()
            ws = await person.ws()
            await do(ws, do="click", sel="#solve")
            await do(ws, do="title", **{"is": "Welcome"})
            await person.post("/done")
        finally:
            await person.close()
        expect("sid" in jar_names(jar), "with the filter broken the jar is still clean: %s" % jar_names(jar))
    finally:
        handoff.wall_cookies = real
        with contextlib.suppress(OSError):
            os.remove(jar)


def wall_cookie_filter():
    """The filter itself: a wall's prefixes, on this site alone."""
    cookies = [
        {"name": "cf_clearance", "domain": ".other.test"},
        {"name": "__cf_bm", "domain": "www.other.test"},
        {"name": "datadome", "domain": "other.test"},
        {"name": "cf_clearance", "domain": "site.test"},
        {"name": "cf_clearance", "domain": "notother.test"},
        {"name": "sessionid", "domain": "other.test"},
        {"name": "x_cf_clearance", "domain": "other.test"},
    ]
    kept = [(c["name"], c["domain"]) for c in handoff.wall_cookies(cookies, "other.test")]
    want = [("cf_clearance", ".other.test"), ("__cf_bm", "www.other.test"), ("datadome", "other.test")]
    expect(kept == want, "the filter kept %s" % kept)


async def t_listener(http, fx):
    """The port is bound for the first live handoff and gone after the last ends."""
    expect(not await listening(), "the port listens with no handoff")
    a = (await opened(http))["id"]
    b = (await opened(http, token="scout-token"))["id"]
    await ask(http, a)
    expect(await listening() and handoff_port.door.listening, "the first handoff did not open the port")
    await ask(http, b, token="scout-token")
    await ask(http, a, cancel=True)
    await asyncio.sleep(1)
    expect(await listening(), "the port closed with a handoff still live")
    await ask(http, b, token="scout-token", cancel=True)
    await closed_soon("after the last handoff ended")
    expect(not handoff_port.door.listening and not handoff.handoffs, "the door: %s" % handoff.handoffs)
    # And again, for the next one.
    await ask(http, a)
    expect(await listening(), "the port did not open a second time")
    await session_closes(http, b)
    await call(http, "/session/close", {"id": a})
    await closed_soon("after the sessions closed")
    # A port that cannot be bound is a 503, and leaves nothing behind.
    blocker = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", PORT)
    try:
        c = (await opened(http))["id"]
        await ask(http, c, want=503)
        expect(
            not handoff.handoffs and handoff.live_for(browser.sessions[c]) is None, "a failed start is live"
        )
        await act(http, "snapshot", c)
    finally:
        blocker.close()
        await blocker.wait_closed()


async def session_closes(http, sid):
    """A session that closes takes its handoff with it: the socket, the cookie, the record."""
    person = Person((await ask(http, sid, token="scout-token"))["link"])
    try:
        asked_elsewhere(person)
        await person.claim()
        ws = await person.ws()
        await call(http, "/session/close", {"id": sid}, token="scout-token")
        msg = await asyncio.wait_for(ws.receive(), 5)
        expect(msg.type != aiohttp.WSMsgType.TEXT, "the socket outlived its session: %s" % (msg,))
        expect(Stub.made[-1].ends == ["cancelled"], "the view closed as %s" % Stub.made[-1].ends)
        st, _, _ = await person.get("/info")
        expect(st == 403, "the cookie outlived its session: %s" % st)
        expect(sid not in handoff.history, "the closed session's handoffs are kept")
        await state(http, sid, token="scout-token", want=404)
    finally:
        await person.close()


async def t_hand_back(http, fx):
    """A view whose serve() returns with handed_back set ends the handoff as completed,
    and the session takes actions by the time the poll says so."""
    sid, person, h = await taken(http, site("/"))
    try:
        ws = await person.ws()
        await do(ws, do="ping")
        polling = asyncio.ensure_future(state(http, sid, wait=30))
        await ws.send_json({"do": "hand-back"})
        b = await asyncio.wait_for(polling, 10)
        expect(b["state"] == "completed" and "snapshot" in b, "after Hand back: %s" % list(b))
        await act(http, "snapshot", sid)
        expect(Stub.made[-1].ends == ["completed"], "the view closed as %s" % Stub.made[-1].ends)
        expect(await shut_out(person), "the cookie outlived the handoff")
    finally:
        await person.close()
    await closed_soon("after Hand back")


async def t_live(http, fx):
    """The real live view through the real door: its page and files, its socket, a frame,
    and Hand back."""
    del handoff.VIEWS["live"]
    try:
        sid = (await opened(http, site("/")))["id"]
        person = Person((await ask(http, sid))["link"])
        try:
            live_view = handoff.VIEWS["live"]
            expect(live_view.__module__ == "rynocrawl.live", "the view asked for is %s" % live_view)
            st, text, headers = await person.get()
            expect(st == 200 and "/static/live.js" in text, "live.html: %s %s" % (st, text[:200]))
            expect("default-src 'self'" in headers["Content-Security-Policy"], "live.html's headers")
            for name, kind in (("live.js", "text/javascript"), ("live.css", "text/css")):
                st, text, headers = await person.get("/static/" + name)
                expect(
                    st == 200 and headers["Content-Type"].startswith(kind), "%s: %s %s" % (name, st, headers)
                )
            st, _, _ = await person.get("/static/live.html")
            expect(st == 404, "live.html as a static file: %s" % st)
            st, text = await person.claim()
            expect(st == 200, "the claim: %s %s" % (st, text))
            ws = await person.ws()
            kinds = set()
            for _ in range(20):
                msg = await asyncio.wait_for(ws.receive(), 20)
                kinds.add("frame" if msg.type == aiohttp.WSMsgType.BINARY else json.loads(msg.data)["t"])
                if {"frame", "size", "where"} <= kinds:
                    break
            expect({"frame", "size", "where"} <= kinds, "the live view sent %s" % kinds)
            await ws.send_json({"t": "hand-back"})
            b = await until(http, sid, "completed")
            expect(b["title"] == "Home", "after the live view: %s" % b)
        finally:
            await person.close()
    finally:
        handoff_view.register(Stub)
    await closed_soon("after the live view")


# What the person's page shows, read from its elements.
SHOWN = """() => {
  const text = (id) => document.getElementById(id).textContent.trim();
  return {
    body: document.body.className,
    splash: document.getElementById("splash").classList.contains("on"),
    reason: text("reason-text"),
    why: text("why-text"),
    site: text("site"),
    where: text("where-text"),
    clock: text("clock-time"),
    warned: document.getElementById("clock").classList.contains("warn"),
    warning: text("warning-text"),
    handBack: !document.getElementById("hand-back").disabled,
    endTitle: text("end-title"),
    endText: text("end-text"),
  };
}"""


@contextlib.asynccontextmanager
async def live_page(http, reason):
    """(sid, the person's page, what it logged) for a live handoff on a session of the
    fixture site, opened straight to the door in a browser of the person's own. The
    real live view stands in for the stub throughout.

    The person's browser is a second Camoufox, launched as the service's is, so it
    injects what page_clean already allows for. A page in the service's own browser
    shares it with the tab the view screenshots several times a second, and there
    Playwright's calls to the person's page stalled for good, now and then, while
    the page itself went on answering the view's frames."""
    del handoff.VIEWS["live"]
    try:
        sid = (await opened(http, site("/")))["id"]
        told = await ask(http, sid, reason=reason)
        async with AsyncCamoufox(**browser.launch_options()) as person:
            if not isinstance(person, Browser):  # a persistent context, which it is not asked for
                raise Fail("Camoufox gave a %s, where a browser was wanted" % type(person).__name__)
            context = await person.new_context(ignore_https_errors=True)
            page = await context.new_page()
            said: list[str] = []
            page.on("console", lambda m: said.append("%s: %s" % (m.type, m.text)))
            page.on("pageerror", lambda e: said.append("error: %s" % e))
            await page.goto(told["link"])
            try:
                await page.wait_for_function("!document.body.classList.contains('loading')", timeout=30000)
            except Exception as exc:
                h = handoff.live_for(browser.sessions[sid]) if sid in browser.sessions else None
                if h is not None and h.state == "open" and await link_lost(page):
                    died = "the view opened, and the page's link died; it said %s" % said[-4:]
                    raise LinkLost(died) from None
                raise Fail("the page kept its splash: it said %s; %s" % (said[-6:], exc)) from None
            expect(page.url == told["link"].split("#")[0], "the address still holds the token: %s" % page.url)
            yield sid, page, said
    finally:
        handoff_view.register(Stub)


async def t_live_page(http, fx):
    """live.html with handoff.js in a browser under the door's policy: the splash reads
    the reason and the site from /about before the claim and goes at the first
    frame, the header carries them with the address and the clock, and Hand
    back's card says so."""
    async with live_page(http, "A form to finish") as (sid, page, said):
        # The clock is drawn once /info has answered, which can come after the
        # splash has gone.
        await page.wait_for_function("document.getElementById('clock-time').textContent", timeout=10000)
        shown = await page.evaluate(SHOWN)
        # The splash's reason is /about's: nothing else fills it on a new link.
        expect(
            shown["reason"] == "A form to finish" and shown["site"] == "site.test", "the splash: %s" % shown
        )
        expect(not shown["splash"] and shown["why"] == "A form to finish", "the header: %s" % shown)
        expect(shown["where"].startswith("http://site.test"), "the address: %s" % shown)
        expect(re.fullmatch(r"\d+:\d\d", shown["clock"]) and shown["handBack"], "the header: %s" % shown)
        await page.click("#hand-back")
        # The service's word takes the place of the page's own "Handing back".
        await page.wait_for_function(
            "document.getElementById('end-title').textContent === 'Handed back'", timeout=15000
        )
        shown = await page.evaluate(SHOWN)
        expect(shown["body"] == "ended", "after Hand back: %s" % shown)
        await until(http, sid, "completed")
        page_clean(said)
    await closed_soon("after the live view's page")


async def t_live_page_failed(http, fx):
    """Handed back over the live view's socket, the page waits for the service's word on
    how it ended: a closing check of the page that fails ends it as failed, and the
    page says so in place of Handed back. The last check counts as the first does, and
    until it is done the page says no more than that it is handing back."""
    for checks in ([False, False], [True, False]):
        async with live_page(http, "A form to finish") as (sid, page, said):
            await page.wait_for_function("document.getElementById('clock-time').textContent", timeout=10000)
            h = handoff.live_for(browser.sessions[sid])
            left, shown = list(checks), list[str]()

            async def swept(left=left, shown=shown, page=page):
                await asyncio.sleep(0.5)
                shown.append(await page.evaluate("document.getElementById('end-title').textContent"))
                return left.pop(0)

            h._swept = swept
            await page.click("#hand-back")
            await page.wait_for_function(
                "document.getElementById('end-title').textContent === 'The handoff stopped'", timeout=15000
            )
            expect(shown == ["Handing back\u2026"] * 2, "during the checks the page said %s" % shown)
            # The page is told just before the state is set.
            await until(http, sid, "failed")
            page_clean(said)
        await call(http, "/session/close", {"id": sid})


async def t_live_page_unsaid(http, fx):
    """A socket that closes before the service's word leaves the page saying it does not know."""
    async with live_page(http, "A form to finish") as (sid, page, said):
        await page.wait_for_function("document.getElementById('clock-time').textContent", timeout=10000)
        h = handoff.live_for(browser.sessions[sid])

        async def silent(end):
            return None

        h.view.tell = silent
        await page.click("#hand-back")
        await page.wait_for_function(
            "document.getElementById('end-title').textContent === 'The connection dropped'", timeout=15000
        )
        expect((await until(http, sid, "completed"))["state"] == "completed", "the handoff's own end")
        page_clean(said)
    await call(http, "/session/close", {"id": sid})


async def t_live_page_idle(http, fx):
    """Left alone, the live view's page warns under 30 s, then says the handoff ended
    for want of input, as the service ended it."""
    real = handoff.HANDOFF_IDLE_S
    handoff.HANDOFF_IDLE_S = 40
    try:
        async with live_page(http, "Nothing to do here") as (sid, page, said):
            await page.wait_for_function("document.body.classList.contains('idle-warn')", timeout=30000)
            shown = await page.evaluate(SHOWN)
            expect(shown["warned"] and "Still there?" in shown["warning"], "the warning: %s" % shown)
            await page.wait_for_function("document.body.classList.contains('ended')", timeout=45000)
            shown = await page.evaluate(SHOWN)
            expect(shown["endTitle"] == "This handoff ended", "the end: %s" % shown)
            expect("for 40 s" in shown["endText"] and "idle-warn" not in shown["body"], "the end: %s" % shown)
            await until(http, sid, "abandoned")
            page_clean(said)
    finally:
        handoff.HANDOFF_IDLE_S = real
    await closed_soon("after the live view's page went idle")


async def clip(sid):
    """The session's own clipboard."""
    return browser.sessions[sid].clipboard


async def name_field(sid, value):
    """Put value in the form's field, with the caret at its end."""
    await (
        browser.sessions[sid]
        .page()
        .evaluate(
            "(v) => { const e = document.querySelector('input[name=name]'); e.value = v; e.focus();"
            " e.setSelectionRange(v.length, v.length); return e.value; }",
            value,
        )
    )


async def name_value(sid):
    return await browser.sessions[sid].page().evaluate("document.querySelector('input[name=name]').value")


async def copied_text(ws, n, within=10):
    """The text the live view sent for the person's own clipboard for copy number n.
    Frames are acknowledged as the person's page does, so the view goes on."""
    deadline = time.monotonic() + within
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Fail("in %ds, copy %d was not answered" % (within, n))
        try:
            msg = await asyncio.wait_for(ws.receive(), left)
        except TimeoutError:
            continue
        if msg.type == aiohttp.WSMsgType.BINARY:
            await ws.send_json({"t": "ack"})
        elif msg.type == aiohttp.WSMsgType.TEXT:
            m = json.loads(msg.data)
            if m.get("t") == "copied" and m.get("copy") == n:
                return m.get("text")
        else:
            raise Fail("the socket closed before copy %d was answered: %s" % (n, msg.type))


async def t_clipboard(http, fx):
    """The session's clipboard is emptied when a handoff starts and when it ends,
    however it ends: the agent and the person pass no text through it. The live
    view's copy goes to the person's own clipboard and leaves the session's as
    it is. A copy on the session's own clipboard, as the VNC view makes, is
    emptied by the end."""
    del handoff.VIEWS["live"]  # the real live view, whose keys copy and paste
    try:
        b = await opened(http, site("/form"))
        sid = b["id"]
        m = re.search(r'textbox "Name"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b["snapshot"])
        if m is None:
            raise Fail("no field:\n%s" % b["snapshot"])
        field = m.group(1)

        async def agent_copies(text):
            await name_field(sid, text)
            await act(http, "press", sid, key="Control+a")
            await act(http, "press", sid, key="Control+c")
            expect(await clip(sid) == text, "the agent's copy holds %r" % await clip(sid))

        async def agent_pastes():
            """What the agent's paste adds to an empty field, and its notes."""
            await act(http, "type", sid, ref=field, text="")
            b = await act(http, "press", sid, key="Control+v")
            return await name_value(sid), b["notes"]

        for end in ("completed", "cancelled"):
            await agent_copies("copied by the agent")
            person = Person((await ask(http, sid))["link"])
            try:
                # The start empties it, before any claim.
                expect(await clip(sid) == "", "the handoff began with %r on the clipboard" % await clip(sid))
                st, text = await person.claim()
                expect(st == 200, "the claim: %s %s" % (st, text))
                ws = await person.ws()
                await name_field(sid, "typed by the person")
                await ws.send_json({"t": "key", "key": "v", "ctrl": True})
                await ws.send_json({"t": "key", "key": "a", "ctrl": True})
                await ws.send_json({"t": "key", "key": "c", "ctrl": True, "copy": 1})
                got = await copied_text(ws, 1)
                expect(got == "typed by the person", "the person's copy sent %r" % got)
                expect(
                    await clip(sid) == "",
                    "the person's copy reached the session's clipboard: %r" % await clip(sid),
                )
                # The paste came before the copy, and added nothing of the agent's.
                expect(
                    await name_value(sid) == "typed by the person", "the field: %r" % await name_value(sid)
                )
                # What a VNC view's copy leaves on the session's own clipboard.
                browser.sessions[sid].clipboard = "copied in the handoff"
                if end == "completed":
                    await ws.send_json({"t": "hand-back"})
                else:
                    await ask(http, sid, cancel=True)
                await until(http, sid, end)
            finally:
                await person.close()
            expect(
                await clip(sid) == "", "after a handoff %s, the clipboard holds %r" % (end, await clip(sid))
            )
            value, notes = await agent_pastes()
            expect(value == "", "the agent pasted %r, which the person copied" % value)
            expect(any("clipboard is empty" in n for n in notes), "the paste's notes: %s" % notes)
    finally:
        handoff_view.register(Stub)
    await closed_soon("after the clipboard's handoffs")


AGENT_SECRET = "vault Pa55 w0rd"


async def own_password_shown(http, sid):
    """A person's own password, which the sweep hid, is theirs to see."""
    await act(http, "navigate", sid, url=site("/echo-pass"))
    person = Person((await ask(http, sid))["link"])
    try:
        await person.claim()
        ws = await person.ws()
        await do(ws, do="type", sel="#pw", text=SECRET)
        await do(ws, do="click", sel="#o")
        await asyncio.sleep(2)
        expect(handoff.handoffs[person.id].state == "open", "the person's own password ended the handoff")
        await person.post("/done")
    finally:
        await person.close()
    clean(await state(http, sid))


async def t_agent_secret(http, fx):
    """A secret the agent typed is never streamed to a person: no handoff starts while it
    shows in clear, and one ends when it comes into view."""
    actions.SECRET_SCHEMES = ("https", "http")  # the fixture site is http
    try:
        b = await opened(http, site("/echo-pass"))
        sid = b["id"]
        m = re.search(r'textbox "Password"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b["snapshot"])
        if m is None:
            raise Fail("no password field:\n%s" % b["snapshot"])
        await act(http, "type_secret", sid, ref=m.group(1), text=AGENT_SECRET, sites=["site.test"])

        async def asked():
            st, _ = await call(http, "/session/handoff", {"id": sid})
            return st

        # The page writes it into its own text: nothing starts.
        b = await ask(http, sid, want=409)
        expect(b.get("code") == "SECRET_SHOWN" and AGENT_SECRET not in json.dumps(b), b)
        expect(not handoff.history.get(sid) and not await listening(), "a refused handoff started")

        async def none_shown(s, strict, chrome=False):
            return False

        expect(await bites(handoff, "shows_secret", asked, refused=409, broken=none_shown) == 200, "broken")
        await ask(http, sid, cancel=True)
        # Hidden again, a handoff starts. Shown under the person, it ends at once.
        await browser.sessions[sid].page().evaluate("document.getElementById('o').textContent = ''")
        person = Person((await ask(http, sid))["link"])
        try:
            st, text = await person.claim()
            expect(st == 200, "the claim with the secret out of sight: %s %s" % (st, text))
            ws = await person.ws()
            await do(ws, do="ping")
            await asyncio.sleep(1.5)
            expect(handoff.handoffs[person.id].state == "open", "a secret behind dots ended the handoff")
            began = time.monotonic()
            await ws.send_json({"do": "run", "js": "document.getElementById('pw').type = 'text'"})
            b = await until(http, sid, "failed", within=10)
            took = time.monotonic() - began
            expect("shows in clear" in b["error"] and took < 4, "the end: %s after %.1fs" % (b, took))
            expect(AGENT_SECRET not in json.dumps(b), "the reply carries the secret: %s" % b)
        finally:
            await person.close()
        await own_password_shown(http, sid)
    finally:
        actions.SECRET_SCHEMES = ("https",)


REFORMAT = (
    "(() => { const e = document.getElementById('pw'); e.type = 'text'; "
    "e.value = e.value.split('').join('-'); })()"
)


async def t_reformatted(http, fx):
    """A field the agent's secret went into that stops showing dots shows the secret,
    whatever the page has made of its value: no handoff starts, and one ends."""
    actions.SECRET_SCHEMES = ("https", "http")  # the fixture site is http
    try:
        b = await opened(http, site("/show"))
        sid = b["id"]
        page = browser.sessions[sid].page()
        m = re.search(r'textbox "Password"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b["snapshot"])
        if m is None:
            raise Fail("no password field:\n%s" % b["snapshot"])
        await act(http, "type_secret", sid, ref=m.group(1), text=AGENT_SECRET, sites=["site.test"])
        await page.evaluate(REFORMAT)
        shown = await page.evaluate("document.getElementById('pw').value")
        expect(AGENT_SECRET not in shown and len(shown) > len(AGENT_SECRET), "the field holds %r" % shown)
        b = await ask(http, sid, want=409)
        expect(b.get("code") == "SECRET_SHOWN", "with the secret reformatted in its field: %s" % b)
        expect(not handoff.history.get(sid), "a refused handoff started")
        # Behind dots again a handoff starts, and ends when the field shows its text.
        await page.evaluate("document.getElementById('pw').type = 'password'")
        person = Person((await ask(http, sid))["link"])
        try:
            st, text = await person.claim()
            expect(st == 200, "the claim with the field showing dots: %s %s" % (st, text))
            ws = await person.ws()
            await do(ws, do="ping")
            await asyncio.sleep(1.5)
            expect(handoff.handoffs[person.id].state == "open", "a secret behind dots ended the handoff")
            await ws.send_json({"do": "run", "js": "document.getElementById('pw').type = 'text'"})
            b = await until(http, sid, "failed", within=10)
            expect("shows in clear" in b["error"], "the end: %s" % b)
        finally:
            await person.close()
    finally:
        actions.SECRET_SCHEMES = ("https",)


async def t_view_fails(http, fx):
    """A view that cannot open ends the handoff as failed, and tells the person."""
    sid = (await opened(http, site("/")))["id"]
    person = Person((await ask(http, sid))["link"])
    Stub.fail_open = True
    try:
        st, text = await person.claim()
        expect(st == 502 and person.cookie is None, "the claim of a view that fails: %s %s" % (st, text))
        b = await state(http, sid)
        expect(b["state"] == "failed" and "could not be opened" in b["error"], b)
        expect(
            "stub was told" not in b["error"] and "stub was told" not in text, "the view's own error is told"
        )
        expect(Stub.made[-1].ends == ["failed"], "the view closed as %s" % Stub.made[-1].ends)
        await act(http, "snapshot", sid)
    finally:
        Stub.fail_open = False
        await person.close()
    await closed_soon("after the view failed")


async def claim_and_leave(person, after):
    """Send person's claim as their page does, and hang up after `after` seconds, as a
    reload does while the view opens."""
    body = json.dumps({"token": person.token}).encode()
    head = (
        "POST %s/claim HTTP/1.1\r\nHost: site.test:%d\r\nOrigin: %s\r\n"
        "Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % (person.path, PORT, DOOR, len(body))
    )
    _, writer = await asyncio.open_connection("127.0.0.1", PORT, ssl=trust(), server_hostname="site.test")
    writer.write(head.encode() + body)
    await writer.drain()
    await asyncio.sleep(after)
    writer.transport.abort()


async def t_hang_up(http, fx):
    """A page that goes while the view opens, as a reload does, ends the handoff as
    abandoned once the view is open. The page's token has left its address bar, and
    its cookie would reach nobody. The agent may ask for a new link at once."""
    Stub.slow_open = 3
    try:
        sid = (await opened(http, site("/")))["id"]
        person = Person((await ask(http, sid))["link"])
        h = handoff.handoffs[person.id]
        began = time.monotonic()
        await claim_and_leave(person, 1)
        await until(http, sid, "abandoned", within=15)
        took = time.monotonic() - began
        view = Stub.made[-1]
        expect(view.opened == 1 and view.ends == ["abandoned"], "the view: %d, %s" % (view.opened, view.ends))
        expect(took < 8 and h.cookie is None, "abandoned after %.1fs, cookie kept %s" % (took, h.cookie))
        b = await ask(http, sid)
        expect(b["state"] == "pending", "the agent's next request: %s" % b)
        await ask(http, sid, cancel=True)
        # With the check gone, the same page leaves the handoff open.
        person = Person((await ask(http, sid))["link"])
        h = handoff.handoffs[person.id]
        real = handoff_port.hung_up
        handoff_port.hung_up = lambda request: False
        try:
            await claim_and_leave(person, 1)
            await asyncio.sleep(Stub.slow_open + 1)
            expect(h.state == "open", "with the check broken the handoff is %s" % h.state)
        finally:
            handoff_port.hung_up = real
        await ask(http, sid, cancel=True)
    finally:
        Stub.slow_open = 0.0
    await closed_soon("after the page that went")


async def t_browse(http, fx):
    """A browse session's person can post only with HANDOFF_BROWSE_POSTS, only while they
    hold the handoff, and the agent never can."""

    async def sent(on):
        fx.posts.clear()
        handoff.HANDOFF_BROWSE_POSTS = on
        sid, person, h = await taken(http, site("/form"), token="scout-token")
        try:
            expect(browser.sessions[sid].mode == ("act" if on else "browse"), "the mode while held")
            ws = await person.ws()
            await do(ws, do="click", sel="#send")
            await asyncio.sleep(1.5)
            during = list(fx.posts)
            await person.post("/done")
        finally:
            await person.close()
            handoff.HANDOFF_BROWSE_POSTS = False
        s = browser.sessions[sid]
        expect(s.mode == "browse", "the session's mode after the handoff: %s" % s.mode)
        b = await act(http, "navigate", sid, token="scout-token", url=site("/form"))
        fx.posts.clear()
        m = re.search(r'button "Send"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b["snapshot"])
        if m is None:
            raise Fail("no Send button:\n%s" % b["snapshot"])
        b = await act(http, "click", sid, token="scout-token", ref=m.group(1))
        expect(not fx.posts, "the agent's post went through after the handoff: %s" % fx.posts)
        await call(http, "/session/close", {"id": sid}, token="scout-token")
        return during

    expect(await sent(False) == [], "a browse session's person posted with the setting off")
    expect(await sent(True) == [{"name": "Ada"}], "with the setting on the person's post did not arrive")


HERE = ipaddress.ip_address("127.0.0.1")


async def own_link_refused(http, sid, person, token):
    """The claim of person's link, asked for by token from this address, is refused
    unspent, and the refusal is agents_own's."""
    h = handoff.handoffs[person.id]
    expect(h.asker == HERE, "the handoff was asked for from %s" % h.asker)

    async def claimed():
        return (await person.claim())[0]

    st, text = await person.about()
    expect(st == 403 and json.loads(text).get("code") == "OWN_LINK", "the about: %s %s" % (st, text))
    st, text = await person.claim()
    expect(st == 403 and json.loads(text).get("code") == "OWN_LINK", "the claim: %s %s" % (st, text))
    expect(h.state == "pending" and h.token is not None, "the refused claim spent the link")
    expect(browser.sessions[sid].mode == ("browse" if token == "scout-token" else "act"), "the mode")
    # With the check gone the same claim opens the view.
    handoff_port.refused.clear()
    st = await bites(handoff.Handoff, "agents_own", claimed, broken=lambda *a, **k: False)
    expect(st == 200 and h.state == "open", "with the check broken: %s, %s" % (st, h.state))
    await ask(http, sid, token=token, cancel=True)


async def t_own_link(http, fx):
    """An agent cannot claim its own link where it would gain by it: from the address
    that asked, a browse session's link and an unattended caller's are refused.
    An attended agent that acts shares its machine with its person, and may."""
    # A browse session, with the person's posts on and off.
    for posts in (True, False):
        handoff.HANDOFF_BROWSE_POSTS = posts
        sid = (await opened(http, site("/form"), token="scout-token"))["id"]
        person = Person((await ask(http, sid, token="scout-token"))["link"])
        try:
            await own_link_refused(http, sid, person, "scout-token")
        finally:
            handoff.HANDOFF_BROWSE_POSTS = False
            await person.close()
    # From another address the same session's link is the person's.
    person = Person((await ask(http, sid, token="scout-token"))["link"])
    try:
        asked_elsewhere(person)
        st, text = await person.claim()
        expect(st == 200, "a browse session's person, on their own device: %s %s" % (st, text))
        await ask(http, sid, token="scout-token", cancel=True)
    finally:
        await person.close()
    # A caller nobody watches, whatever its token does.
    real = session_port.unattended
    session_port.unattended = lambda request: True
    try:
        sid = (await opened(http, site("/")))["id"]
        told = await ask(http, sid)
    finally:
        session_port.unattended = real
    person = Person(told["link"])
    try:
        expect(handoff.handoffs[person.id].unattended, "the handoff does not know its caller is unattended")
        await own_link_refused(http, sid, person, "agent-token")
    finally:
        await person.close()
    # An attended agent that acts, on the same machine as its person.
    person = Person((await ask(http, sid))["link"])
    try:
        h = handoff.handoffs[person.id]
        expect(h.asker == HERE and not h.unattended, "asked from %s, unattended %s" % (h.asker, h.unattended))
        st, text = await person.claim()
        expect(st == 200 and h.state == "open", "an act token's own address: %s %s" % (st, text))
    finally:
        await person.close()
    # The settings' own check: an address in both lists is found, in either family.
    nets = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "fd00::/64")]
    expect(
        handoff_settings.shared(nets, [ipaddress.ip_network("192.0.2.75/32")]),
        "192.0.2.75 is in 192.0.2.0/24",
    )
    expect(handoff_settings.shared(nets, [ipaddress.ip_network("fd00::/8")]), "fd00::/8 holds fd00::/64")
    expect(
        not handoff_settings.shared(nets, [ipaddress.ip_network("203.0.113.0/24")]), "203.0.113.0/24 is apart"
    )


EARLIER_PASSWORD = "hunter2-Zebra-99"

EARLIER_USER = "zebra-crossing"

# The page writes the user name into its own text, the field is emptied, and the
# line is selected, with the focus on the document.
SIGNED_IN = (
    "() => { const u = document.getElementById('user'), o = document.getElementById('o');"
    " o.textContent = 'Signed in as ' + u.value; u.value = '';"
    " if (document.activeElement) document.activeElement.blur();"
    " const r = document.createRange(); r.selectNodeContents(o);"
    " getSelection().removeAllRanges(); getSelection().addRange(r); }"
)


class Viewer:
    """The live view's page over the door's socket, as a person's browser runs it: it
    acknowledges each frame, and keeps when each came and every message."""

    def __init__(self, ws):
        self.ws = ws
        self.frames: list[float] = []
        self.messages: list[dict] = []
        self.task = asyncio.create_task(self.read())

    async def read(self):
        async for msg in self.ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                self.frames.append(time.monotonic())
                with contextlib.suppress(Exception):
                    await self.ws.send_json({"t": "ack"})
            elif msg.type == aiohttp.WSMsgType.TEXT:
                self.messages.append(json.loads(msg.data))

    async def click(self, page, selector):
        box = await page.locator(selector).bounding_box()
        at = {"x": round(box["x"] + box["width"] / 2), "y": round(box["y"] + box["height"] / 2)}
        await self.ws.send_json({"t": "move", **at})
        await self.ws.send_json({"t": "down", "n": 1, **at})
        await self.ws.send_json({"t": "up", "n": 1, **at})

    async def type(self, text):
        for c in text:
            await self.ws.send_json({"t": "key", "key": c})

    async def copy(self, n, within=10):
        """The text the view sent for the person's own clipboard for copy number n."""
        await self.ws.send_json({"t": "key", "key": "c", "ctrl": True, "copy": n})
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            for m in self.messages:
                if m.get("t") == "copied" and m.get("copy") == n:
                    return m.get("text")
            await asyncio.sleep(0.05)
        raise Fail("in %ds, copy %d was not answered" % (within, n))

    async def streaming(self, within=10):
        """Wait for two more frames."""
        n = len(self.frames)
        deadline = time.monotonic() + within
        while len(self.frames) < n + 2:
            if time.monotonic() > deadline:
                raise Fail("in %ds, %d frames came" % (within, len(self.frames) - n))
            await asyncio.sleep(0.05)


async def relayed(view):
    """Wait until the live view has relayed every input it was sent."""
    await asyncio.sleep(0.2)
    deadline = time.monotonic() + 15
    while view.inbox or view.acting:
        if time.monotonic() > deadline:
            raise Fail("the view never relayed its inbox")
        await asyncio.sleep(0.05)


async def typed_earlier(http, sid):
    """A handoff of sid on /login in the live view: a person types a password and a user
    name, and hands back with both still in their fields."""
    page = browser.sessions[sid].page()
    person = Person((await ask(http, sid))["link"])
    try:
        st, text = await person.claim()
        expect(st == 200, "the first claim: %s %s" % (st, text))
        view = handoff.handoffs[person.id].view
        viewer = Viewer(await person.ws())
        for field, value in (("#pw", EARLIER_PASSWORD), ("#user", EARLIER_USER)):
            await viewer.click(page, field)
            await relayed(view)
            await viewer.type(value)
            await relayed(view)
        await viewer.ws.send_json({"t": "hand-back"})
        await until(http, sid, "completed")
    finally:
        await person.close()
    held = await page.evaluate("[document.getElementById('pw').value, document.getElementById('user').value]")
    expect(held == [EARLIER_PASSWORD, EARLIER_USER], "the fields hold %s" % held)


async def revealed(viewer, page):
    """Click Show, through the view, and return when the password field showed its text."""
    await viewer.click(page, "#eye")
    deadline = time.monotonic() + 10
    while await page.evaluate("document.getElementById('pw').type") != "text":
        if time.monotonic() > deadline:
            raise Fail("Show never switched the field")
        await asyncio.sleep(0.02)
    return time.monotonic()


def unsaid(text):
    expect(EARLIER_PASSWORD not in text and EARLIER_USER not in text, "what was typed is in %s" % text[:600])


async def own_claim_refused(http, sid):
    """With the user name in its field, the claim from the asking address ends the
    handoff before the view opens, as the agent's screenshot is refused."""
    st, b = await call(http, "/session/screenshot", {"id": sid})
    expect(st == 409, "the agent's screenshot with the user name in its field: %s" % st)
    person = Person((await ask(http, sid))["link"])
    try:
        st, text = await person.claim()
        expect(st == 409 and "could not be opened" in text, "the claim: %s %s" % (st, text))
        unsaid(text)
    finally:
        await person.close()
    b = await state(http, sid)
    expect(b["state"] == "failed" and handoff.EARLIER_REFUSAL in b["error"], "the refused claim: %s" % b)
    unsaid(json.dumps(b))


async def own_view_withholds(http, sid, page):
    """The view from the asking address streams the page the agent's screenshot may
    take. Its copy of the name is refused, a new name typed after the claim does not
    stop it, and no frame goes out once the password shows."""
    st, b = await call(http, "/session/screenshot", {"id": sid})
    expect(st == 200, "the agent's screenshot with the user name in the page's text: %s" % st)
    person = Person((await ask(http, sid))["link"])
    h = handoff.handoffs[person.id]
    try:
        st, text = await person.claim()
        view: Any = h.view  # a live.Live
        expect(st == 200 and view.earlier, "the claim: %s %s" % (st, text))
        viewer = Viewer(await person.ws())
        await viewer.streaming()
        got = await viewer.copy(1)
        expect(got == "", "the copy of the line with the user name sent %r" % got)
        # A new name, typed after the claim into the field that was empty at it.
        await viewer.click(page, "#user")
        await relayed(view)
        await viewer.type("a-new-name-42")
        await relayed(view)
        await viewer.streaming()
        expect(h.state == "open" and not view.hidden, "what was typed after the claim stopped the view")
        shown = await revealed(viewer, page)
        b = await until(http, sid, "failed", within=10)
        expect(handoff.EARLIER_REFUSAL in b["error"], "the end: %s" % b)
        unsaid(json.dumps(b))
        await asyncio.sleep(0.5)
        late = [t for t in viewer.frames if t > shown + 0.5]
        expect(not late, "%d frames went out after the password showed" % len(late))
    finally:
        await person.close()


async def t_own_unread(http, fx):
    """A claim from the asking agent's own address is refused while the page cannot be read,
    once a person has typed in an earlier handoff: what they typed cannot be withheld. An
    earlier handoff in which nobody typed is no reason to refuse it."""
    del handoff.VIEWS["live"]  # the real live view, which a person types into
    try:
        # A session has three handoffs in its life, so each case has its own session.
        sid = (await opened(http, site("/login")))["id"]
        page = browser.sessions[sid].page()
        for broken in (contextlib.nullcontext(), unread(page.main_frame)):
            person = Person((await ask(http, sid))["link"])
            try:
                with broken:
                    st, text = await person.claim()
                expect(st == 200, "a claim with nothing typed before it: %s %s" % (st, text))
                await ask(http, sid, cancel=True)
            finally:
                await person.close()
        await call(http, "/session/close", {"id": sid})
        sid = (await opened(http, site("/login")))["id"]
        page = browser.sessions[sid].page()
        await typed_earlier(http, sid)
        await page.evaluate(SIGNED_IN)
        person = Person((await ask(http, sid))["link"])
        try:
            with unread(page.main_frame):
                st, text = await person.claim()
            expect(st == 409 and "could not be checked" in text, "the claim: %s %s" % (st, text))
            unsaid(text)
        finally:
            await person.close()
        # The page answers again, and so does the next claim.
        person = Person((await ask(http, sid))["link"])
        try:
            st, text = await person.claim()
            expect(st == 200, "a claim once the page can be read: %s %s" % (st, text))
        finally:
            await person.close()
    finally:
        await call(http, "/session/close", {"id": sid})
        handoff_view.register(Stub)
    await closed_soon("after the unread page's handoffs")


async def other_view_streams(http):
    """The same page, claimed from a person's own device: the copy of the name goes to
    their clipboard, and frames go on once the password shows."""
    sid = (await opened(http, site("/login")))["id"]
    page = browser.sessions[sid].page()
    await typed_earlier(http, sid)
    await page.evaluate(SIGNED_IN)
    person = Person((await ask(http, sid))["link"])
    h = handoff.handoffs[person.id]
    try:
        asked_elsewhere(person)
        st, text = await person.claim()
        view: Any = h.view
        expect(st == 200 and view.earlier is None, "a claim from another address: %s %s" % (st, text))
        viewer = Viewer(await person.ws())
        await viewer.streaming()
        got = await viewer.copy(1)
        expect(got == "Signed in as " + EARLIER_USER, "the person's copy sent %r" % got)
        shown = await revealed(viewer, page)
        await asyncio.sleep(2)
        late = [t for t in viewer.frames if t > shown + 0.5]
        expect(late and h.state == "open", "%d frames after the password showed, %s" % (len(late), h.state))
        await ask(http, sid, cancel=True)
    finally:
        await person.close()


async def t_own_earlier(http, fx):
    """A view claimed from the asking agent's own address shows no more of what a person
    typed before the claim than the agent's own screenshot would. The claim is refused
    while it shows in a field, the copy of it is refused, and no frame goes out once the
    page shows it. What is typed after the claim is no bar. A claim from another address
    is the person's, and streams the same page."""
    del handoff.VIEWS["live"]  # the real live view, whose frames and copies are under test
    try:
        sid = (await opened(http, site("/login")))["id"]
        page = browser.sessions[sid].page()
        await typed_earlier(http, sid)
        await own_claim_refused(http, sid)
        # The field emptied and the name in the page's text, as the agent's screenshot allows.
        await page.evaluate(SIGNED_IN)
        await own_view_withholds(http, sid, page)
        await other_view_streams(http)
    finally:
        handoff_view.register(Stub)
    await closed_soon("after the earlier typing's handoffs")


async def t_clock(http, fx):
    """The reaper leaves a session a person holds, and the handoff's time is not the session's."""
    saved = session_port.SESSION_IDLE_S
    session_port.SESSION_IDLE_S = 1
    try:
        sid = (await opened(http))["id"]
        s = browser.sessions[sid]
        was = s.opened
        began = time.monotonic()
        await ask(http, sid)
        # Long enough for the reaper to look twice, past the idle limit.
        await asyncio.sleep(3 * session_port.REAP_S + session_port.SESSION_IDLE_S)
        expect(sid in browser.sessions and not s.closed, "the reaper closed a session with a live handoff")
        await ask(http, sid, cancel=True)
        held = time.monotonic() - began
        expect(
            abs((s.opened - was) - held) < 1.5,
            "the session aged %.1fs of %.1fs" % (held - (s.opened - was), held),
        )
        expect(time.monotonic() - s.used < 1.5, "the session's idle clock was not reset")
        # With the reaper's check gone it is closed under the person.
        await ask(http, sid)
        real = session.Session.handoff
        session.Session.handoff = lambda self: None  # type: ignore[method-assign]
        try:
            await harness.until(lambda: s.closed, 10, "with the check broken the reaper still left it")
        finally:
            session.Session.handoff = real  # type: ignore[method-assign]
        expect(sid not in browser.sessions, "the reaped session is still listed")
        expect(not handoff.history, "the reaped session's handoff is kept")
    finally:
        session_port.SESSION_IDLE_S = saved
    await closed_soon("after the reaped session")


async def main():
    session_port.REAP_S = 1  # read before each of the reaper's sleeps
    fx, inner = Site(site_handler), Fixture(inside_handler)
    for f in (fx, inner):
        await f.start()
    harness.SITE_PORT, harness.INSIDE_PORT = fx.port, inner.port
    write_static()
    handoff_view.register(Stub)
    # As the service's start does: the port only reads the certificate when it opens.
    tls.handoff_context()
    tests = [
        ("the handoff port's TLS", t_tls),
        ("only HANDOFF_CALLERS may ask", t_callers),
        ("the link: a GET spends nothing, a second claim fails", t_link),
        ("a wrong source, Host, Origin or cookie is refused", t_refused),
        ("refused claims are rate limited", t_claim_limit),
        ("a failure inside the door, and a watch that fails", t_errors),
        ("agent actions answer 409", t_locked),
        ("expiry at each lifetime", t_expiry),
        ("a typed password comes back as [secret]", t_secret),
        ("the note of where the person was, masked before its cut", t_note_cut),
        ("a field that shows its password is still masked", t_revealed),
        ("too many secret fields fail the sweep", t_many),
        ("a stopped action keeps its session when the sweep is slow", t_stopped_sweep),
        ("a watched field that fails once is kept", t_kept),
        ("a failed last sweep withholds the page", t_fails_closed),
        ("the jar gains only the wall cookie", t_jar),
        ("a new link keeps a hold only for its own wall", t_hold_goes_on),
        ("a new link, with a poll or a person on the old one", t_replaced),
        ("a handoff that ends while its port opens", t_ended_while_starting),
        ("a link nobody claimed leaves no sweeps behind", t_unclaimed),
        ("the listener is gone after the last handoff", t_listener),
        ("a view that cannot open", t_view_fails),
        ("a page that goes while the view opens", t_hang_up),
        ("Hand back over the view's socket", t_hand_back),
        ("an agent's secret is never streamed", t_agent_secret),
        ("an agent's secret, reformatted in its field", t_reformatted),
        ("a handoff empties the session's clipboard", t_clipboard),
        ("the live view through the door", t_live),
        ("the live view's page in a browser", t_live_page),
        ("the live view's page told a failed end", t_live_page_failed),
        ("the live view's page told nothing", t_live_page_unsaid),
        ("the live view's page left alone", t_live_page_idle),
        ("a browse session's person and HANDOFF_BROWSE_POSTS", t_browse),
        ("an agent cannot claim its own link", t_own_link),
        ("an agent's own view and what a person typed before it", t_own_earlier),
        ("a claim from the agent's address with the page unread", t_own_unread),
        ("the reaper and the session's clock", t_clock),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")
        handoff_port.refused.clear()
        pacing.pacer.cooling.clear()
        pacing.pacer.graced.clear()
        Stub.fail_open = False
        Stub.slow_open = 0.0
        await handoff_port.door.down()

    return await harness.run(
        tests, session_port.session_app(), fx, during=[session_port.reap], after_each=cleanup
    )


if __name__ == "__main__":
    harness.main(main)
