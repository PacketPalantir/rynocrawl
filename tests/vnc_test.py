"""Tests for the handoff's VNC view (service/rynocrawl/vnc.py), the headed browser
it launches (browser.py) and the session's move into it and back (session.py).

Run inside the -vnc image, against servers on 127.0.0.1 and never a real site:
tests/harness.py says how the tests are kept off them, and tests/run.sh runs
this file, with the memory the service runs under:

    docker build --platform linux/amd64 --build-arg VNC=on -t rynocrawl-test:vnc service/
    IMAGE=rynocrawl-test:vnc MEMORY=3g tests/run.sh . tests/vnc_test.py

In the default image, which has no X server, it runs the tests that need none:
the tables, the page's files, and the answer a request for the view gets there.

The person is a small RFB client, Rfb. Through the handoff port's WebSocket it
is what noVNC is to the service. Connected to the X server's own socket, which
only a test can reach, it is what would arrive with no bridge in between: a
filter is trusted once the same input, sent that way, is shown to do what the
filter stops. One test drives the page itself, vnc.html with noVNC, in a
browser.
"""

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import stat
import struct
import sys
import time
import zlib
from typing import Any
from urllib.parse import urlsplit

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
    until,
)


# The -vnc image has the X server. The default image runs what needs none.
VNC = os.path.exists("/usr/bin/Xtigervnc")
DATA = "/tmp/vnc-test"
PORT = 3011
DOOR = "https://site.test:%d" % PORT

harness.load_service(
    {
        "DATA_DIR": DATA,
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s scout:browse:%s" % (sha("agent-token"), sha("scout-token")),
        "SESSION_SOURCES": "127.0.0.1/32",
        "HANDOFF_PORT": str(PORT),
        "HANDOFF_URL": DOOR,
        "HANDOFF_SOURCES": "127.0.0.1/32",
        "HANDOFF_CALLERS": "agent scout",
        **({"HANDOFF_VNC": "on"} if VNC else {}),
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "150",
        "GLOBAL_PER_MINUTE": "1000",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "300",
    }
)

import aiohttp
from aiohttp import web
from camoufox.async_api import AsyncCamoufox
from playwright.async_api import Browser

from rynocrawl import (
    browser,
    handoff,
    handoff_port,
    handoff_settings,
    handoff_sweep,
    pacing,
    playwright_private,
    session_port,
    tls,
    vnc,
)

# What headless Firefox tells a page that asks for WebGL (tests/fingerprint_test.py).
REFUSAL = "WebGL is currently disabled."

CLEARANCE = "answered-by-a-person"

# Firefox isolates a page only when it came over a secure connection, and blocks a
# frame in it that did not. This has it take both names for secure, in the
# headless browser and so in the headed one, for t_isolated. It is set before
# the first launch.
browser.LAUNCH["firefox_user_prefs"]["dom.securecontext.allowlist"] = "site.test,other.test"

# The headers a bot wall's challenge asks for a process of its own with, and
# sends on the frame that holds its checkbox too.
ISOLATED = {
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Embedder-Policy": "require-corp",
    "Cross-Origin-Resource-Policy": "cross-origin",
}

# Every page a test reads the person's input from counts it, in its own script.
# Camoufox evaluates a test's script in a world of its own, which shares the
# document and none of the page's variables, so the counts are kept on the
# document: seen() reads them.
COUNTERS = (
    "<script>var d = document.documentElement.dataset, keys = [];"
    "d.downs = d.ups = d.menus = d.moves = d.untrusted = d.submits = 0; d.keys = '[]'; d.buttons = '';"
    "addEventListener('keydown', function (e) {"
    " keys.push((e.ctrlKey ? 'Control+' : '') + (e.metaKey ? 'Meta+' : '') + (e.altKey ? 'Alt+' : '')"
    "  + (e.shiftKey && e.key.length > 1 ? 'Shift+' : '') + e.key); d.keys = JSON.stringify(keys);"
    " if (!e.isTrusted) d.untrusted++; }, true);"
    "addEventListener('mousedown', function (e) { d.downs++; d.buttons += e.button;"
    " if (!e.isTrusted) d.untrusted++; }, true);"
    "addEventListener('mouseup', function () { d.ups++; }, true);"
    "addEventListener('contextmenu', function () { d.menus++; }, true);"
    "addEventListener('mousemove', function (e) { d.moves++; if (!e.isTrusted) d.untrusted++; }, true);"
    "</script>"
)

SEEN = """() => {
  const d = document.documentElement.dataset;
  const field = document.getElementById('field');
  return {keys: JSON.parse(d.keys || '[]'), downs: +(d.downs || 0), ups: +(d.ups || 0),
          menus: +(d.menus || 0), moves: +(d.moves || 0), untrusted: +(d.untrusted || 0),
          submits: +(d.submits || 0), buttons: d.buttons || '', value: field ? field.value : null,
          title: document.title};
}"""

# What a page can read of the browser it is in. The colours are the five a
# headed Firefox takes from GTK, each painted and read back as the page would.
READING = """() => {
  const webgl = (kind) => {
    const cv = document.createElement('canvas');
    let why = null;
    cv.addEventListener('webglcontextcreationerror', e => { why = e.statusMessage; });
    return cv.getContext(kind) ? 'a context' : 'none: ' + why;
  };
  const colour = (name) => {
    const e = document.createElement('i');
    e.style.color = name;
    document.body.appendChild(e);
    const got = getComputedStyle(e).color;
    e.remove();
    return got;
  };
  const colours = {};
  for (const name of ['AccentColor', 'Highlight', 'SelectedItem', '-moz-dialog', '-moz-dialogtext'])
    colours[name] = colour(name);
  return {webgl: webgl('webgl'), webgl2: webgl('webgl2'), colours: colours, agent: navigator.userAgent,
          platform: navigator.platform, languages: navigator.languages.join(','),
          cores: navigator.hardwareConcurrency,
          screen: [screen.width, screen.height, screen.availWidth, screen.availHeight, screen.colorDepth],
          inner: [innerWidth, innerHeight], outer: [outerWidth, outerHeight], ratio: devicePixelRatio,
          zone: Intl.DateTimeFormat().resolvedOptions().timeZone};
}"""

FIELD = (
    "<form id='form'><input id='field' aria-label='Field' autocomplete='off' "
    "style='width:400px;height:40px;font-size:20px;caret-color:transparent'></form>"
    "<script>document.getElementById('form').addEventListener('submit', function (e) {"
    " e.preventDefault(); document.documentElement.dataset.submits++; });</script>"
)

PAGES = {
    "/": "<title>Home</title><h1>Home</h1>",
    "/keys": "<title>Keys</title>" + FIELD + "<a id='link' href='/next'>next</a>" + COUNTERS,
    "/next": "<title>Next</title><h1>Second page</h1>",
    "/mail": "<title>Mail</title><a id='mail' href='mailto:someone@site.test' "
    "style='display:block;width:300px;height:80px'>Write</a>"
    "<a id='tel' href='tel:+15550100' style='display:block;width:300px;height:80px'>Call</a>",
    "/reading": "<title>Reading</title><h1>Reading</h1>",
    # A click on the input is seen by the site, so a test knows its click landed.
    "/upload": "<title>Upload</title>"
    "<input id='file' type='file' style='display:block;width:400px;height:80px'>"
    "<script>document.getElementById('file').addEventListener('click', function () { fetch('/clicked'); });"
    "</script>",
    "/clicked": "ok",
    "/opener": "<title>Opener</title><button id='open' style='width:300px;height:80px' "
    "onclick=\"window.open('/keys', '', 'left=200,top=150,width=400,height=300')\">Open</button>",
    # A form that sends by GET, so the password lands in the next page's URL.
    "/login": "<title>Login</title><form method='get' action='/next'>"
    "<input name='pass' type='password' id='field' aria-label='Password' "
    "style='width:400px;height:40px;font-size:20px'></form>",
}

# A bot wall's challenge: a 403 that a click answers, with a POST under the
# site's own /cdn-cgi/challenge-platform/, which sets cf_clearance and reloads.
WALL = (
    "<title>Just a moment...</title><h1>Checking your browser</h1>"
    "<button id='verify' style='width:240px;height:60px'>Verify you are human</button>"
    "<script>document.getElementById('verify').addEventListener('click', function () {"
    " fetch('/cdn-cgi/challenge-platform/h/g/flow/ov1', {method: 'POST', body: 'answer=1'})"
    "  .then(function (r) { if (r.ok) location.reload(); }); });</script>"
)


# What /isolated frames: a password, sent by GET to a page over the whole tab.
FRAMED = (
    "<form method='get' action='/next' target='_top'>"
    "<input name='pass' type='password' id='field' style='width:400px;height:40px;font-size:20px'></form>"
)


async def site_handler(fx, request):
    path = request.path

    def html(body, status=200, headers=None):
        return web.Response(
            text="<!doctype html><html><body>%s</body></html>" % body,
            status=status,
            content_type="text/html",
            headers=headers,
        )

    if path == "/wall":
        if request.cookies.get("cf_clearance") == CLEARANCE:
            return html("<title>Welcome</title><h1>Past the wall</h1>")
        return html(WALL, status=403, headers={"cf-mitigated": "challenge"})
    if path.startswith("/cdn-cgi/challenge-platform/") and request.method == "POST":
        answer = web.Response(text="ok")
        answer.set_cookie("cf_clearance", CLEARANCE, path="/")
        answer.set_cookie("sid", "the-person", path="/")
        return answer
    if path == "/isolated":
        # A frame of another site, in a page that asks to be isolated.
        frame = "<iframe id='frame' src='%s' style='width:600px;height:300px'></iframe>"
        return html("<title>Isolated</title>" + frame % site("/framed", "other.test"), headers=ISOLATED)
    if path == "/isolated-wall":
        frame = "<iframe id='frame' src='%s' style='width:600px;height:300px'></iframe>"
        return html(
            "<title>Just a moment...</title>" + frame % site("/framed", "other.test"),
            status=403,
            headers={**ISOLATED, "cf-mitigated": "challenge"},
        )
    if path == "/framed":
        return html(FRAMED, headers=ISOLATED)
    if path == "/stored":
        # Writes local storage, so a move can be seen to carry it.
        return html(
            "<title>Stored</title><script>localStorage.setItem('kept', 'in-local-storage');</script>",
            headers={"Set-Cookie": "seen=before-the-handoff; Path=/"},
        )
    if path == "/to-http":
        return html(
            "<title>To http</title><form method='post' action='%s'><input name='q' value='typed'>"
            "<button id='send' style='width:300px;height:80px'>Send</button></form>" % site("/in-clear")
        )
    if path in PAGES:
        return html(PAGES[path])
    return html("<title>Not found</title>", status=404)


async def inside_handler(fx, request):
    return web.Response(text="inside")


# -- the agent ----------------------------------------------------------------------


async def opened(http, url, token="agent-token"):
    st, b = await call(http, "/session/open", {"url": url}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    return b


async def ask(http, sid, token="agent-token", want=200, **body):
    st, b = await call(http, "/session/handoff", {"id": sid, "view": "vnc", **body}, token)
    expect(st == want, "handoff answered %s, wanted %s: %s" % (st, want, json.dumps(b)[:600]))
    return b


async def state(http, sid, wait=0, token="agent-token"):
    st, b = await call(http, "/session/handoff?id=%s&wait=%d" % (sid, wait), None, token, "GET")
    expect(st == 200, "the handoff's state answered %s: %s" % (st, json.dumps(b)[:600]))
    return b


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
        self.sockets: list[Any] = []

    async def close(self):
        for ws in self.sockets:
            with contextlib.suppress(Exception):
                await ws.close()
        await self.http.close()

    def headers(self):
        out = {"Origin": DOOR}
        if self.cookie:
            out["Cookie"] = "%s=%s" % (handoff_port.COOKIE, self.cookie)
        return out

    async def get(self, path):
        url = DOOR + (path if path.startswith("/static") else self.path + path)
        async with self.http.get(url, headers=self.headers(), ssl=trust()) as r:
            return r.status, await r.text(), r.headers

    async def post(self, path, body=None):
        async with self.http.post(
            DOOR + self.path + path, json=body, headers=self.headers(), ssl=trust()
        ) as r:
            text = await r.text()
            if r.status == 200 and path == "/claim":
                self.cookie = r.cookies[handoff_port.COOKIE].value
            return r.status, text

    async def ws(self):
        ws = await self.http.ws_connect(
            DOOR.replace("https", "wss") + self.path + "/ws",
            headers=self.headers(),
            ssl=trust(),
            max_msg_size=0,
        )
        self.sockets.append(ws)
        return ws


# -- an RFB client ------------------------------------------------------------------


class Socket:
    """The handoff port's WebSocket, as a stream of bytes, and the notes that came beside it."""

    def __init__(self, ws):
        self.ws = ws
        self.buffer = bytearray()
        self.notes: list[str] = []

    async def send(self, data):
        await self.ws.send_bytes(data)

    async def read(self, n):
        while len(self.buffer) < n:
            msg = await asyncio.wait_for(self.ws.receive(), 30)
            if msg.type == aiohttp.WSMsgType.TEXT:
                self.notes.append(json.loads(msg.data)["text"])
                continue
            if msg.type != aiohttp.WSMsgType.BINARY:
                raise EOFError("the socket closed: %s %s" % (msg.type, msg.data))
            self.buffer += msg.data
        got = bytes(self.buffer[:n])
        del self.buffer[:n]
        return got

    async def close(self):
        await self.ws.close()


class Unix:
    """The X server's own RFB socket: what arrives with no bridge in between."""

    def __init__(self, path):
        self.path = path
        self.r: Any = None
        self.w: Any = None

    async def send(self, data):
        self.w.write(data)
        await self.w.drain()

    async def read(self, n):
        return await asyncio.wait_for(self.r.readexactly(n), 30)

    async def close(self):
        self.w.close()


KEYSYMS = {
    "Control": 0xFFE3,
    "Shift": 0xFFE1,
    "Alt": 0xFFE9,
    "Meta": 0xFFEB,
    "Home": 0xFF50,
    "ArrowLeft": 0xFF51,
    "ArrowUp": 0xFF52,
    "ArrowRight": 0xFF53,
    "ArrowDown": 0xFF54,
    "PageUp": 0xFF55,
    "PageDown": 0xFF56,
    "End": 0xFF57,
    "Insert": 0xFF63,
    "Delete": 0xFFFF,
    "Backspace": 0xFF08,
    "Tab": 0xFF09,
    "Enter": 0xFF0D,
    "Escape": 0xFF1B,
    "Menu": 0xFF67,
    **{"F%d" % n: 0xFFBE + n - 1 for n in range(1, 13)},
}


def keysyms(combo):
    """The keysyms of a chord such as Control+Shift+a, modifiers first."""
    return [KEYSYMS[p] if p in KEYSYMS else ord(p) for p in combo.split("+")]


# The toolbar icon of the content blocker Camoufox ships, as (left, top, right,
# bottom) on the X screen. It redraws a while after a page loads, whatever the
# person does, so a test that compares two frames leaves it out.
ICON = (1200, 48, 1240, 80)


class Rfb:
    """A VNC viewer: security None, raw pixels, 32 bits."""

    def __init__(self, wire):
        self.wire = wire
        self.width = self.height = 0
        self.fb = bytearray()

    @classmethod
    async def direct(cls, path):
        wire = Unix(path)
        wire.r, wire.w = await asyncio.open_unix_connection(path)
        rfb = cls(wire)
        await rfb.connect()
        return rfb

    async def connect(self, version=b"RFB 003.008\n"):
        await self.wire.read(12)
        await self.wire.send(version)
        count = (await self.wire.read(1))[0]
        types = list(await self.wire.read(count))
        expect(types == [1], "the server offers security types %s, wanted None alone" % types)
        await self.wire.send(b"\x01")
        (result,) = struct.unpack(">I", await self.wire.read(4))
        expect(result == 0, "security None was refused")
        await self.wire.send(b"\x01")
        self.width, self.height = struct.unpack(">HH", await self.wire.read(4))
        await self.wire.read(16)
        (n,) = struct.unpack(">I", await self.wire.read(4))
        await self.wire.read(n)
        # 32 bits, depth 24, little-endian, true colour.
        await self.wire.send(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        await self.wire.send(struct.pack(">BxHi", 2, 1, 0))  # raw only
        self.fb = bytearray(self.width * self.height * 4)

    async def key(self, sym, down):
        await self.wire.send(struct.pack(">BBxxI", 4, 1 if down else 0, sym))

    async def chord(self, combo):
        syms = keysyms(combo) if isinstance(combo, str) else combo
        for s in syms:
            await self.key(s, True)
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        for s in reversed(syms):
            await self.key(s, False)
            await asyncio.sleep(0.02)

    async def text(self, text):
        for ch in text:
            if ch == "\n":
                await self.chord([KEYSYMS["Enter"]])
            elif ch.isupper() or ch in '!@#$%^&*()_+{}|:"<>?~':
                await self.chord([KEYSYMS["Shift"], ord(ch)])
            else:
                await self.chord([ord(ch)])

    async def pointer(self, x, y, buttons=0):
        await self.wire.send(struct.pack(">BBHH", 5, buttons, x, y))

    async def click(self, x, y, button=1):
        await self.pointer(x, y)
        await asyncio.sleep(0.05)
        await self.pointer(x, y, button)
        await asyncio.sleep(0.05)
        await self.pointer(x, y)
        await asyncio.sleep(0.05)

    async def frame(self):
        """The whole screen as it is now, as BGRX bytes."""
        await self.wire.send(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        while True:
            kind = (await self.wire.read(1))[0]
            if kind == 0:
                await self.wire.read(1)
                (rects,) = struct.unpack(">H", await self.wire.read(2))
                for _ in range(rects):
                    x, y, w, h, enc = struct.unpack(">HHHHi", await self.wire.read(12))
                    expect(enc == 0, "encoding %d, which was not asked for" % enc)
                    data = await self.wire.read(w * h * 4)
                    for row in range(h):
                        at = ((y + row) * self.width + x) * 4
                        self.fb[at : at + w * 4] = data[row * w * 4 : (row + 1) * w * 4]
                return bytes(self.fb)
            if kind == 2:  # bell
                continue
            raise Fail("server message %d" % kind)

    async def still(self):
        """A frame, once two taken half a second apart are the same."""
        last = await self.frame()
        for _ in range(20):
            await asyncio.sleep(0.5)
            frame = await self.frame()
            if frame == last:
                return frame
            last = frame
        return last

    def rows(self, a, b, pointer=None):
        """The rows that differ between two frames. The server draws the pointer into the
        frame, so a box around pointer, the last place it was sent, is left out,
        and so is ICON, which changes on its own."""
        stride = self.width * 4
        boxes = [ICON]
        if pointer:
            boxes.append((pointer[0] - 8, pointer[1] - 8, pointer[0] + 32, pointer[1] + 32))
        rows = []
        for y in range(self.height):
            row_a, row_b = (
                bytearray(a[y * stride : (y + 1) * stride]),
                bytearray(b[y * stride : (y + 1) * stride]),
            )
            for left, top, right, bottom in boxes:
                if top <= y < bottom:
                    start, end = max(left, 0) * 4, min(right, self.width) * 4
                    row_a[start:end] = row_b[start:end] = bytes(end - start)
            if row_a != row_b:
                rows.append(y)
        return rows

    async def close(self):
        with contextlib.suppress(Exception):
            await self.wire.close()


# -- a VNC handoff ------------------------------------------------------------------


class Held:
    """A session a person holds through the VNC view: the session, its Handoff and its
    view, the person at the door, and their RFB client over the door's socket."""

    def __init__(self, sid, person, h, rfb):
        self.sid = sid
        self.s = session_of(sid)
        self.person = person
        self.h = h
        self.view: Any = h.view
        self.rfb = rfb

    @property
    def page(self):
        return self.s.current

    async def at(self, selector):
        """The middle of an element of the session's tab, on the X screen."""
        box = await self.page.locator(selector).bounding_box()
        return round(box["x"] + box["width"] / 2), round(box["y"] + box["height"] / 2) + self.view.top

    async def seen(self):
        return await self.page.evaluate(SEEN)

    async def straight(self):
        """An RFB client on the X server's own socket, past the bridge."""
        return await Rfb.direct(self.view.x.socket)

    async def done(self):
        st, text = await self.person.post("/done")
        expect(st == 200, "done answered %s: %s" % (st, text))


@contextlib.asynccontextmanager
async def held(http, path, token="agent-token", host="site.test", own=False):
    """A session opened on path and handed to a person through the VNC view. With own,
    the link is claimed from the address that asked for it, as an agent on the
    person's machine would."""
    sid = (await opened(http, site(path, host), token))["id"]
    async with held_on(http, sid, token, own) as v:
        yield v


def session_of(sid) -> Any:
    """The open session with this id. Its context and tabs are Playwright's, untyped here."""
    return browser.sessions[sid]


def view_of(person) -> Any:
    """The view of the handoff a person claimed: a vnc.Vnc."""
    return handoff.handoffs[person.id].view


def headless() -> Any:
    """The shared headless browser."""
    return browser.holder.browser


def x_servers():
    """The pids of the X servers running."""
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            with (
                contextlib.suppress(OSError),
                open("/proc/%s/comm" % name, encoding="ascii", errors="replace") as f,
            ):
                if f.read().strip() == "Xtigervnc":
                    found.append(int(name))
    return found


def browsers():
    """The pids of the browsers Playwright's driver runs: the headless one, and any headed."""
    driver = playwright_private.driver_pid(browser.holder.manager)
    return sorted(pid for pid, parent in browser.parents().items() if parent == driver)


def listening():
    """The TCP ports listened on, and the unix sockets with no file, anywhere in the container."""
    tcp = set()
    for name in ("tcp", "tcp6"):
        with open("/proc/net/" + name, encoding="ascii") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if parts[3] == "0A":
                    tcp.add(int(parts[1].rsplit(":", 1)[1], 16))
    abstract = set()
    with open("/proc/net/unix", encoding="ascii") as f:
        for line in f.readlines()[1:]:
            parts = line.split()
            if len(parts) >= 8 and parts[7].startswith("@"):
                abstract.add(parts[7])
    return tcp, abstract


def memory():
    """What the container's group holds now, less its file cache, in MiB."""
    with open("/sys/fs/cgroup/memory.current", encoding="ascii") as f:
        used = int(f.read())
    with open("/sys/fs/cgroup/memory.stat", encoding="ascii") as f:
        stats = dict(line.split() for line in f)
    return round((used - int(stats["file"])) / (1 << 20)), round(int(stats["file"]) / (1 << 20))


def pids():
    with open("/sys/fs/cgroup/pids.current", encoding="ascii") as f:
        return int(f.read())


# -- what needs no X server ---------------------------------------------------------


async def t_keys_table(http, fx):
    """keyed(), the allowlist itself."""
    c, shift, ctrl, alt, meta = ord, {"shift": True}, {"control": True}, {"alt": True}, {"meta": True}
    cases: list[tuple[int, dict, Any]] = [
        (c("a"), {}, ("type", "a")),
        (c("A"), shift, ("type", "A")),
        (c(" "), {}, ("type", " ")),
        (0xE9, {}, ("type", "é")),
        (0x01000000 | 0x20AC, {}, ("type", "€")),
        (0x01000000 | 0x1F600, {}, ("type", "\U0001f600")),
        (0xFFB5, {}, ("type", "5")),  # the keypad's
        (0xFF0D, {}, ("press", "Enter")),
        (0xFF8D, {}, ("press", "Enter")),
        (0xFF09, {}, ("press", "Tab")),
        (0xFF09, shift, ("press", "Shift+Tab")),
        (0xFE20, {}, ("press", "Shift+Tab")),
        (0xFF08, {}, ("press", "Backspace")),
        (0xFFFF, {}, ("press", "Delete")),
        (0xFF51, shift, ("press", "Shift+ArrowLeft")),
        (0xFF52, {}, ("press", "ArrowUp")),
        (0xFF50, {}, ("press", "Home")),
        (0xFF57, {}, ("press", "End")),
        (0xFF1B, {}, ("press", "Escape")),
        (c("a"), ctrl, ("press", "Control+a")),
        (c("z"), ctrl, ("press", "Control+z")),
        (c("A"), ctrl, ("press", "Control+a")),  # Caps Lock is on
        # The clipboard's chords, done on the session's own clipboard.
        (c("c"), ctrl, ("clip", "copy")),
        (c("x"), ctrl, ("clip", "cut")),
        (c("v"), ctrl, ("clip", "paste")),
        (c("C"), meta, ("clip", "copy")),
        (c("V"), {**ctrl, **shift}, ("clip", "paste")),
        (0xFFFF, shift, ("clip", "cut")),  # Shift+Delete
        (0xFF63, shift, ("clip", "paste")),  # Shift+Insert
        (0xFF63, ctrl, ("clip", "copy")),  # Control+Insert
        (c("c"), {**ctrl, **alt}, None),
        # A Mac's Command is Control.
        (c("a"), meta, ("press", "Control+a")),
        (c("z"), meta, ("press", "Control+z")),
        (c("t"), meta, None),
        (c("t"), ctrl, None),
        (c("n"), ctrl, None),
        (c("l"), ctrl, None),
        (c("w"), ctrl, None),
        (c("A"), {**ctrl, **shift}, None),  # the add-ons manager
        (c("Z"), {**ctrl, **shift}, None),
        (0xFF09, ctrl, None),
        (0xFF0D, ctrl, None),
        (c("d"), alt, None),
        (0xFF51, alt, None),
        (0xFF50, alt, None),
        (c("a"), {**ctrl, **alt}, None),
        (0xFF55, {}, None),  # Page Up
        (0xFF56, {}, None),
        (0xFF63, {}, None),  # Insert
        (0xFF67, {}, None),  # Menu
        (0xFFE3, {}, None),  # Control by itself
        (0x01000000 | 0x0007, {}, None),  # a control character
        (0x01000000 | 0xD800, {}, None),  # half a surrogate pair
        (0x00, {}, None),
        (0x1F, {}, None),
        (0x7F, {}, None),
        (0xFFFFFFFF, {}, None),
        *((0xFFBE + n, {}, None) for n in range(12)),  # F1 to F12
        *((0xFFBE + n, shift, None) for n in range(12)),
    ]
    for keysym, mods, want in cases:
        got = vnc.keyed(keysym, **mods)
        expect(got == want, "keyed(0x%x, %s) is %s, wanted %s" % (keysym, mods, got, want))
    if VNC:
        # noVNC's own table, read from the copy the image serves.
        expect(vnc.keyed(0x06C1) == ("type", "а"), "Cyrillic a is %s" % (vnc.keyed(0x06C1),))
        expect(vnc.keyed(0x01A1) == ("type", "Ą"), "A ogonek is %s" % (vnc.keyed(0x01A1),))
        expect(len(vnc.LEGACY) > 500, "the legacy keysyms: %d" % len(vnc.LEGACY))


async def t_pointer_table(http, fx):
    """pointed(): the left button and the wheel, and nothing over the toolbar."""
    top = 85
    cases = [
        # (mask, x, y, held) -> (mask, x, y)
        ((0, 600, 400, 0), (0, 600, 400)),
        ((1, 600, 400, 0), (1, 600, 400)),
        ((2, 600, 400, 0), (0, 600, 400)),  # the middle button
        ((4, 600, 400, 0), (0, 600, 400)),  # the right button
        ((5, 600, 400, 0), (1, 600, 400)),
        ((0x80, 600, 400, 0), (0, 600, 400)),  # the eighth: back
        ((8, 600, 400, 0), (8, 600, 400)),  # the wheel
        ((0x10, 600, 400, 0), (0x10, 600, 400)),
        ((0x60, 600, 400, 0), (0x60, 600, 400)),
        ((0, 600, 40, 0), (0, 600, top)),  # over the toolbar: held at the page's edge
        ((1, 600, 40, 0), (0, 600, top)),  # nothing is pressed there
        ((8, 600, 40, 0), (0, 600, top)),  # nor turned
        ((1, 600, 40, 1), (1, 600, top)),  # a drag that leaves the page goes on
        ((0, 600, 40, 1), (0, 600, top)),  # and ends
        ((1, 600, 84, 0), (0, 600, top)),
        ((1, 600, 85, 0), (1, 600, 85)),
        ((1, 5000, 5000, 0), (1, vnc.SCREEN[0] - 1, vnc.SCREEN[1] - 1)),
    ]
    for args, want in cases:
        got = vnc.pointed(*args, top)
        expect(got == want, "pointed%s is %s, wanted %s" % (args, got, want))


def fed(*pieces):
    stream = vnc.Stream()
    out = []
    for piece in pieces:
        out += stream.feed(piece)
    return out


async def t_stream(http, fx):
    """Stream: the handshake it takes, the messages it knows, and what it refuses."""
    hello = vnc.VERSION + b"\x01" + b"\x00"
    start = [("raw", vnc.VERSION), ("raw", b"\x01"), ("raw", b"\x01")]
    expect(fed(hello) == start, "the handshake: %s" % fed(hello))
    # One byte at a time reads the same.
    key = struct.pack(">BBxxI", 4, 1, 0x61)
    pointer = struct.pack(">BBHH", 5, 1, 300, 200)
    request = struct.pack(">BBHHHH", 3, 1, 0, 0, 1280, 805)
    pixels = struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
    cut = struct.pack(">B3xI", 6, 5) + b"hello"
    whole = hello + pixels + key + cut + pointer + request
    want = [
        *start,
        ("raw", pixels),
        ("key", True, 0x61),
        ("cut", 5),
        ("pointer", 1, 300, 200),
        ("raw", request),
    ]
    expect(fed(whole) == want, "the messages: %s" % fed(whole))
    expect(fed(*(bytes([b]) for b in whole)) == want, "byte by byte: %s" % fed(*(bytes([b]) for b in whole)))
    # The encodings asked for are cut to the ones the view carries.
    asked = [7, 16, 5, 0, 21, 50, -260, -23, -32, -247, -223, -224, -239, -258, -261, -308, -309, -312, -313]
    asked += [-307, -316, 0x574D5664, 0xC0A1E5CE - (1 << 32)]
    sent = struct.pack(">BxH%di" % len(asked), 2, len(asked), *asked)
    (got,) = fed(hello + sent)[3:]
    count = struct.unpack(">H", got[1][2:4])[0]
    kept = list(struct.unpack(">%di" % count, got[1][4:]))
    expect(kept == [7, 16, 5, 0, -247, -224], "the encodings kept: %s" % kept)
    expect(len(got[1]) == 4 + 4 * count and got[1][0] == 2, "the message rebuilt: %r" % got[1])
    # The extended clipboard writes its length as a negative number: skipped all the same.
    extended = struct.pack(">B3xi", 6, -8) + b"12345678"
    expect(fed(hello + extended + key)[3:] == [("cut", 8), ("key", True, 0x61)], "an extended cut")
    refused = {
        "another version": b"RFB 003.003\n",
        "VNC authentication": vnc.VERSION + b"\x02",
        "a message of an unknown type": hello + b"\x07" + b"\x00" * 16,
        "the QEMU key event": hello + struct.pack(">BBHII", 255, 0, 1, 0x61, 0x1E),
        "a change of screen size": hello + struct.pack(">BxHHBx", 251, 800, 600, 0),
        "a fence": hello + struct.pack(">B3xIB", 248, 0, 0),
        "cut text past the limit": hello + struct.pack(">B3xI", 6, vnc.CUT_MAX + 1),
    }
    for what, data in refused.items():
        try:
            got_events = fed(data)
        except vnc.Malformed:
            continue
        raise Fail("%s was read: %s" % (what, got_events))


async def t_static(http, fx):
    """The person's page runs under CSP default-src 'self': it loads its script and
    style from the files Vnc names, and carries none inline."""
    folder = vnc.Vnc.static_dir
    with open(os.path.join(folder, vnc.Vnc.html), encoding="utf-8") as f:
        page = f.read()
    for name in vnc.Vnc.assets:
        expect(os.path.isfile(os.path.join(folder, name)), "%s is missing" % name)
        expect('"/static/%s"' % name in page, "the page does not load %s" % name)
    scripts = re.findall(r"<script\b[^>]*>", page)
    expect(scripts and all(" src=" in t for t in scripts), "an inline script: %s" % scripts)
    expect(not re.search(r"\sstyle=|<style\b|\son[a-z]+=", page), "an inline style or handler")
    code = {}
    for name in ("vnc.js", "handoff.js"):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            code[name] = f.read()
        for unsafe in ("eval(", "new Function", "innerHTML", 'setAttribute("style', ".style."):
            expect(unsafe not in code[name], "%s uses %s" % (name, unsafe))
    expect(
        'from "/static/vnc/novnc/core/rfb.js"' in code["vnc.js"],
        "vnc.js does not load noVNC from the view's tree",
    )
    expect('from "/static/handoff.js"' in code["vnc.js"], "vnc.js does not load the page's shared script")
    shared = code["handoff.js"]
    expect('base + "/done"' in shared and '"POST"' in shared, "Hand back does not POST /h/<id>/done")
    expect('"/about"' in shared and '"/claim"' in shared, "the page does not read the link before its claim")
    expect(vnc.Vnc.trees == {"novnc": handoff_settings.NOVNC_DIR}, "the view's trees: %s" % vnc.Vnc.trees)


async def t_view_off(http, fx):
    """In the default image the view is off, and asking for it says so."""
    sid = (await opened(http, site("/")))["id"]
    b = await ask(http, sid, want=409)
    expect(b.get("code") == "VIEW_OFF" and "HANDOFF_VNC" in b["error"], "the answer: %s" % b)


# -- the X server and the browser ---------------------------------------------------


# The flags the X server runs with, as the handoff's plan gives them.
FLAGS = (
    "-rfbunixpath %s -rfbport -1 -nolisten tcp -nolisten local -SecurityTypes None "
    "-SendCutText=0 -SendPrimary=0 -AcceptSetDesktopSize=0"
)


async def x_server_as_planned(view):
    """t_x_server's look at the X server itself: its flags, its private directory, its
    RFB socket, and the cookie no X client is taken without."""
    servers = x_servers()
    expect(servers == [view.x.proc.pid], "the X servers: %s" % servers)
    with open("/proc/%d/cmdline" % servers[0], encoding="utf-8") as f:
        command = f.read().rstrip("\0").split("\0")
    want = ["Xtigervnc", "-depth", "24", view.x.display, "-geometry", "1280x805"]
    want += (FLAGS % view.x.socket).split() + ["-auth", view.x.authority]
    expect(command == want, "the X server runs as %s" % command)
    folder = os.stat(view.x.dir)
    expect(stat.S_IMODE(folder.st_mode) == 0o700, "the socket's directory is %o" % folder.st_mode)
    expect(folder.st_uid == os.getuid(), "the socket's directory is uid %d's" % folder.st_uid)
    sock = os.stat(view.x.socket)
    expect(
        stat.S_ISSOCK(sock.st_mode) and stat.S_IMODE(sock.st_mode) == 0o600,
        "the socket: %o" % sock.st_mode,
    )
    cookie = os.stat(view.x.authority)
    expect(
        stat.S_IMODE(cookie.st_mode) == 0o600 and cookie.st_size > 40,
        "the X cookie's file: %o" % cookie.st_mode,
    )
    # The X socket is where X puts it, open to all, and takes no client without the cookie.
    expect(await x_setup(view.x.number) == 0, "the X server took a client with no cookie")
    expect(await x_setup(view.x.number, view.x.authority) == 1, "the X server refused its own cookie")


async def t_x_server(http, fx):
    """One X server with the plan's flags, its RFB socket in a directory that is the
    service user's alone, no TCP port and no abstract socket. One headed browser
    beside the headless one. All of it gone at the end."""
    sid = (await opened(http, site("/keys")))["id"]
    told = await ask(http, sid)
    expect(told["view"] == "vnc" and told["state"] == "pending", "the reply: %s" % told)
    expect(not x_servers(), "an X server runs before the link is claimed")
    tcp, abstract = listening()
    was = browsers()
    expect(len(was) == 1, "the browsers before: %s" % was)
    person = Person(told["link"])
    try:
        st, text = await person.post("/claim", {"token": person.token})
        expect(st == 200, "the claim answered %s: %s" % (st, text))
        view = view_of(person)
        await x_server_as_planned(view)
        now_tcp, now_abstract = listening()
        expect(now_tcp == tcp, "new TCP ports are listened on: %s" % (now_tcp - tcp))
        expect(now_abstract == abstract, "new abstract sockets: %s" % (now_abstract - abstract))
        now = browsers()
        expect(len(now) == 2 and set(was) < set(now), "the browsers during: %s" % now)
        s = session_of(sid)
        expect(s.headed is view.headed.browser and s.context.browser is s.headed, "the session did not move")
        expect(s.alive(), "the session reads as dead in the headed browser")
        expect(view.top == 85, "the toolbar is %s rows" % view.top)
        folder_path, display = view.x.dir, view.x.number
        st, text = await person.post("/done")
        expect(st == 200, "done answered %s: %s" % (st, text))
    finally:
        await person.close()
    expect((await state(http, sid))["state"] == "completed", "not completed")
    expect(not x_servers(), "an X server is left: %s" % x_servers())
    expect(browsers() == was, "the browsers after: %s, before %s" % (browsers(), was))
    expect(not os.path.exists(folder_path), "the socket's directory is left")
    expect(not os.path.exists("/tmp/.X11-unix/X%d" % display), "the X socket is left")
    await until(lambda: not handoff_port.door.listening, 10, "the handoff port stayed open")
    expect(listening() == (tcp - {PORT}, abstract), "what listens after: %s" % (listening(),))
    s = session_of(sid)
    expect(s.headed is None and s.context.browser is headless(), "the session did not move back")
    expect(s.alive(), "the session reads as dead after the move back")


async def x_setup(number, authority=None):
    """Connect to X display number as a client does, with the cookie in the file
    authority or with none, and return the server's answer: 1 for taken, 0 for
    refused."""
    name = data = b""
    if authority:
        with open(authority, "rb") as f:
            raw = f.read()
        name, data = b"MIT-MAGIC-COOKIE-1", raw[-16:]

    def padded(b):
        return b + b"\0" * (-len(b) % 4)

    reader, writer = await asyncio.open_unix_connection("/tmp/.X11-unix/X%d" % number)
    try:
        writer.write(
            struct.pack("<BxHHHHxx", ord("l"), 11, 0, len(name), len(data)) + padded(name) + padded(data)
        )
        await writer.drain()
        return (await asyncio.wait_for(reader.readexactly(1), 10))[0]
    finally:
        writer.close()


async def t_cap_race(http, fx):
    """Two requests for the view at once, on two sessions: one is answered, and the other
    refused, however their awaits fall. A view that opens past the cap is refused too."""
    first = (await opened(http, site("/keys")))["id"]
    second = (await opened(http, site("/next")))["id"]
    for _ in range(3):
        got = await asyncio.gather(
            call(http, "/session/handoff", {"id": first, "view": "vnc"}),
            call(http, "/session/handoff", {"id": second, "view": "vnc"}),
        )
        statuses = sorted(st for st, _ in got)
        expect(statuses == [200, 409], "two requests at once answered %s: %s" % (statuses, got))
        refused = next(b for st, b in got if st == 409)
        expect(
            refused.get("code") == "VIEW_REFUSED" and "HANDOFF_VNC_MAX" in refused["error"],
            "refused: %s" % refused,
        )
        expect(len(handoff.live_handoffs("vnc")) == 1, "%d live" % len(handoff.live_handoffs("vnc")))
        for sid in (first, second):
            await call(http, "/session/handoff", {"id": sid, "cancel": True})
        # A session has three handoffs in its life.
        for sid in (first, second):
            await call(http, "/session/close", {"id": sid})
        first = (await opened(http, site("/keys")))["id"]
        second = (await opened(http, site("/next")))["id"]
    # open() counts again: a view is refused while another holds an X server.
    other = vnc.Vnc(session_of(second), None)
    try:
        vnc.running.add(other)
        told = await ask(http, first)
        person = Person(told["link"])
        try:
            st, text = await person.post("/claim", {"token": person.token})
            expect(st == 503 and "at most 1" in text, "the claim answered %s: %s" % (st, text))
        finally:
            await person.close()
        expect(
            not x_servers() and len(browsers()) == 1, "a refused open left %s %s" % (x_servers(), browsers())
        )
    finally:
        vnc.running.discard(other)
    expect(not vnc.running, "a view is left counted: %s" % vnc.running)


async def t_teardown(http, fx):
    """The view's teardown, each step at its bound, fits in the time a handoff's end
    waits for it, and an end that finds nothing hung takes far less."""
    expect(vnc.TEARDOWN_S < handoff.VIEW_CLOSE_S, "%d s against %d" % (vnc.TEARDOWN_S, handoff.VIEW_CLOSE_S))
    parts = 2 * vnc.LET_GO_S + vnc.MOVE_S + browser.HEADED_CLOSE_S + browser.KILLED_S + vnc.X_STOP_S
    expect(parts == vnc.TEARDOWN_S, "the teardown's bound is %d, and its steps %d" % (vnc.TEARDOWN_S, parts))
    async with held(http, "/keys") as v:
        began = time.monotonic()
        await v.view.close("cancelled")
        took = time.monotonic() - began
        expect(took < vnc.TEARDOWN_S, "the teardown took %.1fs" % took)
        expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))
        expect(v.s.headed is None and v.s.alive(), "the session did not move back")


async def t_move_stopped(http, fx):
    """A move stopped after the session took its new context still closes the old one,
    and the cookies in it."""
    sid = (await opened(http, site("/stored")))["id"]
    s = session_of(sid)
    old = s.context
    real = s.context_in

    async def hung(target, state):
        context = await real(target, state)

        async def never(*args, **kwargs):
            await asyncio.Event().wait()

        context.new_page = never
        return context

    s.context_in = hung
    try:
        moving = asyncio.ensure_future(s.move(headless(), headed=False))
        await until(lambda: s.context is not old, 15, "the session never took the new context")
        moving.cancel()
        await asyncio.wait({moving}, timeout=5)
        expect(moving.cancelled(), "the move was not stopped")
    finally:
        s.context_in = real
    await until(lambda: old not in headless().contexts, 15, "the old context was left open")


async def t_move_stopped_adopting(http, fx):
    """A move stopped while the session takes its new context ends at once, and the
    session stays where it was, though the new context's close never answers. The
    view's teardown counts MOVE_S for the move, and nothing for that close."""
    sid = (await opened(http, site("/stored")))["id"]
    s = session_of(sid)
    old = s.context
    real = s.context_in
    made: list = []

    async def never(*args, **kwargs):
        await asyncio.Event().wait()

    async def hung(target, state):
        context = await real(target, state)
        made.append(context.close)
        context.route = never
        context.close = never
        return context

    s.context_in = hung
    try:
        moving = asyncio.ensure_future(s.move(headless(), headed=False))
        await until(lambda: made, 15, "the move never made its new context")
        await asyncio.sleep(0.2)
        moving.cancel()
        began = time.monotonic()
        await asyncio.wait({moving}, timeout=5)
        took = time.monotonic() - began
        expect(moving.done() and moving.cancelled(), "the stopped move had not ended after 5 s")
        expect(took < 1, "the stopped move took %.1f s to end" % took)
        expect(s.context is old, "the session left its context")
    finally:
        s.context_in = real
        for close in made:
            with contextlib.suppress(Exception):
                await close()


async def t_protocols(http, fx):
    """A link another program would open, such as mailto:, draws no dialog over the page."""
    async with held(http, "/mail") as v:
        for selector in ("#mail", "#tel"):
            x, y = await v.at(selector)
            await v.rfb.pointer(x, y)
            before = await v.rfb.still()
            await v.rfb.click(x, y)
            await asyncio.sleep(2.5)
            after = await v.rfb.still()
            rows = v.rfb.rows(before, after, (x, y))
            expect(
                len(rows) < 100,
                "a %s link drew over the page: rows %s" % (selector, rows_said(v, before, after)),
            )
            expect(len(v.s.tabs) == 1, "a %s link opened a tab" % selector)


async def t_click_type(http, fx):
    """A click lands where it was aimed, typing reaches the field, and every event is
    the browser's own."""
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        before = v.view.last_input
        await v.rfb.click(x, y)
        await v.rfb.text("Hello, World 1!")
        await until(lambda: value_is(v, "Hello, World 1!"), 10, "the field never held the text")
        await v.rfb.chord("Backspace")
        await v.rfb.chord("Home")
        await v.rfb.text("é")
        await v.rfb.chord("Shift+End")
        await until(lambda: value_is(v, "éHello, World 1"), 10, "the field never held the edits")
        for i in range(20):
            await v.rfb.pointer(300 + i * 20, 400 + (i * i) % 50)
            await asyncio.sleep(0.02)
        await v.rfb.chord("Enter")
        await until(lambda: submitted(v), 10, "Enter never sent the form")
        got = await v.seen()
        expect(got["downs"] == 1 and got["buttons"] == "0", "the page saw the clicks %s" % got)
        expect(got["moves"] >= 20, "the page saw %d moves of 20" % got["moves"])
        expect(got["untrusted"] == 0, "%d events were not the browser's own" % got["untrusted"])
        expect(v.view.last_input > before, "the person's input did not reset the idle clock")
        expect(v.view.keys >= 18 and v.view.pointers >= 23, "the counts: %s keys" % v.view.keys)


async def value_is(v, want):
    return (await v.seen())["value"] == want


async def submitted(v):
    return (await v.seen())["submits"] == 1


# Chords and keys that do something in a Firefox given them, none of which the view carries.
DROPPED = (
    "Control+t",
    "Control+n",
    "Control+l",
    "Control+k",
    "Control+w",
    "Control+r",
    "Control+f",
    "Control+h",
    "Control+b",
    "Control+Shift+A",
    "Control+Shift+Y",
    "Control+Shift+P",
    "Control+Tab",
    "Alt+ArrowLeft",
    "Alt+d",
    "Alt+Home",
    "Meta+t",
    "Alt+c",
    "F5",
    "F6",
    "F7",
    "F10",
    "F11",
    "F12",
    "Shift+F10",
    "Menu",
    "PageDown",
    "Insert",
)


async def t_chords(http, fx):
    """A chord is dropped: the page sees no key of it, and the browser does nothing.
    Control+a and Control+z reach the page. Tab stays in the page, where the
    same keys sent to the X server walk into the toolbar."""
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        await v.rfb.click(x, y)
        await v.rfb.text("abc")
        await until(lambda: value_is(v, "abc"), 10, "the field never held the text")
        before = await v.rfb.still()
        dropped = v.view.dropped
        for combo in DROPPED:
            await v.rfb.chord(combo)
        await asyncio.sleep(1.5)
        got = await v.seen()
        # Shift alone goes to the X server, for the pointer's sake, and the page sees it.
        keys = typed_keys(got["keys"])
        expect(keys == ["a", "b", "c"], "the page saw keys of a dropped chord: %s" % got["keys"])
        expect(v.view.dropped - dropped == len(DROPPED), "%d dropped" % (v.view.dropped - dropped))
        expect(len(v.s.tabs) == 1 and v.page.url == site("/keys"), "the tab moved: %s" % v.page.url)
        expect(len(browsers()) == 2 and v.s.alive(), "a chord closed a browser")
        after = await v.rfb.still()
        expect(
            not v.rfb.rows(before, after, (x, y)), "the screen changed: rows %s" % rows_said(v, before, after)
        )
        # The two chords that pass.
        await v.rfb.chord("Control+a")
        await v.rfb.text("Z")
        await until(lambda: value_is(v, "Z"), 10, "Control+a did not select the field's text")
        await v.rfb.chord("Control+z")
        await until(lambda: value_is(v, "abc"), 10, "Control+z did not undo")
        keys = typed_keys((await v.seen())["keys"])
        expect(keys[3:] == ["Control+a", "Z", "Control+z"], "the page saw %s" % keys[3:])
        # Tab, through the view: twelve of them never leave the page, and what
        # is typed after lands in it.
        before = await v.rfb.still()
        for _ in range(12):
            await v.rfb.chord("Tab")
        await v.rfb.text("about:preferences")
        await asyncio.sleep(1.5)
        after = await v.rfb.still()
        toolbar = [r for r in v.rfb.rows(before, after) if r < v.view.top]
        expect(not toolbar, "Tab through the view changed the toolbar: rows %s" % rows_said(v, before, after))
        expect(len(v.s.tabs) == 1 and v.page.url == site("/keys"), "Tab left the page: %s" % v.page.url)
        expect((await v.seen())["keys"].count("Tab") == 12, "the page saw %s" % (await v.seen())["keys"])
        # The same keys to the X server itself reach the toolbar: the reason no
        # key goes that way.
        direct = await v.straight()
        try:
            await direct.pointer(x, y)
            for _ in range(5):
                await direct.chord("Tab")
                await asyncio.sleep(0.1)
            await asyncio.sleep(1)
            after = await v.rfb.still()
            toolbar = [r for r in v.rfb.rows(before, after) if r < v.view.top]
            expect(
                toolbar, "Tab sent to the X server did not reach the toolbar, as it did when this was built"
            )
        finally:
            await direct.close()


async def t_clipboard(http, fx):
    """Control+c, x and v, and a Mac's Command with them, work on the session's own
    clipboard: the page sees no key of them, and the handoff's end empties it."""
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        await v.rfb.click(x, y)
        await v.rfb.text("copy me")
        await until(lambda: value_is(v, "copy me"), 10, "the field never held the text")
        await v.rfb.chord("Meta+a")
        await v.rfb.chord("Control+c")
        await until(
            lambda: v.s.clipboard == "copy me", 10, lambda: "the session's clipboard holds %r" % v.s.clipboard
        )
        await v.rfb.chord("End")
        await v.rfb.chord("Control+v")
        await v.rfb.chord("Shift+Insert")
        await until(lambda: value_is(v, "copy me" * 3), 10, "the pastes never arrived")
        await v.rfb.chord("Control+a")
        await v.rfb.chord("Control+x")
        await until(lambda: value_is(v, ""), 10, "the cut left the text")
        expect(v.s.clipboard == "copy me" * 3, "the cut kept %r" % v.s.clipboard)
        keys = typed_keys((await v.seen())["keys"])
        clips = [k for k in keys if k.lower() in ("control+c", "control+v", "control+x") or "Insert" in k]
        expect(not clips, "the page saw a clipboard chord: %s" % keys)
        await v.done()
        expect(v.s.clipboard == "", "the handoff's end left the clipboard: %r" % v.s.clipboard)


async def t_typed(http, fx):
    """What the person types is masked for the agent whatever the field is, with its
    edits followed, and what they paste too."""
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        await v.rfb.click(x, y)
        await v.rfb.text("my-user-nameX")
        await v.rfb.chord("Backspace")
        await until(lambda: value_is(v, "my-user-name"), 10, "the field never held the text")
        expect(any(e[2] for e in v.s.swept_fields), "the field the person typed into is not watched")
        await v.done()
        # The run as it was sent, and as the field held it after the Backspace.
        masked = {"my-user-nameX", "my-user-name"} & set(v.s.secrets)
        expect(len(masked) == 2, "the session masks %s" % sorted(masked))
        expect("my-user-name" in v.s.typed, "the value is not marked as typed")
        b = await state(http, v.sid)
        text = json.dumps(b)
        expect(b["state"] == "completed", "the handoff is %s: %s" % (b["state"], b.get("error")))
        expect("my-user-name" not in text, "the reply: %s" % text[:400])
        # The session is on a blank tab now. Wherever the value comes back, it is masked.
        expect(v.s.scrub("as my-user-name was") == "as [secret] was", "the value is not masked in a reply")
        # Back in the headless browser, a field that comes to hold what the person
        # typed, as one the browser fills again does, is found by the sweep
        # before each reply and masked whole, whatever is added to it.
        await act(http, "navigate", v.sid, url=site("/keys"))
        await v.s.current.evaluate("document.getElementById('field').value = 'my-user-name and-more'")
        b = await act(http, "snapshot", v.sid)
        text = json.dumps(b)
        expect(
            "and-more" not in text and "[secret]" in text, "the reply after the move back: %s" % text[:600]
        )
        expect(any(e[2] for e in v.s.swept_fields), "the field is not watched in the headless browser")
        # The address the person typed at came back with the session, so any
        # filled text field of it is watched there, whatever it holds.
        expect(site("/keys") in v.s.typed_urls, "the address typed at was not kept: %s" % v.s.typed_urls)
        await act(http, "navigate", v.sid, url=site("/next"))
        await act(http, "navigate", v.sid, url=site("/keys"))
        await v.s.current.evaluate("document.getElementById('field').value = 'entirely other words'")
        text = json.dumps(await act(http, "snapshot", v.sid))
        expect("other words" not in text and "[secret]" in text, "a field at that address: %s" % text[:600])


# The core's sweep, and whether the stand-in for it fails in the headless browser too.
FAILING: dict[str, Any] = {"real": None, "always": False}


async def failing(session):
    """A sweep that cannot read the headed browser's tabs."""
    if session.headed is not None or FAILING["always"]:
        raise handoff_sweep.Unread("the test's sweep could not read the page")
    await FAILING["real"](session)


async def t_unswept(http, fx):
    """A closing sweep that cannot read the headed browser's tabs ends the handoff as
    failed, and the session moves back all the same. One that still fails then
    leaves the session's pages withheld, 409 UNSWEPT, until a sweep succeeds."""
    real = handoff.sweep
    FAILING.update(real=real, always=False)
    async with held(http, "/keys") as v:
        try:
            handoff.sweep = failing
            await v.done()
            b = await state(http, v.sid)
            expect(b["state"] == "failed" and "check" in b.get("error", ""), "the handoff: %s" % b)
            expect(
                v.s.headed is None and b["url"] == "about:blank",
                "the session did not move back: %s" % b["url"],
            )
            expect(not v.s.unswept, "a session on a blank tab, swept, is withheld")
            expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))
        finally:
            handoff.sweep = real
    async with held(http, "/keys") as v:
        try:
            handoff.sweep = failing
            FAILING["always"] = True
            await v.done()
            st, b = await call(http, "/session/handoff?id=%s&wait=0" % v.sid, None, "agent-token", "GET")
            expect(v.h.state == "failed" and v.h.error == handoff.UNSWEPT, "the handoff: %s" % v.h.error)
            expect(v.s.unswept, "the session is not withheld")
            st, b = await call(http, "/session/snapshot", {"id": v.sid})
            expect(st == 409 and b.get("code") == "UNSWEPT", "a read answered %s %s" % (st, b))
            FAILING["always"] = False
            st, b = await call(http, "/session/snapshot", {"id": v.sid})
            expect(st == 200 and not v.s.unswept, "a read after a sweep that worked answered %s" % st)
        finally:
            handoff.sweep = real
    expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))


def typed_keys(keys):
    """The keys a page saw, less each press of a modifier by itself."""
    return [k for k in keys if k not in ("Shift+Shift", "Control+Control")]


def rows_said(v, a, b):
    """Where two frames differ, for a failure's message: its rows and its columns. With
    DUMP naming a directory, the second frame is written there as a PNG."""
    rows = v.rfb.rows(a, b)
    if not rows:
        return "none"
    stride = v.rfb.width * 4
    cols = [
        x
        for x in range(v.rfb.width)
        if any(
            a[y * stride + x * 4 : y * stride + x * 4 + 4] != b[y * stride + x * 4 : y * stride + x * 4 + 4]
            for y in rows
        )
    ]
    if os.environ.get("DUMP"):
        png(v.rfb, b, os.path.join(os.environ["DUMP"], "frame-%d.png" % int(time.time() * 10)))
    return "%d-%d (%d), columns %d-%d" % (rows[0], rows[-1], len(rows), cols[0], cols[-1])


def png(rfb, frame, path):
    rgb = bytearray(rfb.width * rfb.height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = frame[2::4], frame[1::4], frame[0::4]
    stride = rfb.width * 3
    raw = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(rfb.height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", rfb.width, rfb.height, 8, 2, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(raw, 6)))
        f.write(chunk(b"IEND", b""))


async def t_pointer(http, fx):
    """Nothing is pressed over the browser's toolbar, and the right and middle buttons
    press nothing anywhere. Sent to the X server itself, the same click opens
    the browser's menu."""
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        await v.rfb.pointer(x, y + 200)
        before = await v.rfb.still()
        for py in (10, 30, 50, 70, 84):
            for px in range(20, 1280, 60):
                await v.rfb.pointer(px, py, 1)
                await v.rfb.pointer(px, py, 0)
        await v.rfb.pointer(x, y + 200)
        await asyncio.sleep(1)
        after = await v.rfb.still()
        expect(
            not v.rfb.rows(before, after),
            "clicks over the toolbar changed rows %s" % rows_said(v, before, after),
        )
        got = await v.seen()
        expect(got["downs"] == 0, "the page saw %d presses from over the toolbar" % got["downs"])
        expect(len(v.s.tabs) == 1 and v.page.url == site("/keys") and len(browsers()) == 2, "the tab moved")
        # The right and the middle button, on the page.
        for button in (4, 2, 0x80):
            await v.rfb.click(x, y + 200, button)
        await asyncio.sleep(1)
        after = await v.rfb.still()
        got = await v.seen()
        expect(got["downs"] == 0 and got["menus"] == 0, "the page saw %s" % got)
        expect(not v.rfb.rows(before, after), "a menu opened: rows %s" % rows_said(v, before, after))
        # A drag that leaves the page still ends.
        await v.rfb.pointer(x, y, 1)
        await v.rfb.pointer(x, 40, 1)
        await v.rfb.pointer(x, 40, 0)
        await until(lambda: ups(v, 1), 5, "the release over the toolbar never reached the page")
        expect(v.view.held == 0 and v.view.at[1] == v.view.top, "the pointer is at %s" % (v.view.at,))
        # Past the bridge, the right button opens the browser's own menu.
        await v.rfb.pointer(x, y + 200)
        before = await v.rfb.still()
        direct = await v.straight()
        try:
            await direct.click(x, y + 200, 4)
            await asyncio.sleep(1)
            after = await v.rfb.still()
            rows = v.rfb.rows(before, after)
            expect(
                len(rows) > 50, "the right button sent to the X server opened no menu: %d rows" % len(rows)
            )
        finally:
            await direct.close()


async def ups(v, n):
    return (await v.seen())["ups"] == n


async def t_wall(http, fx):
    """A wall is cleared in the headed browser: the page is loaded there once, the
    person's click answers it, and the session goes back headless with its
    cookies and storage, on a blank tab, loading nothing. Nothing is left."""
    jar = browser.jar_path("other.test")
    with contextlib.suppress(OSError):
        os.remove(jar)
    was = browsers()
    wall = site("/wall", "other.test")
    with Outcomes() as lines:
        # Local storage and a cookie from before, to be carried there and back.
        sid = (await opened(http, site("/stored", "other.test")))["id"]
        await asyncio.sleep(0.3)
        b = await act(http, "navigate", sid, url=wall)
        expect(b["status"] == 403, "the wall answered %s" % b["status"])
        s = session_of(sid)
        person = Person((await ask(http, sid))["link"])
        try:
            loads = await wall_cleared(http, fx, s, person)
        finally:
            await person.close()
        b = await state(http, sid)
        expect(b["state"] == "completed", "the handoff is %s" % b["state"])
        # Back, headless, on a blank tab, with no load.
        expect(s.headed is None and s.context.browser is headless(), "the session is not headless")
        expect(b["url"] == "about:blank" and b["tabs"] == 1, "the session is on %s" % b["url"])
        expect(len(fx.hits("/wall", "other.test")) == loads, "the way back loaded the page")
        notes = " ".join(b["notes"])
        expect("in the headless browser again" in notes, "no note of the move: %s" % b["notes"])
        expect(notes.count(wall) == 2, "the notes do not name the page: %s" % b["notes"])
        names = {c["name"]: c["value"] for c in await s.context.cookies()}
        want = {"seen": "before-the-handoff", "cf_clearance": CLEARANCE, "sid": "the-person"}
        expect(names == want, "the cookies that came back: %s" % names)
        expect(
            not x_servers() and browsers() == was,
            "left behind: X %s, browsers %s" % (x_servers(), browsers()),
        )
        # The agent goes on from where the person finished, past the wall.
        await asyncio.sleep(0.3)
        b = await act(http, "navigate", sid, url=wall)
        expect(
            b["status"] == 200 and b["title"] == "Welcome",
            "after the handoff: %s %s" % (b["status"], b["title"]),
        )
        kept = await s.current.evaluate("localStorage.getItem('kept')")
        expect(kept == "in-local-storage", "local storage after the way back: %r" % kept)
    with open(jar, encoding="utf-8") as f:
        kept_names = {c["name"] for c in json.load(f)["cookies"]}
    expect(kept_names == {"cf_clearance"}, "the site's jar holds %s" % kept_names)
    line = {"site": "other.test", "caller": "agent"}
    want_lines = [
        {**line, "via": "session", "result": "passed"},
        {**line, "via": "session", "result": "walled", "status": "403"},
        {**line, "via": "handoff", "result": "walled", "status": "403"},  # the one load on the way in
        {**line, "via": "handoff", "result": "handed", "status": "200"},
        {**line, "via": "session", "result": "passed"},
    ]
    harness.expect_outcomes(lines.lines, want_lines)
    expect(
        "other.test" not in pacing.pacer.held and not pacing.pacer.cooling_left("other.test"),
        "a cleared wall left the site held or resting",
    )


async def wall_cleared(http, fx, s, person):
    """The person's part of t_wall: the claim, which moves the session and loads the wall
    once, the click that answers it, and Hand back. Returns the wall's loads so far."""
    wall = site("/wall", "other.test")
    loads = len(fx.hits("/wall", "other.test"))
    st, text = await person.post("/claim", {"token": person.token})
    expect(st == 200, "the claim answered %s: %s" % (st, text))
    h = handoff.handoffs[person.id]
    expect(h.site == "other.test", "the handoff holds no wall: %s" % h.site)
    now = len(fx.hits("/wall", "other.test"))
    expect(now == loads + 1, "the way in loaded the page %d times" % (now - loads))
    expect(s.current.url == wall, "the headed tab is on %s" % s.current.url)
    names = {c["name"]: c["value"] for c in await s.context.cookies()}
    expect(names == {"seen": "before-the-handoff"}, "the cookies in the headed browser: %s" % names)
    kept = await s.current.evaluate("localStorage.getItem('kept')")
    expect(kept == "in-local-storage", "local storage in the headed browser: %r" % kept)
    # The agent is locked out while the person holds it.
    st, body = await call(http, "/session/snapshot", {"id": s.id})
    expect(st == 409 and body.get("code") == "HANDOFF_LIVE", "an action answered %s %s" % (st, body))
    rfb = Rfb(Socket(await person.ws()))
    await rfb.connect()
    box = await s.current.locator("#verify").bounding_box()
    await rfb.click(round(box["x"] + 100), round(box["y"] + 30) + view_of(person).top)
    await until(lambda: titled(s, "Welcome"), 15, "the click never cleared the wall")
    loads = len(fx.hits("/wall", "other.test"))
    await rfb.close()
    st, text = await person.post("/done")
    expect(st == 200, "done answered %s: %s" % (st, text))
    return loads


async def titled(s, title):
    page = s.current
    if page is None or page.is_closed():
        return False
    with contextlib.suppress(Exception):
        return await page.title() == title
    return False


async def t_fingerprint(http, fx):
    """A page reads the same machine in the headed browser as in the headless one:
    WebGL refused in the same words, the five system colours the same, and the
    rest of what a page asks. The window is one pixel shorter."""
    sid = (await opened(http, site("/reading")))["id"]
    s = session_of(sid)
    headless = await s.current.evaluate(READING)
    async with held_on(http, sid) as v:
        expect(v.page.url == site("/reading"), "the headed tab is on %s" % v.page.url)
        headed = await v.page.evaluate(READING)
    for kind in ("webgl", "webgl2"):
        expect(
            headless[kind] == "none: " + REFUSAL,
            "headless, a page asking for %s got %r" % (kind, headless[kind]),
        )
        expect(
            headed[kind] == "none: " + REFUSAL, "headed, a page asking for %s got %r" % (kind, headed[kind])
        )
    expect(len(set(headless["colours"].values())) >= 3, "the colours read: %s" % headless["colours"])
    expect(
        headed["colours"] == headless["colours"],
        "headed %s, headless %s" % (headed["colours"], headless["colours"]),
    )
    differ = {k: (headless[k], headed[k]) for k in headless if headless[k] != headed[k]}
    expect(
        differ == {"outer": ([1280, 806], [1280, 805])},
        "what a page reads differently in the headed browser: %s" % differ,
    )
    options = browser.headed_options(":1", 1080)
    expect(options["block_webgl"] is True and options["headless"] is False, "the headed launch: %s" % options)
    expect(
        options.get("canvas_noise") is False,
        "the headed launch's canvas_noise: %s" % options.get("canvas_noise"),
    )
    expect(options["proxy"] == {"server": "socks5://127.0.0.1:1080"}, "the headed launch's proxy")
    same = {
        k: v
        for k, v in options.items()
        if k not in ("headless", "virtual_display", "proxy", "firefox_user_prefs")
    }
    base = browser.launch_options()
    expect(
        same == {k: v for k, v in base.items() if k not in ("headless", "firefox_user_prefs")},
        "other options",
    )
    added = {k: v for k, v in options["firefox_user_prefs"].items() if base["firefox_user_prefs"].get(k) != v}
    want = {
        **browser.HEADED_COLOURS,
        **browser.HEADED_WINDOWS,
        **browser.HEADED_PROTOCOLS,
        **browser.HEADED_ISOLATION,
    }
    expect(added == want, "the prefs added: %s" % added)
    with_cookie = browser.headed_options(":1", 1080, "/some/Xauthority")
    expect(with_cookie["env"] == {**os.environ, "XAUTHORITY": "/some/Xauthority"}, "the headed launch's env")


@contextlib.asynccontextmanager
async def held_on(http, sid, token="agent-token", own=False):
    """held(), for a session that is already open."""
    told = await ask(http, sid, token)
    person = Person(told["link"])
    # The person is on a device of their own. In the test every request comes
    # from 127.0.0.1, and a browse session's link is refused to its asker.
    if not own:
        handoff.handoffs[person.id].asker = ipaddress.ip_address("192.0.2.7")
    rfb = None
    try:
        st, text = await person.post("/claim", {"token": person.token})
        expect(st == 200, "the claim answered %s: %s" % (st, text))
        rfb = Rfb(Socket(await person.ws()))
        await rfb.connect()
        yield Held(sid, person, handoff.handoffs[person.id], rfb)
    finally:
        if rfb is not None:
            await rfb.close()
        await person.close()


async def t_new_window(http, fx):
    """A window the browser opens for itself, which no chord through the view can open,
    still loads only through the session's Guard: a page it allows, and nothing
    of the private network."""
    inner = INNER
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        await v.rfb.click(x, y)
        before = await v.rfb.still()
        # Through the view the chord does nothing.
        await v.rfb.chord("Control+n")
        await asyncio.sleep(1.5)
        after = await v.rfb.still()
        expect(
            not v.rfb.rows(before, after, (x, y)),
            "Control+n through the view changed the screen: rows %s" % rows_said(v, before, after),
        )
        direct = await v.straight()
        try:
            await direct.pointer(x, y)
            await direct.chord("Control+n")
            await asyncio.sleep(3)
            opened_frame = await v.rfb.still()
            expect(
                len(v.rfb.rows(before, opened_frame)) > 100,
                "Control+n sent to the X server opened no window: %s" % rows_said(v, before, opened_frame),
            )
            expect(len(v.s.tabs) == 1, "the new window is a tab of the session's")
            # The new window's address bar has the focus.
            refused = v.s.refused
            await direct.text("http://inside.test:%d/private\n" % inner.port)
            await asyncio.sleep(3)
            expect(not inner.seen, "the private network saw %s" % inner.seen)
            expect(v.s.refused > refused, "the Guard refused nothing from the new window")
            hits = len(fx.hits("/next"))
            await direct.chord("Control+l")
            await direct.text("http://site.test:%d/next\n" % fx.port)
            await until(
                lambda: len(fx.hits("/next")) > hits, 10, "the new window loaded nothing through the Guard"
            )
            expect(v.page.url == site("/keys") and len(v.s.tabs) == 1, "the session's tab moved")
        finally:
            await direct.close()
        await v.done()
    expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))


async def t_upload(http, fx):
    """A file input opens no chooser: in the session's tab, where its listener refuses
    one, and in a window of the browser's own, where only the image's policy does."""
    async with held(http, "/upload") as v:
        x, y = await v.at("#file")
        await v.rfb.pointer(x, y)
        before = await v.rfb.still()
        await v.rfb.click(x, y)
        await until(lambda: fx.hits("/clicked"), 10, "the click never reached the file input")
        await asyncio.sleep(2)
        after = await v.rfb.still()
        rows = v.rfb.rows(before, after, (x, y))
        expect(
            len(rows) < 100, "a chooser opened over the session's tab: rows %s" % rows_said(v, before, after)
        )
        expect(
            any("asked for a file" in n for n in v.s.notes),
            "the session noted no file request: %s" % v.s.notes,
        )
        # A window of the browser's own is in no context of Playwright's, so no listener covers it.
        direct = await v.straight()
        try:
            await direct.pointer(x, y)
            await direct.chord("Control+n")
            await asyncio.sleep(3)
            hits = len(fx.hits("/upload"))
            await direct.text("http://site.test:%d/upload\n" % fx.port)
            await until(lambda: len(fx.hits("/upload")) > hits, 10, "the new window never loaded the page")
            await asyncio.sleep(1.5)
            before = await v.rfb.still()
            clicks = len(fx.hits("/clicked"))
            await direct.click(x, y)
            await until(
                lambda: len(fx.hits("/clicked")) > clicks,
                10,
                "the click never reached the new window's input",
            )
            await asyncio.sleep(2)
            after = await v.rfb.still()
            rows = v.rfb.rows(before, after, (x, y))
            expect(
                len(rows) < 100,
                "a chooser opened in the browser's own window: rows %s" % rows_said(v, before, after),
            )
        finally:
            await direct.close()


async def t_popup(http, fx):
    """A window a page opens with a size and a place of its own is a whole one at the
    screen's corner, so its toolbar is where the view takes every toolbar to be."""
    async with held(http, "/opener") as v:
        x, y = await v.at("#open")
        await v.rfb.click(x, y)
        await until(lambda: len(v.s.tabs) == 2, 10, "the popup never opened")
        await asyncio.sleep(1)
        popup = v.s.current
        place = await popup.evaluate(
            "() => [window.screenX, window.screenY, window.outerWidth, window.outerHeight,"
            " window.mozInnerScreenY]"
        )
        expect(place == [0, 0, 1280, 805, v.view.top], "the popup is at %s" % place)
        moved = await popup.evaluate(
            "() => { window.moveTo(300, 200); window.resizeTo(500, 400); return new Promise(r =>"
            " setTimeout(() => r([window.screenX, window.screenY, window.outerWidth]), 500)); }"
        )
        expect(moved == [0, 0, 1280], "a script moved its window to %s" % moved)
        # Keys go to the popup, the tab on top.
        fx_x, fx_y = await v.at("#field")
        await v.rfb.click(fx_x, fx_y)
        await v.rfb.text("on top")
        await until(lambda: value_is(v, "on top"), 10, "typing did not reach the popup")


async def t_secret(http, fx):
    """A password typed through the view is masked in what the agent reads after."""
    async with held(http, "/login") as v:
        x, y = await v.at("#field")
        await v.rfb.click(x, y)
        await v.rfb.text("hunter2 Tr0ub4dor")
        await until(lambda: value_is(v, "hunter2 Tr0ub4dor"), 10, "the field never held the password")
        await v.rfb.chord("Enter")
        await until(lambda: titled(v.s, "Next"), 10, "Enter never sent the form")
        expect("hunter2" in v.page.url, "the form did not send the password in the address: %s" % v.page.url)
        await v.done()
        b = await state(http, v.sid)
        text = json.dumps(b)
        expect(b["state"] == "completed", "the handoff is %s" % b["state"])
        expect(
            "hunter2" not in text and "Tr0ub4dor" not in text, "the password is in the reply: %s" % text[:400]
        )
        expect("[secret]" in text, "nothing is masked in the reply: %s" % text[:400])


async def t_form_in_clear(http, fx):
    """A person's click that would send a form from an https page to an http address: nothing
    is sent, the person is told, and the page goes on answering. Firefox's own
    question stopped the page, so every click after it was dropped and the
    handoff ended as failed."""
    async with harness.https_site(fx) as secure:
        sid = (await opened(http, secure + "/to-http"))["id"]
        async with held_on(http, sid) as v:
            await v.rfb.click(*await v.at("#send"))
            await until(lambda: any("unencrypted" in n for n in v.s.notes), 10, "no note for the agent")
            await v.rfb.frame()
            expect(any("was not sent" in n for n in v.rfb.wire.notes), "the person saw %s" % v.rfb.wire.notes)
            expect(not fx.hits("/in-clear"), "the form was sent")
            expect(v.page.url == secure + "/to-http", "the page went: %s" % v.page.url)
            expect(await titled(v.s, "To http"), "the page stopped answering")
            await v.done()
        b = await state(http, sid)
        expect(b["state"] == "completed", "the handoff: %s" % b)


async def t_isolated(http, fx):
    """A person can click and type in another site's frame on a page that asks to be
    isolated, as a bot wall's challenge does, and a password typed there is
    masked. The headless browser cannot read that frame, so there the sweep
    still fails: the first half says so, and that the page is isolated at all."""
    sid = (await opened(http, site("/isolated")))["id"]
    s = session_of(sid)
    isolated = await s.current.evaluate("window.crossOriginIsolated")
    expect(isolated is True, "headless, the page is not isolated, so this tests nothing")
    try:
        await handoff.sweep(s)
    except handoff_sweep.Unread:
        pass
    else:
        raise Fail("headless, the frame was read: HEADED_ISOLATION may no longer be needed")
    async with held_on(http, sid) as v:
        await handoff.sweep(v.s)
        frame = next((f for f in v.page.frames if f.url == site("/framed", "other.test")), None)
        expect(frame is not None, "the frames are %s" % [f.url for f in v.page.frames])
        x, y = await v.at("#frame")
        box = await v.page.locator("#frame").bounding_box()
        # The field is at the frame's top left, and at() gives the frame's middle.
        await v.rfb.click(round(x - box["width"] / 2) + 60, round(y - box["height"] / 2) + 30)
        await v.rfb.text("hunter2 Tr0ub4dor")
        await v.rfb.chord("Enter")
        await until(lambda: titled(v.s, "Next"), 10, "the click or the typing never reached the frame")
        expect("hunter2" in v.page.url, "the form did not send the password: %s" % v.page.url)
        expect(v.view.dropped == 0, "%d inputs were dropped" % v.view.dropped)
        await v.done()
        b = await state(http, v.sid)
        text = json.dumps(b)
        expect(b["state"] == "completed", "the handoff is %s" % text[:400])
        expect("hunter2" not in text and "Tr0ub4dor" not in text, "the password is in: %s" % text[:400])
    await walled_again(http, s)


async def walled_again(http, s):
    """After a session's first handoff the sweep runs before each reply. It cannot read a
    wall that isolates itself, so the agent is told what the page is and what it
    can still do, and a second handoff of the page opens."""
    sid, wall = s.id, site("/isolated-wall")
    st, b = await call(http, "/session/navigate", {"id": sid, "url": wall})
    said = b.get("error", "")
    expect(st == 409 and b.get("code") == "UNSWEPT", "the wall answered %s %s" % (st, b))
    expect("reads as a bot wall" in said and "a handoff with view vnc" in said, "its reason: %s" % said)
    b = await act(http, "navigate", sid, url=site("/reading"))
    expect(b["title"] == "Reading", "navigating away: %s" % b)
    # A handoff of it opens, though the session holds a secret of the agent's and
    # what a person typed, and the link is claimed from the agent's own address.
    s.hide("the-agents-own-secret")
    st, b = await call(http, "/session/navigate", {"id": sid, "url": wall})
    expect(st == 409, "the wall again answered %s" % st)
    # The site's one grace is gone, so nothing holds it, and a handoff can all the same.
    expect(not pacing.pacer.held_left("site.test", sid), "the second wall got a grace")
    said = b.get("error", "")
    expect("ask for a handoff with view vnc, or" in said, "the second wall's reason: %s" % said)
    try:
        async with held_on(http, sid, own=True) as v:
            expect(v.page.url == wall, "the person was given %s" % v.page.url)
            await v.rfb.frame()
            await v.done()
            b = await state(http, sid)
            expect(b["state"] == "completed", "the second handoff: %s" % json.dumps(b)[:400])
    finally:
        for entries in (pacing.pacer.held, pacing.pacer.cooling, pacing.pacer.graced):
            entries.pop("site.test", None)


async def t_agent_secret(http, fx):
    """While the session holds a secret its agent typed, the screen goes to the person
    only behind a look for it, and stops for good once a tab shows it."""
    watch = handoff.WATCH_S
    async with held(http, "/keys") as v:
        v.s.hide("the-agents-own-secret")
        looks = []
        real = handoff.shows_secret

        async def counted(session, strict, chrome=False):
            looks.append(strict)
            expect(chrome, "the VNC view's look leaves out the browser's window")
            return await real(session, strict, chrome)

        try:
            vnc.handoff.shows_secret = counted
            # The core's own watch stands back, so what stops the screen is the view.
            handoff.WATCH_S = 30
            await asyncio.sleep(watch + 0.2)
            del looks[:]
            await v.rfb.frame()
            expect(looks and all(looks), "a frame went out behind %d looks" % len(looks))
            await v.page.evaluate("document.body.append('the-agents-own-secret')")
            try:
                await asyncio.wait_for(v.rfb.frame(), 10)
            except (EOFError, TimeoutError):
                pass
            else:
                raise Fail("a frame went out with the agent's secret in view")
            expect(v.view.hidden, "the view did not stop the screen")
            await until(lambda: not v.h.live, 15, "the handoff went on")
            expect(v.h.state == "failed" and v.h.error == handoff.SHOWN_REFUSAL, "it ended %s" % v.h.state)
        finally:
            vnc.handoff.shows_secret = real
            handoff.WATCH_S = watch
    expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))


async def t_agent_secret_in_the_window(http, fx):
    """The VNC view shows the browser's own window: a secret the agent typed in a tab's
    address bars the handoff, and one that comes into a tab's title ends it."""
    secret = "the agents own secret"
    sid = (await opened(http, site("/keys")))["id"]
    s = session_of(sid)
    s.hide(secret)
    try:
        # As a form sent by GET leaves it.
        await s.current.evaluate("history.replaceState(null, '', '/keys?k=the+agents+own+secret')")
        b = await ask(http, sid, want=409)
        expect(b.get("code") == "SECRET_SHOWN" and secret not in json.dumps(b), "in the address: %s" % b)
        await s.current.evaluate("history.replaceState(null, '', '/keys')")
        async with held_on(http, sid) as v:
            await v.page.evaluate("t => { document.title = t; }", secret)
            await until(lambda: not v.h.live, 15, "the handoff went on with the secret in a title")
            expect(v.h.state == "failed" and v.h.error == handoff.SHOWN_REFUSAL, "it ended %s" % v.h.state)
    finally:
        await call(http, "/session/close", {"id": sid})
    expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))


async def t_earlier(http, fx):
    """Claimed from the asking agent's own address, the screen goes to the person only
    behind a look for what a person typed before the claim, and stops for good once a
    tab shows it. What was typed after the claim does not stop it."""
    watch = handoff.WATCH_S
    async with held(http, "/keys", own=True) as v:
        expect(v.view.earlier is not None, "the view does not know it was claimed from the asking address")
        # What a sweep read from a password field before the claim.
        handoff_sweep.hide_typed(v.s, "the-persons-earlier-secret")
        v.view.earlier = handoff.Earlier(v.s)
        looks = []
        real = handoff.shows_earlier

        async def counted(session, earlier, strict, chrome=False):
            looks.append(strict)
            expect(chrome, "the VNC view's look leaves out the browser's window")
            return await real(session, earlier, strict, chrome)

        try:
            handoff.shows_earlier = counted
            # The core's own watch stands back, so what stops the screen is the view.
            handoff.WATCH_S = 30
            await asyncio.sleep(watch + 0.2)
            del looks[:]
            await v.rfb.frame()
            expect(looks and all(looks), "a frame went out behind %d looks" % len(looks))
            handoff_sweep.hide_typed(v.s, "read-after-the-claim")
            await v.page.evaluate("document.body.append('read-after-the-claim')")
            await asyncio.wait_for(v.rfb.frame(), 10)
            expect(not v.view.hidden and v.h.state == "open", "what came after the claim stopped the screen")
            await v.page.evaluate("document.body.append('the-persons-earlier-secret')")
            try:
                await asyncio.wait_for(v.rfb.frame(), 10)
            except (EOFError, TimeoutError):
                pass
            else:
                raise Fail("a frame went out with what a person typed before the claim in view")
            expect(v.view.hidden, "the view did not stop the screen")
            await until(lambda: not v.h.live, 15, "the handoff went on")
            expect(
                v.h.state == "failed" and v.h.error == handoff.EARLIER_REFUSAL,
                "it ended %s: %s" % (v.h.state, v.h.error),
            )
        finally:
            handoff.shows_earlier = real
            handoff.WATCH_S = watch
    expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))


async def t_bridge_refusals(http, fx):
    """Cut text is dropped and the view goes on. A message of a kind the view does not
    carry ends the socket, and so does a handshake that asks for anything else."""
    async with held(http, "/keys") as v:
        x, y = await v.at("#field")
        await v.rfb.wire.send(struct.pack(">B3xI", 6, 11) + b"from a clip")
        await v.rfb.click(x, y)
        await v.rfb.chord("Control+v")
        await v.rfb.chord("Shift+Insert")
        await v.rfb.click(x, y, 2)
        await v.rfb.text("ok")

        async def holds():
            return "the field holds %r" % (await v.seen())["value"]

        await until(lambda: value_is(v, "ok"), 10, holds)
        # The QEMU key event, which would carry a key past the allowlist.
        await v.rfb.wire.send(struct.pack(">BBHII", 255, 0, 1, 0x74, 0x14))
        await until(lambda: drained(v.rfb), 10, "the socket stayed open")
        expect(v.h.state == "open", "the handoff ended with the socket: %s" % v.h.state)
        # A new socket takes the view again: the page reloads and goes on.
        again = Rfb(Socket(await v.person.ws()))
        await again.connect()
        await again.text("!")
        await until(lambda: value_is(v, "ok!"), 10, "the second socket's typing never arrived")
        await again.close()
        # A handshake for another version.
        await until(v.view.idle.is_set, 5, "the view kept the closed socket")
        # The bridge closes the socket. A server that took 3.3 would answer it, with
        # the security type it chose.
        third = Socket(await v.person.ws())
        await third.read(12)
        await third.send(b"RFB 003.003\n")
        try:
            got = await third.read(1)
        except EOFError:
            pass
        else:
            raise Fail("a handshake for RFB 3.3 was carried: the server answered %r" % got)


async def t_memory(http, fx):
    """Under 900 MB of headroom the view is refused, before a link is made and again
    when it is claimed."""
    expect(vnc.HEADROOM_MB == 900, "the headroom wanted is %d MB" % vnc.HEADROOM_MB)
    real = vnc.headroom_mb
    free = real()
    used, cache = memory()
    expect(free is not None and 0 < free < 64 * 1024, "the headroom reads as %s MB" % free)
    with open("/sys/fs/cgroup/memory.max", encoding="ascii") as f:
        limit = f.read().strip()
    if limit != "max":
        # The limit less what is held, give or take the file cache that is in use.
        most = int(limit) // (1 << 20) - used
        expect(most - cache - 16 <= free <= most + 16, "headroom %d, limit %s, used %d" % (free, limit, used))
    sid = (await opened(http, site("/keys")))["id"]
    try:
        vnc.headroom_mb = lambda: 899
        b = await ask(http, sid, want=409)
        expect(b.get("code") == "VIEW_REFUSED", "the answer: %s" % b)
        expect(
            "900 MB" in b["error"] and "899" in b["error"] and "`live`" in b["error"], "the answer: %s" % b
        )
        expect(not handoff.live_handoffs(), "a refused view left a handoff")
        vnc.headroom_mb = lambda: 900
        told = await ask(http, sid)
        # The memory went while the link waited.
        vnc.headroom_mb = lambda: 100
        person = Person(told["link"])
        try:
            st, text = await person.post("/claim", {"token": person.token})
            expect(st == 503 and "900 MB" in text, "the claim answered %s: %s" % (st, text))
        finally:
            await person.close()
        b = await state(http, sid)
        expect(b["state"] == "failed" and "900 MB" in b.get("error", ""), "the handoff: %s" % b)
        expect(
            not x_servers() and len(browsers()) == 1, "a refused claim left %s %s" % (x_servers(), browsers())
        )
        s = session_of(sid)
        expect(s.alive() and s.headed is None and s.current.url == site("/keys"), "the session moved")
        # With no way to read it, the view is refused, and says why.
        vnc.headroom_mb = lambda: None
        b = await ask(http, sid, want=409)
        expect(b.get("code") == "VIEW_REFUSED" and "cannot read" in b["error"], "the answer: %s" % b)
    finally:
        vnc.headroom_mb = real


async def t_cap(http, fx):
    """At most HANDOFF_VNC_MAX VNC handoffs at once, an unclaimed one counted."""
    expect(handoff.HANDOFF_VNC_MAX == 1, "HANDOFF_VNC_MAX is %d" % handoff.HANDOFF_VNC_MAX)
    first = (await opened(http, site("/keys")))["id"]
    second = (await opened(http, site("/next")))["id"]
    await ask(http, first)
    b = await ask(http, second, want=409)
    expect(b.get("code") == "VIEW_REFUSED" and "HANDOFF_VNC_MAX" in b["error"], "the answer: %s" % b)
    # The live view is not counted, and is not refused.
    st, b = await call(http, "/session/handoff", {"id": second, "view": "live"})
    expect(st == 200, "the live view answered %s: %s" % (st, b))
    await call(http, "/session/handoff", {"id": second, "cancel": True})
    await call(http, "/session/handoff", {"id": first, "cancel": True})
    await ask(http, second)
    expect(not x_servers(), "an unclaimed handoff started an X server")


async def t_new_link(http, fx):
    """A session's new VNC link ends its own unclaimed one, which does not count against
    HANDOFF_VNC_MAX. Another session's unclaimed link still does."""
    sid = (await opened(http, site("/keys")))["id"]
    other = (await opened(http, site("/next")))["id"]
    try:
        first = await ask(http, sid)
        second = await ask(http, sid)
        expect(first["link"] != second["link"], "the same link twice")
        b = await ask(http, other, want=409)
        expect(b.get("code") == "VIEW_REFUSED", "another session's link was not counted: %s" % b)
    finally:
        for s in (sid, other):
            await call(http, "/session/close", {"id": s})
    expect(not x_servers(), "an unclaimed handoff started an X server")


async def t_session_closes(http, fx):
    """A session closed under the person takes the X server and the headed browser with it."""
    async with held(http, "/keys") as v:
        expect(len(x_servers()) == 1 and len(browsers()) == 2, "not open: %s %s" % (x_servers(), browsers()))
        st, b = await call(http, "/session/close", {"id": v.sid})
        expect(st == 200, "close answered %s: %s" % (st, b))
        expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))
        expect(v.h.state == "cancelled", "the handoff is %s" % v.h.state)
        await until(lambda: drained(v.rfb), 10, "the person's socket stayed open")
    expect(not handoff.any_live(), "a handoff is live")


async def drained(rfb):
    """Whether the socket has closed, read to its end."""
    try:
        await asyncio.wait_for(rfb.wire.read(1 << 30), 0.5)
    except EOFError:
        return True
    except TimeoutError:
        return False
    return False


async def t_browse(http, fx):
    """A browse-only token's person works under the same rule in the headed browser: the
    session's handlers moved with it."""
    async with held(http, "/keys", token="scout-token") as v:
        expect(v.s.mode == "browse", "the session's mode is %s" % v.s.mode)
        refused = v.s.refused
        await v.page.evaluate("fetch('/keys', {method: 'POST', body: 'x=1'}).catch(() => 0)")
        await until(lambda: v.s.refused > refused, 5, "a POST from the headed tab was not refused")
        posts = [m for _, m, _, p in fx.seen if m == "POST" and p == "/keys"]
        expect(not posts, "the site saw the POST")


async def t_page(http, fx):
    """The page itself, vnc.html with noVNC, in a browser: it claims the link, shows the
    X screen under the door's Content-Security-Policy with nothing refused, carries
    a click and typing, and hands back."""
    sid = (await opened(http, site("/keys")))["id"]
    s = session_of(sid)
    told = await ask(http, sid, reason="A field to type into")
    # The person's browser: a Camoufox of its own, launched as the service's is,
    # straight to the door. In the service's own browser Playwright's calls to the
    # page stalled now and then, as handoff_door_test.live_page says. It takes
    # memory a person's device would hold: under emulation, which doubles a
    # browser's, run this with MEMORY=4g, or the view may find less free than
    # vnc.HEADROOM_MB. CI runs natively with 3 GB.
    people = contextlib.AsyncExitStack()
    person = await people.enter_async_context(AsyncCamoufox(**browser.launch_options()))
    if not isinstance(person, Browser):  # a persistent context, which it is not asked for
        raise Fail("Camoufox gave a %s, where a browser was wanted" % type(person).__name__)
    context = await person.new_context(ignore_https_errors=True)
    try:
        page = await context.new_page()
        said: list[str] = []
        page.on("console", lambda m: said.append("%s: %s" % (m.type, m.text)))
        page.on("pageerror", lambda e: said.append("error: %s" % e))
        # The page's requests that failed or were refused, by path: a stall that
        # never reaches the claim says where it stopped.
        asked: list[str] = []
        page.on("requestfailed", lambda r: asked.append("failed %s: %s" % (urlsplit(r.url).path, r.failure)))

        def on_response(r):
            if r.status >= 400:
                asked.append("%d %s" % (r.status, urlsplit(r.url).path))

        page.on("response", on_response)
        await page.goto(told["link"])
        try:
            await page.wait_for_function("!document.getElementById('hand-back').disabled", timeout=60000)
        except Exception as exc:
            h_now = handoff.live_for(s)
            if h_now is not None and h_now.state == "open" and await link_lost(page):
                raise LinkLost("the view opened, and the page's link died; it said %s" % said[-4:]) from None
            raise Fail(
                "the view did not open in 60 s: the handoff is %s; the page said %s; its requests %s; %s"
                % (h_now.state if h_now else "gone", said[-8:], asked[-8:] or "all answered", exc)
            ) from None
        expect(page.url == told["link"].split("#")[0], "the address still holds the token: %s" % page.url)
        h: Any = handoff.live_for(s)
        expect(h is not None and h.state == "open" and s.headed is not None, "the handoff is not open")
        await page_driven(page, s, h.view, said)
        await page_told(page, s, h.view)
        # The splash has gone, and the header carries the agent's reason, which
        # the page read from /about before its claim.
        shown = await page.evaluate(
            "() => ({loading: document.body.classList.contains('loading'),"
            " splash: document.getElementById('splash').classList.contains('on'),"
            " why: document.getElementById('why-text').textContent})"
        )
        expect(not shown["loading"] and not shown["splash"], "the splash still shows: %s" % shown)
        expect(shown["why"] == "A field to type into", "the header's reason: %s" % shown)
        await page.click("#hand-back")
        await page.wait_for_function("document.body.classList.contains('ended')", timeout=30000)
        title = await page.locator("#end-title").text_content()
        expect(title == "Handed back", "the page says %r" % title)
        page_clean(said)
    finally:
        await context.close()
        await people.aclose()
    b = await state(http, sid)
    expect(b["state"] == "completed", "the handoff is %s" % b["state"])
    expect(not x_servers() and len(browsers()) == 1, "left behind: %s %s" % (x_servers(), browsers()))


async def page_driven(page, s, view, said):
    """A click and typing in the person's page, which noVNC sends and the view carries
    to the session's tab, and a chord, which the view drops."""
    canvas = page.locator("#screen canvas")
    await canvas.wait_for(timeout=10000)
    await asyncio.sleep(2)
    box = await canvas.bounding_box()
    scale = box["width"] / vnc.SCREEN[0]
    expect(abs(box["height"] / vnc.SCREEN[1] - scale) < 0.01, "the screen is drawn out of shape: %s" % box)
    target = await s.current.locator("#field").bounding_box()
    x = box["x"] + (target["x"] + target["width"] / 2) * scale
    y = box["y"] + (target["y"] + target["height"] / 2 + view.top) * scale
    await page.mouse.click(x, y)
    await asyncio.sleep(0.5)
    await page.keyboard.type("Through noVNC, 1!")
    try:
        await until(
            lambda: field_is(s, "Through noVNC, 1!"), 15, "typing in the page never reached the field"
        )
    except Fail as exc:
        raise Fail(
            "%s: the session's page saw %s; the view carried %d keys and %d pointer events and "
            "dropped %d; the canvas is at %s; the person's page said %s"
            % (exc, await s.current.evaluate(SEEN), view.keys, view.pointers, view.dropped, box, said[-6:])
        ) from None
    # A chord in the page: dropped by the service, whatever noVNC makes of it.
    await page.keyboard.press("Control+l")
    await page.keyboard.press("F6")
    await page.keyboard.type("x")
    await until(lambda: field_is(s, "Through noVNC, 1!x"), 15, "a key after a chord left the field")
    got = await s.current.evaluate(SEEN)
    expect(got["downs"] == 1 and got["untrusted"] == 0, "the page saw %s" % got)
    if os.environ.get("DUMP"):
        await page.screenshot(path=os.path.join(os.environ["DUMP"], "page.png"))


async def page_told(page, s, view):
    """A click the view drops, since the sweep before it failed: the person's page says so,
    and noVNC, which shares the socket, goes on carrying input."""
    real, dropped = view.sweep, view.dropped
    canvas = page.locator("#screen canvas")

    async def unread():
        raise handoff_sweep.Unread("the test's sweep could not read the page")

    view.sweep = unread
    try:
        await canvas.click()
        await until(lambda: view.dropped > dropped, 10, "the click was not dropped")
        said = page.locator("#toast.on")
        await said.wait_for(timeout=5000)
        text = await said.text_content()
        expect(text.startswith("That click was not passed to the page"), "the page says %r" % text)
    finally:
        view.sweep = real
    downs = (await s.current.evaluate(SEEN))["downs"]
    await canvas.click()

    async def carried():
        return (await s.current.evaluate(SEEN))["downs"] == downs + 1

    await until(carried, 10, "no click reached the page after the note")


async def field_is(s, want):
    page = s.current
    if page is None or page.is_closed():
        return False
    return (await page.evaluate(SEEN))["value"] == want


async def t_measure(http, fx):
    """What a VNC handoff adds to the container, printed: memory less the file cache,
    and processes and threads."""
    sid = (await opened(http, site("/wall")))["id"]
    await asyncio.sleep(5)
    before, before_pids, free = memory(), pids(), vnc.headroom_mb()
    async with held_on(http, sid) as v:
        await v.rfb.still()
        await asyncio.sleep(8)
        during, during_pids = memory(), pids()
        headed = len(v.view.headed.running())
        await v.done()
    await asyncio.sleep(5)
    after, after_pids = memory(), pids()
    print(
        "      a VNC handoff: memory %d MiB (cache %d) before, %d (cache %d) open, %d (cache %d) after; "
        "it adds %d MiB and %d pids, %d of them the headed browser's processes; headroom before %s MB"
        % (*before, *during, *after, during[0] - before[0], during_pids - before_pids, headed, free),
        flush=True,
    )
    print("      pids %d before, %d open, %d after" % (before_pids, during_pids, after_pids), flush=True)
    expect(during[0] - before[0] < 1600, "a VNC handoff added %d MiB" % (during[0] - before[0]))
    expect(after[0] - before[0] < 250, "%d MiB is left after it" % (after[0] - before[0]))


INNER: Any = None


async def main():
    global INNER
    fx, inner = Fixture(site_handler), Fixture(inside_handler)
    for f in (fx, inner):
        await f.start()
    harness.SITE_PORT, harness.INSIDE_PORT = fx.port, inner.port
    INNER = inner
    # The service makes the handoff port's certificate as it starts (main.py).
    tls.handoff_tls_files()
    tests = [
        ("the key allowlist", t_keys_table),
        ("the pointer filter", t_pointer_table),
        ("the RFB stream", t_stream),
        ("the page's files", t_static),
    ]
    if VNC:
        tests += [
            ("one X server and one headed browser, and nothing left", t_x_server),
            ("a click and typing", t_click_type),
            ("chords are dropped", t_chords),
            ("copy, cut and paste are the session's own", t_clipboard),
            ("what the person types is masked", t_typed),
            ("a closing sweep that fails", t_unswept),
            ("the pointer over the toolbar, and the other buttons", t_pointer),
            ("a wall cleared in the headed browser, and the way back", t_wall),
            ("WebGL and the colours match headless", t_fingerprint),
            ("a Control+N window loads only through the Guard", t_new_window),
            ("a file input opens no chooser", t_upload),
            ("a sized popup is a whole window", t_popup),
            ("a typed password comes back as [secret]", t_secret),
            ("a form on an https page that sends to http", t_form_in_clear),
            ("another site's frame on an isolated page", t_isolated),
            ("no screen with an agent's secret in view", t_agent_secret),
            ("an agent's secret in a tab's address or title", t_agent_secret_in_the_window),
            ("an agent's own view and what a person typed before it", t_earlier),
            ("cut text is dropped, and an unknown message ends the socket", t_bridge_refusals),
            ("refused under 900 MB of headroom", t_memory),
            ("the cap", t_cap),
            ("a new link of the session's own", t_new_link),
            ("the cap, with two requests at once", t_cap_race),
            ("the teardown fits a handoff's end", t_teardown),
            ("a move stopped half way closes the old context", t_move_stopped),
            ("a move stopped as it takes its context ends at once", t_move_stopped_adopting),
            ("a mailto link draws no dialog", t_protocols),
            ("a session closed under the person", t_session_closes),
            ("browse mode moves with the session", t_browse),
            ("the page, with noVNC, under the door's policy", t_page),
            ("what a VNC handoff adds", t_measure),
        ]
    else:
        tests += [("HANDOFF_VNC off answers for the view", t_view_off)]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")
        handoff_port.refused.clear()
        pacing.pacer.cooling.clear()
        pacing.pacer.held.clear()
        await handoff_port.door.down()
        # A test that failed half way leaves nothing for the next to trip on.
        for pid in x_servers():
            with contextlib.suppress(OSError):
                os.kill(pid, 9)

    return await harness.run(
        tests, session_port.session_app(), fx, during=[session_port.reap], after_each=cleanup
    )


if __name__ == "__main__":
    harness.main(main)
