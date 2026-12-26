"""Tests for the handoff's live view (service/rynocrawl/live.py), run inside the
image against the fixture site on 127.0.0.1.

The door that claims a link and opens the view's WebSocket is the handoff
port's, which another part of the handoff builds. Door here stands in for it: it
hands each WebSocket to the view as the door does once a request has passed its
checks. Person stands in for live.js, the person's page.

Never against a real site: tests/harness.py says how the tests are kept off
them, and tests/run.sh runs this file:

    tests/run.sh . tests/live_test.py
"""

import asyncio
import base64
import contextlib
import json
import os
import re
import struct
import sys
import time
from html import escape
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fail, Fixture, call, expect, sha, site, until


harness.load_service(
    {
        "DATA_DIR": "/tmp/live-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s scout:browse:%s" % (sha("agent-token"), sha("scout-token")),
        "SESSION_SOURCES": "127.0.0.1/32",
        "SITE_GAP_MIN_MS": "0",
        "SITE_GAP_MAX_MS": "10",
        "GLOBAL_PER_MINUTE": "1000",
        "GLOBAL_PER_HOUR": "100000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "200",
    }
)

from aiohttp import WSMsgType, web

from rynocrawl import actions, browser, handoff, handoff_shown, handoff_sweep, live, session_port


# The cookie the wall sets once its challenge is answered.
CLEARANCE = "answered-by-a-person"


# Every page that a test reads the person's input from counts it, in its own
# script. Camoufox evaluates a test's script in a world of its own, which shares
# the document and none of the page's variables, so the counts are kept on the
# document: seen() reads them.
COUNTERS = (
    "<script>var d = document.documentElement.dataset, keys = [];"
    "d.downs = d.enters = d.spaces = d.submits = 0; d.keys = '[]'; d.at = '';"
    "addEventListener('keydown', function (e) {"
    " keys.push((e.ctrlKey ? 'Control+' : '') + (e.metaKey ? 'Meta+' : '')"
    "  + (e.altKey ? 'Alt+' : '') + e.key); d.keys = JSON.stringify(keys);"
    " if (e.key === 'Enter') d.enters++; if (e.key === ' ') d.spaces++; }, true);"
    "addEventListener('mousedown', function () { d.downs++; }, true);"
    "addEventListener('mousemove', function (e) { d.at = e.clientX + ',' + e.clientY; }, true);</script>"
)


# What the counters hold, as seen() returns them.
SEEN = """() => {
  const d = document.documentElement.dataset;
  return {keys: JSON.parse(d.keys || '[]'), downs: +(d.downs || 0), enters: +(d.enters || 0),
          spaces: +(d.spaces || 0), submits: +(d.submits || 0), at: d.at || ''};
}"""


PAGES = {
    "/keys": "<title>Keys</title><form id='form'><input id='field' aria-label='Field' autocomplete='off' "
    "style='width:400px;height:40px;font-size:20px'></form>"
    "<script>document.getElementById('form').addEventListener('submit', function (e) {"
    " e.preventDefault(); document.documentElement.dataset.submits++; });</script>" + COUNTERS,
    # A search form, whose results page says the search back in its own text.
    "/search": "<title>Search</title><form method='get' action='/results'>"
    "<input id='field' name='q' aria-label='Search' autocomplete='off' "
    "style='width:400px;height:40px;font-size:20px'></form>",
    # An element the page made editable, which holds its text as a field holds a value.
    "/rich": "<title>Rich</title><div id='field' contenteditable='true' aria-label='Rich' "
    "style='width:400px;height:80px;font-size:20px;border:1px solid'></div>",
    # The same, with more of the page's lines after it than a snapshot's masking asks of.
    "/rich-long": "<title>Rich</title><div id='field' contenteditable='true' aria-label='Rich' "
    "style='width:400px;height:80px;font-size:20px;border:1px solid'></div>"
    + "".join("<div><p>filler %d</p><p>more %d</p></div>" % (i, i) for i in range(300)),
    # A code's boxes, one character each: the page moves the focus on after every key.
    "/split": "<title>Split</title>"
    + "".join(
        "<input id='b%d' aria-label='Box %d' maxlength='1' style='width:40px;height:40px' "
        "oninput=\"var n=document.getElementById('b%d'); if(n) n.focus();\">" % (i, i, i + 1)
        for i in range(6)
    ),
    # The same, in focus with the caret at its end once the page has loaded: a
    # key pressed then edits it at once.
    "/again": "<title>Again</title><input id='field' aria-label='Field' "
    "style='width:400px;height:40px;font-size:20px'><script>addEventListener('pageshow', function () {"
    " setTimeout(function () { var f = document.getElementById('field'); f.focus();"
    " f.setSelectionRange(f.value.length, f.value.length);"
    " if (f.value) document.documentElement.dataset.again = '1'; }, 300); });</script>",
    # Pages whose root is named for a ref of another frame's, which is text and no ref.
    "/fake": "<title>Fake</title><input id='field' type='password' aria-label='Field'>"
    "<script>document.body.setAttribute('aria-label', '[ref=f9e1]')</script>",
    "/fake-plain": "<title>Fake</title><input id='field' aria-label='Field' "
    "style='width:400px;height:40px;font-size:20px'>"
    "<script>document.body.setAttribute('aria-label', '[ref=f9e1]')</script>",
    # A field the browser fills again after a reload, which it does not for autocomplete=off.
    "/plain": "<title>Plain</title><input id='field' aria-label='Field' "
    "style='width:400px;height:40px;font-size:20px'>",
    "/anim": "<title>Anim</title><h1 id='n'>0</h1><script>let i = 0; setInterval(function () {"
    " document.getElementById('n').textContent = ++i; }, 50);</script>",
    "/upload": "<title>Upload</title><input id='file' type='file' style='width:300px;height:60px'>"
    "<p id='s'>none</p><script>document.getElementById('file').addEventListener('change', function () {"
    " document.getElementById('s').textContent = 'changed'; });</script>",
    "/form": "<title>Form</title><form method='post' action='/submitted'>"
    "<input name='name' value='x'> <button id='send' type='submit' style='width:200px;height:50px'>Send"
    "</button></form>",
    "/popup": "<title>Popup</title><h1>A popup</h1>",
    # A password field, and a counter that keeps the page changing. A test brings
    # the password into view with REVEAL.
    "/reveal": "<title>Reveal</title><input id='pw' type='password' aria-label='Password'>"
    "<h1 id='n'>0</h1><p id='o' style='font-size:40px'></p><script>let i = 0; setInterval(function () {"
    " document.getElementById('n').textContent = ++i; }, 50);</script>",
}


# A bot wall's challenge: a 403 that a click answers, with a POST under the
# site's own /cdn-cgi/challenge-platform/, which sets cf_clearance and reloads.
WALL = (
    "<title>Just a moment...</title><h1>Checking your browser</h1>"
    "<button id='verify' style='width:240px;height:60px'>Verify you are human</button>"
    "<script>document.getElementById('verify').addEventListener('click', function () {"
    " fetch('/cdn-cgi/challenge-platform/h/g/flow/ov1', {method: 'POST', body: 'answer=1'})"
    "  .then(function (r) { if (r.ok) location.reload(); }); });</script>" + COUNTERS
)


class Site(Fixture):
    def __init__(self, handler):
        super().__init__(handler)
        self.posts = []  # (when, path) of each POST


async def site_handler(fx, request):
    path = request.path

    def html(body, status=200, headers=None):
        return web.Response(
            text="<!doctype html><html><body>%s</body></html>" % body,
            status=status,
            content_type="text/html",
            headers=headers,
        )

    if request.method == "POST":
        fx.posts.append((time.monotonic(), path))
    if path == "/wall":
        if request.cookies.get("cf_clearance") == CLEARANCE:
            return html("<title>Welcome</title><h1>Past the wall</h1>")
        return html(WALL, status=403, headers={"cf-mitigated": "challenge"})
    if path.startswith("/cdn-cgi/challenge-platform/") and request.method == "POST":
        answer = web.Response(text="ok")
        answer.set_cookie("cf_clearance", CLEARANCE, path="/")
        return answer
    if path == "/":
        return html(
            "<title>Home</title><a id='pop' href='%s' target='_blank' "
            "style='display:block;width:300px;height:60px'>Open a popup</a>" % site("/popup", "other.test")
        )
    if path in PAGES:
        return html(PAGES[path])
    if path == "/results":
        said = escape(request.query.get("q", ""))
        return html(
            "<title>Results</title><h1>Results for %s</h1><p id='hit'>One page about %s.</p>"
            "<input id='other' aria-label='Other' style='width:300px;height:40px'>" % (said, said)
        )
    return html("<title>Not found</title>", status=404)


class Door:
    """A stand-in for the handoff port's door: one route that hands its WebSocket to
    the view under test, as the door does once a request has passed its checks."""

    def __init__(self):
        self.view: Any = None  # the view under test
        self.url = ""

    async def start(self):
        app = web.Application()
        app.router.add_get("/ws", self.socket)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        tcp = web.TCPSite(runner, "127.0.0.1", 0)
        await tcp.start()
        self.url = "http://127.0.0.1:%d/ws" % harness.bound_port(tcp)

    async def socket(self, request):
        # The door's own cap, as handoff_port takes it from the view: past live.MSG_MAX,
        # which the view drops itself.
        ws = web.WebSocketResponse(max_msg_size=live.Live.msg_max)
        await ws.prepare(request)
        await self.view.serve(ws)
        # As the handoff does (Handoff.serve): it ends, and once it has, the view tells
        # the page how, over the socket it kept for that.
        if self.view.handed_back and self.view.ended is None:
            await self.view.close("completed")
        if self.view.ended is not None:
            await self.view.tell(self.view.ended)
        return ws


DOOR = Door()


class Person:
    """The person's page, as a test drives it: it keeps what the view sends, and
    acks each frame while ack is set."""

    def __init__(self, ws):
        self.ws = ws
        self.frames = []  # (when, JPEG)
        self.messages = []
        self.ack = True
        self.task = asyncio.create_task(self.read())

    async def read(self):
        async for msg in self.ws:
            if msg.type == WSMsgType.BINARY:
                self.frames.append((time.monotonic(), msg.data))
                if self.ack:
                    await self.send(t="ack")
            elif msg.type == WSMsgType.TEXT:
                self.messages.append(json.loads(msg.data))

    async def send(self, **msg):
        await self.ws.send_str(json.dumps(msg))

    async def key(self, key, **held):
        await self.send(t="key", key=key, **held)

    async def type(self, text):
        for c in text:
            await self.key(c)

    async def click(self, x, y):
        await self.send(t="move", x=x, y=y)
        await self.send(t="down", x=x, y=y, n=1)
        await self.send(t="up", x=x, y=y, n=1)

    def said(self, kind):
        return [m for m in self.messages if m.get("t") == kind]

    def copied(self, n):
        """The text the view sent for the person's clipboard for copy number n, or None
        before its answer. Each number is answered once."""
        got = [m for m in self.said("copied") if m.get("copy") == n]
        expect(len(got) <= 1, "copy %d was answered %d times" % (n, len(got)))
        return got[0]["text"] if got else None

    def shown(self):
        """The address shown above the canvas."""
        return (self.said("where") or [{}])[-1].get("text")


class Sweep:
    """A stand-in for the core's secret sweep. Each run records what the page had
    seen by then, (mousedowns, Enters, spaces), so a test can tell whether it ran
    before an input. With fail set it raises, as a sweep that could not read the
    page would."""

    def __init__(self, s, fail=False):
        self.s = s
        self.fail = fail
        self.seen = []
        self.times = []

    async def __call__(self):
        self.times.append(time.monotonic())
        if self.fail:
            raise RuntimeError("the stand-in sweep could not read the page")
        got = await seen(self.s.current)
        self.seen.append([got["downs"], got["enters"], got["spaces"]])


async def settled(view):
    """Wait until the view has relayed every input it was sent."""
    await asyncio.sleep(0.1)
    await until(lambda: not view.inbox and not view.acting, 10, "the view never relayed its inbox")


async def centre(page, selector):
    box = await page.locator(selector).bounding_box()
    return round(box["x"] + box["width"] / 2), round(box["y"] + box["height"] / 2)


@contextlib.asynccontextmanager
async def handed(http, path, token="agent-token", fail=False):
    """A session opened on path, its live view open and a person connected to it:
    (session, view, person, sweep)."""
    st, b = await call(http, "/session/open", {"url": site(path)}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    s = browser.sessions[b["id"]]
    sweep = Sweep(s, fail)
    view = live.Live(s, sweep)
    DOOR.view = view
    try:
        await view.open()
        async with http.ws_connect(DOOR.url) as ws:
            person = Person(ws)
            try:
                yield s, view, person, sweep
            finally:
                await view.close("completed")
                await asyncio.wait_for(person.task, 10)
    finally:
        await call(http, "/session/close", {"id": s.id}, token)


def jpeg_size(data):
    """(width, height) from a JPEG's frame header."""
    expect(data[:2] == b"\xff\xd8", "a frame is not a JPEG")
    i = 2
    while i + 9 < len(data):
        marker, length = data[i + 1], struct.unpack(">H", data[i + 2 : i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            return width, height
        i += 2 + length
    raise Fail("a frame's JPEG has no frame header")


async def seen(page):
    """What the page's counters hold: its keydowns, mousedowns, Enters, spaces and
    submits, and where its pointer last moved to."""
    return await page.evaluate(SEEN)


async def value(page):
    return await page.evaluate("document.getElementById('field').value")


# -- the stream ---------------------------------------------------------------


async def t_frames(http, fx):
    """Frames arrive at the tab's own size, one at a time: none goes out until the
    last is acked. The tab is streamed where it is, with no reload."""
    async with handed(http, "/anim") as (s, view, person, _):
        loads = len(fx.hits("/anim"))
        person.ack = False
        await until(lambda: person.frames, 5, "no frame came")
        expect(person.said("size")[:1] == [{"t": "size", "w": 1280, "h": 720}], person.messages)
        size = jpeg_size(person.frames[0][1])
        expect(size == (1280, 720), "a frame is %dx%d" % size)
        await asyncio.sleep(1.5)
        expect(len(person.frames) == 1, "%d frames came with the first unacked" % len(person.frames))
        await person.send(t="ack")
        await until(lambda: len(person.frames) == 2, 2, "no frame came after the ack")
        person.ack = True
        await person.send(t="ack")
        began, before = time.monotonic(), len(person.frames)
        await asyncio.sleep(2)
        n = len(person.frames) - before
        rate = n / (time.monotonic() - began)
        expect(n >= 4 and rate <= 1 / live.FRAME_GAP_S + 1, "%d frames in 2 s, %.1f a second" % (n, rate))
        where = person.said("where")
        expect(where and where[-1] == {"t": "where", "text": site(""), "secure": False}, where)
        expect(len(fx.hits("/anim")) == loads, "the view loaded the tab again")
        expect(view.shown is s.current and view.shooter is not None, "the view is not taking screenshots")


async def t_screenshots(http, fx):
    """Screenshots, at most one each FRAME_GAP_S, and none until the last is acked."""
    async with handed(http, "/anim") as (_, view, person, _sweep):
        person.ack = False
        await until(lambda: person.frames, 5, "no screenshot came")
        await asyncio.sleep(1)
        expect(len(person.frames) == 1, "%d screenshots came with the first unacked" % len(person.frames))
        person.ack = True
        await person.send(t="ack")
        before = len(person.frames)
        await asyncio.sleep(2)
        n = len(person.frames) - before
        expect(3 <= n <= 2 / live.FRAME_GAP_S + 1, "%d screenshots in 2 s" % n)
        expect(view.shooter is not None, "the view is not taking screenshots")


async def t_scrolled(http, fx):
    """A scrolled page is sent scrolled. Headless Firefox's screencast drew it as if
    at its top, frame for frame the same, so the person scrolled and saw nothing move."""
    async with handed(http, "/keys") as (s, view, person, _sweep):
        page = s.current
        await page.evaluate(
            "() => { document.body.innerHTML = '<div style=\"height:200px;background:#c00\"></div>'"
            " + '<div style=\"height:3000px;background:linear-gradient(#00c,#0c0)\"></div>'; }"
        )
        await asyncio.sleep(1.5)
        top = person.frames[-1][1]
        await person.send(t="move", x=400, y=300)
        await person.send(t="wheel", dx=0, dy=600)
        await until(lambda: not view.inbox, 5, "the wheel was not relayed")
        await asyncio.sleep(1.5)
        scrolled = await page.evaluate("window.scrollY")
        expect(scrolled > 0, "the wheel did not scroll the page: scrollY %s" % scrolled)
        expect(person.frames[-1][1] != top, "the frame after scrolling %dpx is the one at the top" % scrolled)


async def t_follows_tab(http, fx):
    """A click that opens a tab moves the view to it, and the host shown with it."""
    async with handed(http, "/") as (s, _, person, _sweep):
        await until(lambda: person.frames, 5, "no frame came")
        x, y = await centre(s.current, "#pop")
        await person.click(x, y)
        want = site("", "other.test")
        await until(lambda: person.shown() == want, 10, "the host shown is not %s" % want)
        expect(len(s.tabs) == 2, "%d tabs" % len(s.tabs))
        before = len(person.frames)
        await until(lambda: len(person.frames) > before + 2, 5, "no frames came from the new tab")


# -- relayed input --------------------------------------------------------------


async def t_wall(http, fx):
    """A relayed click answers a bot wall in a browse session, whose challenge POST
    goes through, and the reload that follows loads past it. The sweep ran first."""
    async with handed(http, "/keys", token="scout-token") as (s, _, person, sweep):
        page = s.current
        # Loaded by the test, as an agent's navigate would, past the session's
        # own after_load: what it does with a wall is the Pacer's part.
        await page.goto(site("/wall"))
        expect(await page.title() == "Just a moment...", "the wall did not load")
        await until(lambda: person.frames, 5, "no frame came")
        x, y = await centre(page, "#verify")
        await person.click(x, y)
        await until(_titled(page, "Welcome"), 10, "the wall is still up")
        cookies = {c["name"]: c["value"] for c in await s.context.cookies()}
        expect(cookies.get("cf_clearance") == CLEARANCE, "cookies %s" % cookies)
        answered = [t for t, p in fx.posts if p.startswith("/cdn-cgi/challenge-platform/")]
        expect(len(answered) == 1, "challenge POSTs %s" % fx.posts)
        expect(sweep.seen[:1] == [[0, 0, 0]] and sweep.times[0] < answered[0], "the sweep did not run first")
        before = len(person.frames)
        await until(lambda: len(person.frames) > before + 2, 5, "no frames came after the reload")


def _titled(page, title):
    async def check():
        with contextlib.suppress(Exception):
            return await page.title() == title
        return False

    return check


async def t_typing(http, fx):
    """Keys, Shift held, a paste and the allowed chords reach the field."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.key("Shift")
        await person.key("H")
        await person.key("Shift", up=True)
        await person.type("i there")
        await person.key("Backspace")
        await person.send(t="paste", text=" pasted")
        await settled(view)
        expect(await value(page) == "Hi ther pasted", "the field holds %r" % await value(page))
        await person.key("a", ctrl=True)
        await person.key("x")
        await settled(view)
        expect(await value(page) == "x", "Control+a then x left %r" % await value(page))
        await person.key("a", meta=True)
        await person.key("y")
        await person.key("ArrowLeft")
        await person.key("z")
        await settled(view)
        expect(await value(page) == "zy", "Meta+a, y, ArrowLeft, z left %r" % await value(page))
        logged = (await seen(page))["keys"]
        expect(logged.count("Control+a") == 2 and "Meta+a" not in logged, "the page saw %s" % logged)
        expect(view.dropped == 0, "%d inputs were dropped" % view.dropped)


class Masks:
    """As much of a session as handoff.Typed needs."""

    id = "masks"

    def __init__(self):
        self.secrets = []

    def hide(self, value, typed=False):
        if value not in self.secrets:
            self.secrets.append(value)


def typed_edits():
    """Typed masks a run as it was sent and as the field holds it after its edits."""
    try:
        held = Masks()
        typed = handoff.Typed(held)
        typed.insert("abcdX")
        typed.key("Backspace")
        typed.insert("e")
        typed.key("Home")
        typed.insert("Z")
        typed.key("ArrowRight")
        typed.key("Delete")
        typed.end()
        expect(
            {"abcdX", "abcdXeZ", "Zabcde", "Zacde"} <= set(held.secrets), "the edits masked %s" % held.secrets
        )
        # A short run, and one of spaces, is no mask. A paste is one whole.
        typed.insert("abc")
        typed.end()
        typed.insert("     ")
        typed.end()
        typed.insert("xy")
        typed.paste("pasted")
        typed.key("Tab")
        expect(
            "abc" not in held.secrets and "     " not in held.secrets, "short runs masked: %s" % held.secrets
        )
        expect({"pasted", "xypasted"} <= set(held.secrets), "the paste masked %s" % held.secrets)
        # Shift with a move selects, which ends the run, and the cap stops the typing.
        typed.insert("left")
        typed.key("ArrowLeft", shift=True)
        expect("left" in held.secrets and typed.run == "", "Shift+ArrowLeft left %r" % typed.run)
        expect(typed.room(), "there is no room after %d values" % typed.count)
        typed.count = handoff_sweep.TYPED_MAX
        expect(not typed.room(), "there is room past TYPED_MAX")
    finally:
        handoff.swept.pop(Masks.id, None)


async def t_typed(http, fx):
    """What the person types or pastes is masked for the agent, whatever the field
    is: this one has nothing of a password's about it."""
    typed_edits()
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("zebra crossinh")
        await person.key("Backspace")
        await person.key("g")
        await person.send(t="paste", text="tangerine-77")
        await settled(view)
        expect(await value(page) == "zebra crossingtangerine-77", "the field holds %r" % await value(page))
        # The agent reads the session once the view has closed.
        await view.close("completed")
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        text = json.dumps(b)
        expect(st == 200 and "[secret]" in text, "the snapshot: %s %s" % (st, text[:600]))
        expect("zebra" not in text and "tangerine" not in text, "what was typed is read: %s" % text[:1500])
        expect(not handoff_shown.agent_secrets(s), "what the person typed counts as the agent's own secret")
        # To the agent it is a secret like any other: no copy of it, whole or in part.
        for key in ("Control+a", "Control+c"):
            st, b = await call(http, "/session/press", {"id": s.id, "key": key})
            expect(st == 200, "press %s answered %s: %s" % (key, st, b))
        expect(s.clipboard == "", "the agent copied what the person typed: %r" % s.clipboard)
        expect(any("nothing was copied" in n for n in b["notes"]), "the copy's note: %s" % b["notes"])


async def typed_and_left(http, s, view, person):
    """The person types and pastes into the plain field, and the view closes."""
    page = s.current
    x, y = await centre(page, "#field")
    await person.click(x, y)
    await person.type("zebra crossing")
    await person.send(t="paste", text="tangerine-77")
    await settled(view)
    expect(await value(page) == "zebra crossingtangerine-77", "the field holds %r" % await value(page))
    await view.close("completed")


async def pressed(http, s, *keys):
    """The agent presses keys, and the last reply as text."""
    for key in keys:
        st, b = await call(http, "/session/press", {"id": s.id, "key": key})
        expect(st == 200, "press %s answered %s: %s" % (key, st, b))
    return json.dumps(b)


def unread(text, what):
    for piece in ("zebra", "ebra", "crossing", "tangerine"):
        expect(piece not in text, "%s, the agent reads %r: %s" % (what, piece, text[:1200]))
    expect("[secret]" in text, "%s, nothing is masked: %s" % (what, text[:600]))


async def t_typed_edits(http, fx):
    """The agent cannot read what the person typed by editing the field it is in: the
    field is masked as a field, whatever its value becomes."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        await typed_and_left(http, s, view, person)
        expect(len(s.swept_fields) == 1 and s.swept_fields[0][2], "the field typed into: %s" % s.swept_fields)
        unread(await pressed(http, s, "Backspace"), "with one character deleted")
        expect(await value(page) == "zebra crossingtangerine-7", "Backspace left %r" % await value(page))
        unread(await pressed(http, s, "Home", "Delete"), "with the first one deleted too")
        expect(await value(page) == "ebra crossingtangerine-7", "Delete left %r" % await value(page))
        expect(len(s.swept_fields) == 1, "the field is watched %d times" % len(s.swept_fields))


async def t_typed_rich(http, fx):
    """An element the page made editable is watched as a field is: its text is masked
    whole, on one line or on several, whatever the agent deletes from it."""
    async with handed(http, "/rich") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("zebra crossing")
        await settled(view)
        await view.close("completed")
        text = await page.evaluate("document.getElementById('field').innerText")
        expect(text.strip() == "zebra crossing", "the element holds %r" % text)
        expect(
            len(s.swept_fields) == 1 and s.swept_fields[0][2], "the element typed into: %s" % s.swept_fields
        )
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        unread(json.dumps(b), "as the person left it")
        unread(await pressed(http, s, "Backspace"), "with one character deleted")
        unread(await pressed(http, s, "Home", "Delete", "Delete"), "with two more deleted")
        # Text on lines of its own, under the element's line in a snapshot.
        await page.evaluate(
            "document.getElementById('field').innerHTML = '<p>ab</p><p>zebra cros</p>loose en<b>d</b>'"
        )
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        text = json.dumps(b)
        unread(text, "with its text in elements of its own")
        for piece in ("ab", "loose", "cros"):
            expect(
                piece not in b["snapshot"], "the agent reads %r under the element: %s" % (piece, text[:900])
            )


async def t_typed_rich_long(http, fx):
    """On a page with more lines than the masking asks of, an editable element's text is
    masked as on a short one: its lines are asked first. Its last text is too short for
    a value's mask, and has no line of its own to ask: only the element's own line,
    asked, takes it out."""
    async with handed(http, "/rich-long") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("zebra crossing")
        await settled(view)
        await view.close("completed")
        await page.evaluate(
            "document.getElementById('field').innerHTML = '<p>ab</p><p>zebra cros</p>qx<b>j</b>'"
        )
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        snapshot = b.get("snapshot") or ""
        expect(snapshot.count("filler") == 300, "the page's own lines: %s %s" % (st, json.dumps(b)[:600]))
        for piece in ("ab", "qxj", "cros"):
            expect(
                piece not in snapshot, "the agent reads %r under the element: %s" % (piece, snapshot[:900])
            )


async def t_typed_split(http, fx):
    """A page that moves the focus after every key has each field watched: a code typed
    into one-character boxes is masked box by box."""
    async with handed(http, "/split") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#b0")
        await person.click(x, y)
        await person.type("804213")
        await settled(view)
        await view.close("completed")
        held = await page.evaluate("[0,1,2,3,4,5].map(i => document.getElementById('b' + i).value).join('')")
        expect(held == "804213", "the boxes hold %r" % held)
        expect(len(s.swept_fields) == 6, "%d of the 6 boxes are watched" % len(s.swept_fields))
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        boxes = re.findall(r'textbox "Box \d"[^\n]*', b.get("snapshot") or "")
        expect(len(boxes) == 6, "the boxes in the snapshot: %s %s" % (st, json.dumps(b)[:600]))
        expect(all(box.endswith(": [secret]") for box in boxes), "the boxes read %s" % boxes)


async def boxes(http, s):
    """(what the six boxes hold, their lines in the agent's snapshot)."""
    held = await s.current.evaluate("[0,1,2,3,4,5].map(i => document.getElementById('b' + i).value).join('')")
    st, b = await call(http, "/session/snapshot", {"id": s.id})
    return held, re.findall(r'textbox "Box \d"[^\n]*', b.get("snapshot") or "")


async def t_typed_split_restored(http, fx):
    """One digit in a box of its own is too short for any mask. After a step back or a
    reload the browser puts the digits into new elements, and every filled
    field of a document at an address the person typed on is watched. A field
    at another address is not."""
    async with handed(http, "/split") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#b0")
        await person.click(x, y)
        await person.type("804213")
        await settled(view)
        await view.close("completed")
        expect(s.typed_urls == {site("/split")}, "the addresses typed on: %s" % s.typed_urls)
        # Another address: its filled field is the agent's to read, and is not watched.
        st, b = await call(http, "/session/navigate", {"id": s.id, "url": site("/form")})
        expect(st == 200 and b["title"] == "Form", "navigate answered %s: %s" % (st, b))
        expect(
            re.search(r"textbox[^\n]*: x", b["snapshot"]), "the other page's field reads: %s" % b["snapshot"]
        )
        expect(not s.swept_fields, "a field at another address is watched: %s" % s.swept_fields)
        # Back, where the browser fills the boxes again.
        st, b = await call(http, "/session/back", {"id": s.id})
        expect(st == 200 and b["title"] == "Split", "back answered %s: %s" % (st, json.dumps(b)[:300]))
        held, lines = await boxes(http, s)
        expect(held == "804213", "after the step back the boxes hold %r, so this test shows nothing" % held)
        expect(
            len(lines) == 6 and all(line.endswith(": [secret]") for line in lines),
            "after the step back the boxes read %s" % lines,
        )
        expect(
            all(box.endswith(": [secret]") for box in re.findall(r'textbox "Box \d"[^\n]*', b["snapshot"])),
            "the step back's own reply reads: %s" % b["snapshot"],
        )
        await page.reload()
        held, lines = await boxes(http, s)
        expect(held == "804213", "after the reload the boxes hold %r, so this test shows nothing" % held)
        expect(
            len(lines) == 6 and all(line.endswith(": [secret]") for line in lines),
            "after the reload the boxes read %s" % lines,
        )
        # The same address with a fragment is the same document's.
        await page.goto(site("/split") + "#again")
        held, lines = await boxes(http, s)
        expect(
            all(line.endswith(": [secret]") for line in lines if ": " in line), "with a fragment: %s" % lines
        )


async def agent_field_edited(http, later):
    """The reply after the agent types a secret into /fake's field and deletes one
    character of it, on a tab's first document or on a later one."""
    st, b = await call(http, "/session/open", {"url": site("/" if later else "/fake")})
    expect(st == 200, "open answered %s: %s" % (st, b))
    sid = b["id"]
    try:
        if later:
            st, b = await call(http, "/session/navigate", {"id": sid, "url": site("/fake")})
        expect('"[ref=f9e1]"' in b["snapshot"], "the page's root is not named for a ref: %s" % b["snapshot"])
        m = re.search(r'textbox "Field"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b["snapshot"])
        if m is None:
            raise Fail("no field: %s" % b["snapshot"])
        body = {"id": sid, "ref": m.group(1), "text": AGENT_SECRET, "sites": ["site.test"]}
        st, b = await call(http, "/session/type_secret", body)
        expect(st == 200, "type_secret answered %s: %s" % (st, b))
        st, b = await call(http, "/session/press", {"id": sid, "key": "Backspace"})
        return json.dumps(b)
    finally:
        await call(http, "/session/close", {"id": sid})


async def t_fake_ref(http, fx):
    """A page can write "[ref=f9e1]" into a name. It is text: the main frame's refs
    are read from a line's own attributes, and a watched field stays masked."""
    actions.SECRET_SCHEMES = ("https", "http")  # the fixture site is http
    try:
        for later in (False, True):
            where = "a later document" if later else "the first document"
            text = await agent_field_edited(http, later)
            expect("[secret]" in text, "on %s nothing is masked: %s" % (where, text[:700]))
            expect(
                AGENT_SECRET[:-3] not in text, "on %s the agent's secret is read: %s" % (where, text[:700])
            )
    finally:
        actions.SECRET_SCHEMES = ("https",)
    # A field a person typed into, the same two ways.
    for later in (False, True):
        where = "a later document" if later else "the first document"
        async with handed(http, "/" if later else "/fake-plain") as (s, view, person, _):
            page = s.current
            if later:
                await page.goto(site("/fake-plain"))
                await asyncio.sleep(0.5)
            x, y = await centre(page, "#field")
            await person.click(x, y)
            await person.type("zebracrossing")
            await settled(view)
            await view.close("completed")
            unseen(await pressed(http, s, "Backspace"), "edited on %s" % where)
            expect(await value(page) == "zebracrossin", "Backspace left %r" % await value(page))
    await named_for_a_ref(http)


async def named_for_a_ref(http):
    """A snapshot line whose name spells the ref of a password field is still asked of
    its own element: a secret in a field that shows its text is seen."""
    st, b = await call(http, "/session/open", {"url": site("/fake")})
    s = browser.sessions[b["id"]]
    try:
        page = s.page()
        await page.evaluate(
            "document.body.insertAdjacentHTML('beforeend', '<input id=\"shown\" aria-label=\"Shown\">')"
        )
        snap = await s.snapshot(page)
        dots = re.search(r'textbox "Field"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', snap)
        clear = re.search(r'textbox "Shown"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', snap)
        if dots is None or clear is None:
            raise Fail("the fields: %s" % snap)
        s.hide("topsecret-1")
        line = '- textbox "[ref=%s]" [ref=%s]: topsecret-1' % (dots.group(1), clear.group(1))

        async def said(**how):
            return line

        page.aria_snapshot = said
        try:
            expect(
                await s.snapshot_shows_secret(page), "a secret beside a name that spells a ref is not seen"
            )
        finally:
            del page.aria_snapshot
    finally:
        await call(http, "/session/close", {"id": s.id})


async def t_typed_restored(http, fx):
    """A reload puts what the person typed back into a new document's field. The sweep
    before the agent's next reply finds that field, so editing it reads nothing."""
    async with handed(http, "/plain") as (s, view, person, _):
        page = s.current
        await typed_and_left(http, s, view, person)
        await page.reload()
        expect(
            await value(page) == "zebra crossingtangerine-77",
            "the reload put back %r, so this test shows nothing" % await value(page),
        )
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        unread(json.dumps(b), "after the reload")
        m = re.search(r'textbox "Field"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b.get("snapshot") or "")
        if m is None:
            raise Fail("no field: %s %s" % (st, b))
        st, b = await call(http, "/session/click", {"id": s.id, "ref": m.group(1)})
        expect(st == 200, "click answered %s: %s" % (st, b))
        unread(await pressed(http, s, "Home", "Delete"), "edited after the reload")
        expect(await value(page) == "ebra crossingtangerine-77", "Delete left %r" % await value(page))
        unread(await pressed(http, s, "End", "Backspace"), "edited again")


# Select the characters from the first offset to the second of #hit's text.
SELECT = """([from, to]) => {
  const node = document.getElementById("hit").firstChild, range = document.createRange();
  range.setStart(node, from);
  range.setEnd(node, to < 0 ? node.length + to : to);
  const selection = getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}"""


async def t_typed_cut(http, fx):
    """The agent cannot copy a piece of what the person typed out of the page's text:
    all but the first and last character is no value a mask knows. And whatever
    it pastes goes into a field that is masked as a field."""
    async with handed(http, "/plain") as (s, view, person, _):
        page = s.current
        await typed_and_left(http, s, view, person)
        await page.goto(site("/results") + "?q=zebra%20crossingtangerine-77")
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        unread(json.dumps(b), "on the page that says it back")
        hit = await page.evaluate("document.getElementById('hit').textContent")
        expect(hit == "One page about zebra crossingtangerine-77.", "the page says %r" % hit)
        # From the second character of what was typed to its last but one, and other cuts.
        for cut in ([16, -2], [15, 20], [10, 16], [30, -1], [0, 200]):
            await page.evaluate(SELECT, [cut[0], min(cut[1], len(hit))])
            text = await pressed(http, s, "Control+c")
            expect(s.clipboard == "", "the agent copied %r with the cut %s" % (s.clipboard, cut))
            expect("cuts into" in text, "the copy's note for %s: %s" % (cut, text[-400:]))
        # Beside it, with not one character of it: copied.
        await page.evaluate(SELECT, [0, 15])
        await pressed(http, s, "Control+c")
        expect(s.clipboard == "One page about ", "the text before it was not copied: %r" % s.clipboard)
        # A piece that reached the clipboard all the same is masked where it is pasted.
        s.clipboard = "ebra crossingtangerine-7"
        await page.evaluate("document.getElementById('other').focus()")
        unread(await pressed(http, s, "Control+v"), "pasted into another field")
        got = await page.evaluate("document.getElementById('other').value")
        expect(got == "ebra crossingtangerine-7", "the paste left %r" % got)


def unseen(text, what):
    """The reply text holds nothing of zebracrossing, whole or with its end cut off."""
    expect("crossin" not in text and "zebra" not in text, "%s, the agent reads it: %s" % (what, text[:900]))
    expect("[secret]" in text, "%s, nothing is masked: %s" % (what, text[:600]))


async def loaded_again(page):
    """Whether /again has loaded once more, with its field filled and in focus."""
    # The page is between two documents for a moment, and cannot be asked then.
    with contextlib.suppress(Exception):
        return await page.evaluate(
            "document.activeElement.id === 'field' && document.documentElement.dataset.again === '1'"
        )
    return False


async def t_typed_reloads(http, fx):
    """A page that loads itself again between two of the agent's actions brings a new
    field with what was typed in it. The sweep before the next action finds it,
    so that action's edit reads nothing."""
    async with handed(http, "/again") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        # One run with no space in it, so that no part of it is a value of its own.
        await person.type("zebracrossing")
        await settled(view)
        await view.close("completed")
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        unseen(json.dumps(b), "as the person left it")
        await page.evaluate("setTimeout(function () { location.reload(); }, 0)")
        await asyncio.sleep(0.5)
        await until(lambda: loaded_again(page), 10, "the page did not load again with its field in focus")
        expect(await value(page) == "zebracrossing", "the reload put back %r" % await value(page))
        unseen(await pressed(http, s, "Backspace"), "edited straight after the page's own reload")
        expect(await value(page) == "zebracrossin", "Backspace left %r" % await value(page))


async def shot(http, s):
    st, b = await call(http, "/session/screenshot", {"id": s.id})
    return st, b


async def t_typed_shown(http, fx):
    """What a person typed bars the agent's screenshot and its copy only while it sits
    in clear in a form field. A page that says a search back in its text is the
    agent's to see and to copy from, with the search still masked in what it reads."""
    async with handed(http, "/search") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("zebra crossing")
        await settled(view)
        await view.close("completed")
        # In the field itself, in clear: no screenshot, and no copy.
        st, b = await shot(http, s)
        expect(
            st != 200 and "screenshot" not in b,
            "a screenshot with the search in its field: %s %s" % (st, list(b)),
        )
        expect("zebra" not in json.dumps(b), "the refusal carries the search: %s" % b)
        await pressed(http, s, "Control+a", "Control+c")
        expect(s.clipboard == "", "the agent copied the search out of its field: %r" % s.clipboard)
        # Sent, the results page says it back in its text.
        await pressed(http, s, "Enter")
        await until(_titled(page, "Results"), 10, "the search was not sent")
        st, b = await call(http, "/session/snapshot", {"id": s.id})
        text = json.dumps(b)
        expect(
            "Results for [secret]" in text and "zebra" not in text, "the results, as read: %s" % text[:900]
        )
        st, b = await shot(http, s)
        expect(
            st == 200 and b.get("screenshot"),
            "a screenshot of the results page: %s %s" % (st, json.dumps(b)[:300]),
        )
        # The page's other text is the agent's to copy. The search itself is not.
        await page.evaluate(SELECT, [0, 8])
        await pressed(http, s, "Control+c")
        expect(s.clipboard == "One page", "the agent's copy of other text: %r" % s.clipboard)
        await page.evaluate("getSelection().selectAllChildren(document.getElementById('hit'))")
        await pressed(http, s, "Control+c")
        expect(s.clipboard == "One page", "the agent copied the search with the text: %r" % s.clipboard)
        # A field the agent pastes into is watched, and bars a screenshot while it holds anything.
        await page.evaluate("document.getElementById('other').focus()")
        await pressed(http, s, "Control+v")
        expect(await page.evaluate("document.getElementById('other').value") == s.clipboard, "the paste")
        expect(any(e[2] for e in s.swept_fields), "the field pasted into is not watched: %s" % s.swept_fields)
        st, b = await shot(http, s)
        expect(st != 200 and "screenshot" not in b, "a screenshot with a watched field filled: %s" % st)
        # A secret of the agent's, or of a secret's field, bars a screenshot wherever it shows.
        await page.evaluate("document.getElementById('other').value = ''")
        expect((await shot(http, s))[0] == 200, "with the field empty again")
        s.hide("zebra crossing")
        st, b = await shot(http, s)
        expect(st != 200 and "screenshot" not in b, "a secret in the page's text was photographed: %s" % st)


async def t_typed_short(http, fx):
    """A code too short to mask by value, typed in one run or a box at a time, leaves the
    session no value to look for. Its fields alone bar the agent's screenshot and its
    copy, for as long as they hold anything."""
    for code, each in (("804", False), ("804213", True)):
        async with handed(http, "/split") as (s, view, person, _):
            page = s.current
            for i, digit in enumerate(code):
                if each or i == 0:
                    x, y = await centre(page, "#b%d" % i)
                    await person.click(x, y)
                    await settled(view)
                await person.type(digit)
            await settled(view)
            await view.close("completed")
            held, _ = await boxes(http, s)
            expect(held == code, "the boxes hold %r" % held)
            expect(not s.secrets, "a value is masked, so this test shows nothing: %d" % len(s.secrets))
            st, b = await shot(http, s)
            expect(st == 409 and "screenshot" not in b, "%s was photographed: %s %s" % (code, st, list(b)))
            await page.evaluate("document.getElementById('b0').select()")
            await pressed(http, s, "Control+c")
            expect(s.clipboard == "", "the agent copied a digit: %r" % s.clipboard)
            # Empty, the same fields bar nothing.
            await page.evaluate("document.querySelectorAll('input').forEach(e => { e.value = ''; })")
            st, b = await shot(http, s)
            expect(st == 200 and b.get("screenshot"), "with the boxes empty: %s %s" % (st, list(b)))


async def t_typed_copy(http, fx):
    """What the person typed is no bar to their own copy, which goes to their own
    clipboard, and what they paste is masked as what they type is. A password
    field's value still bars it."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("abcdefgh")
        await person.key("Home")
        await person.key("Shift")
        for _ in range(5):
            await person.key("ArrowRight")
        await person.key("Shift", up=True)
        await person.key("c", ctrl=True, copy=1)
        await until(lambda: person.copied(1) is not None, 5, "copy 1 was not answered")
        expect(person.copied(1) == "abcde", "a copy of part of what was typed sent %r" % person.copied(1))
        expect(s.clipboard == "", "the person's copy went to the session's clipboard: %r" % s.clipboard)
        expect("abcdefgh" in s.typed and "abcdefgh" in s.secrets, "the typing is not masked: %s" % s.secrets)
        # Their device pastes it back as text.
        await person.key("End")
        await person.send(t="paste", text="abcde")
        await settled(view)
        expect(await value(page) == "abcdefghabcde", "the paste left %r" % await value(page))
        expect("abcde" in s.secrets, "the piece pasted is not masked: %s" % s.secrets)
        expect(s.scrub("x abcde y") == "x [secret] y", "the piece reads %r" % s.scrub("x abcde y"))
        # A value a sweep read from a password field bars the copy, typed or not.
        s.hide("abcdefgh")
        expect("abcdefgh" not in s.typed, "a field's secret still counts as typing alone")
        await person.key("a", ctrl=True)
        await person.key("c", ctrl=True, copy=2)
        await until(lambda: person.copied(2) is not None, 5, "copy 2 was not answered")
        expect(person.copied(2) == "", "a secret's field was copied: %r" % person.copied(2))
        await until(
            lambda: any("can be seen on this page" in m["text"] for m in person.said("note")), 5, "no note"
        )


async def t_typed_full(http, fx):
    """Past the most typing that can be masked, no more is passed on, and the person is told."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("ab")
        await settled(view)
        view.typed.count = handoff_sweep.TYPED_MAX
        await person.type("cd")
        await person.send(t="paste", text="pasted")
        await settled(view)
        expect(await value(page) == "ab", "past the cap the field holds %r" % await value(page))
        await until(
            lambda: any("no more typing" in m["text"] for m in person.said("note")), 2, "no note said so"
        )


async def t_clipboard(http, fx):
    """The person's copy and cut go to their own clipboard, answered by number, and
    their device's paste comes as text. Control+c, x and v, and Shift+Delete,
    reach the page as no key, the browser's clipboard is neither read nor
    written, and the session's own clipboard takes no part. The person is told
    what happened, with none of the text in the note."""
    st, b = await call(http, "/session/open", {"url": site("/keys")}, "scout-token")
    expect(st == 200, "open answered %s: %s" % (st, b))
    other: Any = browser.sessions[b["id"]].current
    async with handed(http, "/keys") as (s, view, person, sweep):
        page = s.current
        # Another session's text on the browser's own clipboard, by the real chord.
        await other.evaluate(
            "() => { const f = document.getElementById('field'); f.value = 'from-another-session';"
            " f.focus(); f.select(); }"
        )
        await other.keyboard.press("Control+c")
        x, y = await centre(page, "#field")
        await person.click(x, y)
        # Control+v as a key is the session's paste, and the session's clipboard is empty.
        await person.key("v", ctrl=True)
        await person.key("V", meta=True)
        await settled(view)
        expect(
            await value(page) == "", "Control+v pasted %r from the browser's clipboard" % await value(page)
        )
        await until(lambda: any("clipboard is empty" in m["text"] for m in person.said("note")), 5, "no note")

        await person.type("hello")
        await person.key("a", ctrl=True)
        swept = len(sweep.times)
        await person.key("c", ctrl=True, copy=1)
        await until(lambda: person.copied(1) is not None, 5, "the copy was not answered")
        expect(person.copied(1) == "hello", "the copy sent %r" % person.copied(1))
        expect(len(sweep.times) == swept + 1, "the sweep did not run before the copy")
        await person.key("x", meta=True, copy=2)
        await until(lambda: person.copied(2) is not None, 5, "the cut was not answered")
        expect(person.copied(2) == "hello" and await value(page) == "", "the cut: %r" % await value(page))
        await person.send(t="paste", text="hello")
        await person.send(t="paste", text="hello")
        await settled(view)
        expect(await value(page) == "hellohello", "two pastes left %r" % await value(page))
        # Shift is held in the tab, and Shift+Delete is the browser's cut.
        await person.key("a", ctrl=True)
        await person.key("Shift")
        await person.key("Delete", copy=3)
        await person.key("Shift", up=True)
        await until(lambda: person.copied(3) is not None, 5, "Shift+Delete was not answered")
        expect(person.copied(3) == "hellohello", "Shift+Delete sent %r" % person.copied(3))
        expect(await value(page) == "", "Shift+Delete left %r" % await value(page))
        expect(s.clipboard == "", "the session's clipboard holds %r" % s.clipboard)
        logged = (await seen(page))["keys"]
        # A cut's Delete is a real key, pressed with Shift let go.
        chords = [k for k in logged if k.lower() in ("control+c", "control+x", "control+v")]
        expect(not chords and "Control+a" in logged, "the page saw %s" % logged)
        await until(lambda: len(person.said("note")) >= 3, 5, "the person was not told")
        said = " ".join(m["text"] for m in person.said("note"))
        expect("Copied 5 characters to your own clipboard" in said, "the person was told %r" % said)
        expect("hello" not in said, "a note carries the copied text: %r" % said)
        # None of it reached the browser's clipboard, which still holds the other session's.
        await other.evaluate("() => { const f = document.getElementById('field'); f.value = ''; f.focus(); }")
        await other.keyboard.press("Control+v")
        got = await other.evaluate("document.getElementById('field').value")
        expect(got == "from-another-session", "the browser's clipboard holds %r" % got)


async def t_copy_answers(http, fx):
    """A numbered key that is no copy, and one that is not passed on, are answered
    empty, so the person's page stops waiting on them."""
    async with handed(http, "/keys") as (s, view, person, _):
        x, y = await centre(s.current, "#field")
        await person.click(x, y)
        await person.key("a", ctrl=True, copy=1)
        await person.key("c", alt=True, copy=2)
        await until(lambda: None not in (person.copied(1), person.copied(2)), 5, "1 and 2 were not answered")
        expect(person.copied(1) == person.copied(2) == "", "1 and 2: %r" % person.said("copied"))


async def t_control_insert(http, fx):
    """Control+Insert, the other copy key, copies to the person's own clipboard as
    Control+c does. Insert alone is no copy and is dropped."""
    async with handed(http, "/keys") as (s, view, person, _):
        x, y = await centre(s.current, "#field")
        await person.click(x, y)
        await person.type("again")
        await person.key("a", ctrl=True)
        await person.key("Insert", ctrl=True, copy=1)
        await until(lambda: person.copied(1) is not None, 5, "Control+Insert was not answered")
        expect(person.copied(1) == "again", "Control+Insert sent %r" % person.copied(1))


async def t_frozen_cut(http, fx):
    """A page that stops answering under a Shift+Delete holds the relay for the cut's
    bound and Shift's, and the next key reaches the page. The cut is stopped by
    ACT_S, and Shift going down again after it, which the stop does not cover,
    has a bound of its own."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("hello")
        await person.key("a", ctrl=True)
        await person.key("Shift")
        await settled(view)

        async def never(*args, **kwargs):
            await asyncio.Event().wait()

        bounds, own_copy, down = (live.ACT_S, live.STEP_S), live.clipboard.own_copy, page.keyboard.down
        live.ACT_S = live.STEP_S = 1
        live.clipboard.own_copy = never
        page.keyboard.down = never
        try:
            began = time.monotonic()
            await person.key("Delete", copy=1)
            await settled(view)
            took = time.monotonic() - began
        finally:
            (live.ACT_S, live.STEP_S), live.clipboard.own_copy, page.keyboard.down = bounds, own_copy, down
        expect(took < 5, "the relay was held %.1f s" % took)
        await until(lambda: person.copied(1) is not None, 5, "the stopped cut was not answered")
        expect(person.copied(1) == "", "the stopped cut sent %r" % person.copied(1))
        await person.key("Shift", up=True)
        await person.key("z")
        await settled(view)
        expect(await value(page) == "z", "the next key left %r" % await value(page))


async def t_clipboard_unswept(http, fx):
    """A sweep that fails drops the copy it guards."""
    async with handed(http, "/keys", fail=True) as (s, view, person, _):
        await s.current.evaluate(
            "() => { const f = document.getElementById('field'); f.value = 'unswept';"
            " f.focus(); f.select(); }"
        )
        await person.key("c", ctrl=True, copy=1)
        await until(lambda: person.copied(1) is not None, 5, "the copy was not answered")
        expect(person.copied(1) == "", "a copy went ahead with no sweep: %r" % person.copied(1))
        expect(s.clipboard == "", "a copy went ahead with no sweep: %r" % s.clipboard)


AGENT_SECRET = "vault Pa55 w0rd"


# Bring the password into view, and turn the page red in the same step, so a
# frame made after it is known by its colour.
REVEAL = """() => {
  document.body.style.background = "rgb(255, 0, 0)";
  document.getElementById("o").textContent = document.getElementById("pw").value;
}"""


# The same, with the secret shown in the field itself and spaced out, so that
# what the agent typed appears nowhere on the page as it was typed.
REFORMAT = """() => {
  document.body.style.background = "rgb(255, 0, 0)";
  const field = document.getElementById("pw");
  field.type = "text";
  field.value = field.value.split("").join("-");
}"""


# The colour of the middle of a JPEG's right half, which the browser decodes:
# the image has no decoder of its own.
COLOUR = """async (b64) => {
  const img = new Image();
  img.src = "data:image/jpeg;base64," + b64;
  await img.decode();
  const c = document.createElement("canvas");
  c.width = img.width; c.height = img.height;
  const g = c.getContext("2d");
  g.drawImage(img, 0, 0);
  const d = g.getImageData(Math.floor(img.width * 0.7), Math.floor(img.height * 0.7), 16, 16).data;
  const sum = [0, 0, 0];
  for (let i = 0; i < d.length; i += 4) for (let k = 0; k < 3; k++) sum[k] += d[i + k];
  return sum.map((v) => v / (d.length / 4));
}"""


async def red(scratch, data):
    """Whether a frame was made after REVEAL."""
    r, g, b = await scratch.evaluate(COLOUR, base64.b64encode(data).decode("ascii"))
    return r > 170 and g < 90 and b < 90


async def t_caret(http, fx):
    """The person's page is told where the focused field's caret is, which headless
    Firefox draws in no frame: in the field after what was typed, back at its
    start after Home, and none once a click leaves the field."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        box = await page.locator("#field").bounding_box()
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("abcdefgh")
        await settled(view)
        await until(lambda: "x" in (person.said("caret") or [{}])[-1], 5, "no caret was told")
        typed = person.said("caret")[-1]
        inside = (
            box["x"] < typed["x"] < box["x"] + box["width"]
            and box["y"] <= typed["y"] < box["y"] + box["height"]
        )
        expect(inside, "the caret %s is not in the field %s" % (typed, box))
        expect(typed["h"] > 10 and typed["color"], "the caret's height or colour: %s" % typed)
        expect(
            typed["y"] + typed["h"] <= box["y"] + box["height"],
            "the caret %s runs out of the field %s" % (typed, box),
        )
        await person.key("Home")
        await settled(view)
        await until(
            lambda: person.said("caret")[-1].get("x", 1e9) < typed["x"], 5, "Home did not move the caret"
        )
        home = person.said("caret")[-1]
        expect(
            home["x"] < typed["x"] - 40 and home["x"] < box["x"] + 20,
            "after Home: %s, typed %s" % (home, typed),
        )
        await person.click(600, 400)
        await settled(view)
        await until(
            lambda: "x" not in person.said("caret")[-1], 5, "the caret stayed after the field lost the focus"
        )


async def t_caret_after_moves(http, fx):
    """A click in a field shows its caret when moves follow the click, as a hand on a
    mouse sends them, before any key."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        box = await page.locator("#field").bounding_box()
        x, y = await centre(page, "#field")
        await person.click(x, y)
        for i in range(4):
            await person.send(t="move", x=x + 20 + 10 * i, y=y + 40 + 5 * i)
        await settled(view)
        await until(lambda: "x" in (person.said("caret") or [{}])[-1], 5, "no caret was told after the click")
        at = person.said("caret")[-1]
        expect(box["x"] < at["x"] < box["x"] + 30, "the caret %s is not at the start of %s" % (at, box))


async def t_caret_page_focus(http, fx):
    """A field the page focuses on its own shows its caret, with no input from the person."""
    async with handed(http, "/again") as (_, _view, person, _sweep):
        await until(
            lambda: "x" in (person.said("caret") or [{}])[-1], 5, "no caret was told for the page's own focus"
        )


async def secret_revealed(http, scratch, gate=True, reveal=REVEAL):
    """The frames a person was sent of a page that brought the agent's secret into
    view mid-handoff, as (how many, how many of them were made after it showed),
    and how the view ended."""

    async def none_shown(session, strict, chrome=False):
        return False

    kept = handoff.shows_secret
    if not gate:
        handoff.shows_secret = none_shown
    try:
        async with handed(http, "/reveal") as (s, view, person, _):
            page = s.current
            st, b = await call(http, "/session/snapshot", {"id": s.id})
            m = re.search(r'textbox "Password"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]', b.get("snapshot") or "")
            if m is None:
                raise Fail("no password field: %s %s" % (st, b))
            body = {"id": s.id, "ref": m.group(1), "text": AGENT_SECRET, "sites": ["site.test"]}
            st, b = await call(http, "/session/type_secret", body)
            expect(st == 200, "type_secret answered %s: %s" % (st, b))
            n = len(person.frames)
            await until(lambda: len(person.frames) >= n + 5, 10, "no frames with the secret behind dots")
            await page.evaluate(reveal)
            if gate:
                await until(lambda: person.said("end"), 10, "the view did not end")
            else:
                await asyncio.sleep(1.5)
            await asyncio.sleep(0.5)
            frames = [data for _, data in person.frames]
            expect(await red(scratch, await page.screenshot(type="jpeg")), "the page did not turn red")
            expect(not await red(scratch, frames[0]), "the first frame reads as red")
            after = [await red(scratch, data) for data in frames].count(True)
            return len(frames), after, [m["end"] for m in person.said("end")], view
    finally:
        handoff.shows_secret = kept


async def t_secret_frames(http, fx):
    """A secret the agent typed comes into view mid-handoff: no frame made after it
    showed reaches the person, and the view
    ends as failed. Without the check before each frame, such frames do arrive."""
    actions.SECRET_SCHEMES = ("https", "http")  # the fixture site is http
    shared: Any = browser.holder.browser
    context = await shared.new_context()
    try:
        scratch = await context.new_page()
        sent, after, ends, view = await secret_revealed(http, scratch)
        expect(after == 0, "%d of %d frames show the secret" % (after, sent))
        expect(ends == ["failed"] and view.hidden, "the view ended as %s" % ends)
        # A field that stops showing dots shows the secret, whatever the page made of its value.
        sent, after, ends, view = await secret_revealed(http, scratch, reveal=REFORMAT)
        expect(after == 0, "%d of %d frames show the secret, reformatted in its field" % (after, sent))
        expect(ends == ["failed"] and view.hidden, "with the secret reformatted the view ended as %s" % ends)
        # The test can tell: with the check taken out, frames made after it showed arrive.
        sent, after, _, _ = await secret_revealed(http, scratch, gate=False)
        expect(after > 0, "with no check, none of %d frames shows the secret: the test is blind" % sent)
    finally:
        actions.SECRET_SCHEMES = ("https",)
        await context.close()


async def rate(person, seconds):
    n = len(person.frames)
    await asyncio.sleep(seconds)
    return (len(person.frames) - n) / seconds


async def t_secret_rate(http, fx):
    """A measurement: the frames a second with no secret in the session, and with one
    held, when each frame waits for a look at what the tabs show."""
    async with handed(http, "/anim") as (s, view, person, _):
        await until(lambda: len(person.frames) >= 3, 10, "no frames came")
        free = await rate(person, 4)
        s.hide("a secret the agent typed")
        held = await rate(person, 4)
        print("      measured: %.1f frames/s with no secret, %.1f with one held" % (free, held))
        expect(held >= 2, "%.1f frames a second with a secret held" % held)
        expect(not view.hidden and not person.said("end"), "a secret out of sight ended the view")


async def t_dropped(http, fx):
    """Keys outside the allowlist reach nothing: no tab opens, the address does
    not change, the page sees none of them, and the person is told."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        url = page.url
        x, y = await centre(page, "#field")
        await person.click(x, y)
        dropped = [
            ("t", {"ctrl": True}),
            ("l", {"ctrl": True}),
            ("F12", {}),
            ("w", {"ctrl": True}),
            ("t", {"meta": True}),
            ("d", {"alt": True}),
            ("F5", {}),
            ("PageDown", {}),
            ("Insert", {}),
            ("Enter", {"alt": True}),
        ]
        for key, held in dropped:
            await person.key(key, **held)
        # Control+a while Shift is held would reach the page as Control+Shift+a.
        await person.key("Shift")
        await person.key("a", ctrl=True)
        await person.key("Shift", up=True)
        await settled(view)
        await asyncio.sleep(1)
        expect(view.dropped == len(dropped) + 1, "%d dropped, of %d" % (view.dropped, len(dropped) + 1))
        expect(len(s.context.pages) == 1 and len(s.tabs) == 1, "a tab opened")
        expect(page.url == url, "the tab went to %s" % page.url)
        logged = (await seen(page))["keys"]
        expect(logged == ["Shift"], "the page saw %s" % logged)
        expect(await value(page) == "", "the field holds %r" % await value(page))
        notes = [m["text"] for m in person.said("note")]
        for said in ("Control+t", "Control+l", "F12", "Alt+d", "Meta+t"):
            expect(said + " is not passed to the page." in notes, "no note for %s in %s" % (said, notes))


async def t_malformed(http, fx):
    """Messages that are not what live.js sends are dropped, and the view goes on."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        await person.ws.send_str("not json")
        await person.ws.send_str("[1, 2]")
        await person.ws.send_bytes(b"\x00\x01")
        for bad in (
            {"t": "launch"},
            {"t": "move", "x": "1", "y": 2},
            {"t": "down", "x": float("nan"), "y": 2},
            {"t": "move", "x": True, "y": 2},
            {"t": "key", "key": 5},
            {"t": "key"},
            {"t": "paste", "text": ""},
            {"t": "paste", "text": "x" * (live.PASTE_MAX + 1)},
            {"t": "wheel", "dx": "a"},
        ):
            await person.ws.send_str(json.dumps(bad))
        # A move the view would take, padded past live.MSG_MAX and within the door's cap:
        # only the view's own length check drops it.
        await person.ws.send_str(json.dumps({"t": "move", "x": 1, "y": 2}) + " " * live.MSG_MAX)
        await settled(view)
        expect(view.dropped == 13, "%d dropped, of 13" % view.dropped)
        await until(
            lambda: any("A paste of" in m["text"] for m in person.said("note")), 2, "no note on the paste"
        )
        # A point past the viewport is held to it.
        await person.send(t="move", x=99999, y=-5)
        await settled(view)
        expect(view.pointer == (1279.0, 0.0), "the pointer went to %s" % (view.pointer,))
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("still here")
        await settled(view)
        expect(await value(page) == "still here", "the field holds %r" % await value(page))


async def t_sweep_order(http, fx):
    """The sweep runs before each click, each Enter and each space."""
    async with handed(http, "/keys") as (s, view, person, sweep):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await settled(view)
        await person.click(x + 5, y)
        await person.type("a b")
        await person.key("Enter")
        await settled(view)
        got = await seen(page)
        counts = [got["downs"], got["enters"], got["spaces"], got["submits"]]
        expect(counts == [2, 1, 1, 1], "the page saw %s" % counts)
        expect(
            sweep.seen == [[0, 0, 0], [1, 0, 0], [2, 0, 0], [2, 0, 1]], "the sweep ran when %s" % sweep.seen
        )


async def t_sweep_fails(http, fx):
    """A click or an Enter whose sweep fails is dropped, and the person is told."""
    async with handed(http, "/keys", fail=True) as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.key("Enter")
        await person.key(" ")
        await person.key("q")
        await settled(view)
        got = await seen(page)
        counts = [got["downs"], got["enters"], got["spaces"], got["submits"]]
        expect(counts == [0, 0, 0, 0], "the page saw %s" % counts)
        expect(view.dropped == 3, "%d dropped, of 3" % view.dropped)
        await until(
            lambda: any("click was not passed" in m["text"] for m in person.said("note")),
            2,
            "no note said the click was dropped",
        )


async def t_moves(http, fx):
    """A burst of moves is relayed at most MOVES_PER_S a second, ending where the last one does."""
    async with handed(http, "/keys") as (s, view, person, _):
        began = time.monotonic()
        for i in range(60):
            await person.send(t="move", x=100 + i * 10, y=300)
            await asyncio.sleep(0.005)
        await settled(view)
        spent = time.monotonic() - began
        expect(view.moves <= spent * live.MOVES_PER_S + 1, "%d moves relayed in %.2f s" % (view.moves, spent))
        at = (await seen(s.current))["at"]
        expect(at == "690,300", "the page's pointer is at %r" % at)


async def t_upload(http, fx):
    """A file input the person clicks opens no chooser, and leaves none open: the
    session refuses it, and tells the agent."""
    async with handed(http, "/upload") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#file")
        await person.click(x, y)
        await settled(view)
        await until(lambda: any("asked for a file" in n for n in s.notes), 3, "no note in %s" % s.notes)
        expect(await page.evaluate("document.getElementById('file').files.length") == 0, "a file was set")
        # A chooser the browser had opened would keep the tab from asking for
        # another. The test's own listener sees the next one.
        choosers = []

        def chosen(chooser):
            choosers.append(chooser)

        page.on("filechooser", chosen)
        await person.click(x, y)
        await until(lambda: choosers, 5, "the tab asked for no chooser after the first: one was left open")


async def t_browse(http, fx):
    """A browse session's person cannot post a form: browse mode still applies."""
    async with handed(http, "/form", token="scout-token") as (s, view, person, _):
        x, y = await centre(s.current, "#send")
        await person.click(x, y)
        await settled(view)
        await until(lambda: any("browses only" in n for n in s.notes), 5, "no refusal in %s" % s.notes)
        expect(not [p for _, p in fx.posts if p == "/submitted"], "the form was posted")


# -- the view's life ------------------------------------------------------------


async def t_hand_back(http, fx):
    """Hand back ends serve() once the keys sent before it reached the tab."""
    async with handed(http, "/keys") as (s, view, person, _):
        page = s.current
        x, y = await centre(page, "#field")
        await person.click(x, y)
        await person.type("done")
        await person.send(t="hand-back")
        await until(lambda: person.ws.closed, 10, "the socket stayed open after the hand-back")
        expect(view.handed_back, "the view did not mark the hand-back")
        expect(await value(page) == "done", "the field holds %r" % await value(page))
        expect(view.reader is None and view.idle.is_set(), "serve() did not end")
        # The socket outlived serve() for the end's word, which the page shows.
        ends = [m.get("end") for m in person.said("end")]
        expect(ends == ["completed"], "the page was told the end %s" % ends)


async def t_hand_back_late(http, fx):
    """Input the page never took before a hand-back is dropped, and the agent is told."""
    was = live.DRAIN_S
    live.DRAIN_S = 0  # what is on its way then has no time at all
    try:
        async with handed(http, "/keys") as (s, view, person, sweep):
            real = view.sweep

            async def slow():
                await asyncio.sleep(1.5)
                await real()

            view.sweep = slow
            x, y = await centre(s.current, "#field")
            await person.click(x, y)
            await person.key("Enter")
            await person.send(t="hand-back")
            await until(lambda: person.ws.closed, 15, "the socket stayed open after the hand-back")
            expect(any("may not have reached the page" in n for n in s.notes), "no note: %s" % s.notes)
    finally:
        live.DRAIN_S = was


async def t_close(http, fx):
    """close() stops the input and the screenshots, and turns away a later socket. The
    page is told by tell() alone, once, over the socket close() left open."""
    async with handed(http, "/keys") as (s, view, person, _):
        await until(lambda: person.frames, 5, "no frame came")
        last_input = view.last_input
        await asyncio.sleep(0.5)
        expect(view.last_input == last_input, "acks counted as input")
        await view.close("expired")
        await view.close("expired")
        await until(lambda: person.ws.closed, 5, "the socket stayed open")
        expect(person.said("end") == [{"t": "end", "end": "expired"}], person.messages)
        expect(view.shooter is None, "the screenshots went on after close")
        n = len(person.frames)
        await asyncio.sleep(0.5)
        expect(len(person.frames) == n, "frames came after close")
        async with http.ws_connect(DOOR.url) as late:
            msg = await asyncio.wait_for(late.receive(), 10)
            expect(msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED), "a socket after close got %s" % (msg,))


async def t_second_socket(http, fx):
    """A second socket, from the page loaded again, takes the view from the first."""
    async with handed(http, "/keys") as (s, view, person, _):
        await until(lambda: person.frames, 5, "no frame came")
        async with http.ws_connect(DOOR.url) as ws:
            again = Person(ws)
            await until(lambda: person.ws.closed, 10, "the first socket stayed open")
            await until(lambda: again.frames, 10, "the second socket got no frame")
            x, y = await centre(s.current, "#field")
            await again.click(x, y)
            await again.type("ok")
            await settled(view)
            expect(await value(s.current) == "ok", "the field holds %r" % await value(s.current))
            await view.close("completed")
            await asyncio.wait_for(again.task, 10)


async def t_keys_table(http, fx):
    """relayed_key, the allowlist itself."""
    cases = [
        (("a",), ("type", "a")),
        (("A",), ("type", "A")),
        ((" ",), ("type", " ")),
        (("é",), ("type", "é")),
        (("@", True, False, True), ("type", "@")),  # AltGr on Windows: Control and Alt
        (("∂", False, False, True), ("type", "∂")),  # Option+d on a Mac
        (("d", False, False, True), None),  # Alt+d, the address bar's chord
        (("Enter",), ("press", "Enter")),
        (("Tab",), ("press", "Tab")),
        (("Escape",), ("press", "Escape")),
        (("Home",), ("press", "Home")),
        (("a", True), ("press", "Control+a")),
        (("Z", True), ("press", "Control+z")),
        (("v", False, True), ("press", "Control+v")),
        (("c", True, False, False, True), None),  # Control+Shift+c
        (("t", True), None),
        (("l", True), None),
        (("Tab", True), None),
        (("F12",), None),
        (("F1",), None),
        (("PageUp",), None),
        (("Control",), None),
        (("Unidentified",), None),
        (("\n",), None),
        (("",), None),
        ((None,), None),
        (("ab",), None),
    ]
    for args, want in cases:
        got = live.relayed_key(*args)
        expect(got == want, "relayed_key%s is %s, wanted %s" % (args, got, want))


async def t_static(http, fx):
    """The person's page runs under CSP default-src 'self': it loads its script and
    style from the files Live names, and carries none inline."""
    folder = live.STATIC_DIR
    with open(os.path.join(folder, live.Live.html), encoding="utf-8") as f:
        page = f.read()
    for name in live.Live.assets:
        expect(os.path.isfile(os.path.join(folder, name)), "%s is missing" % name)
        expect('"/static/%s"' % name in page, "the page does not load %s" % name)
    scripts = re.findall(r"<script\b[^>]*>", page)
    expect(scripts and all(" src=" in t for t in scripts), "an inline script: %s" % scripts)
    expect(not re.search(r"\sstyle=|<style\b|\son[a-z]+=", page), "an inline style or handler")
    for name in ("live.js", "handoff.js"):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            code = f.read()
        for unsafe in ("eval(", "new Function", "innerHTML", 'setAttribute("style', ".style."):
            expect(unsafe not in code, "%s uses %s" % (name, unsafe))
        if name == "live.js":
            expect('from "/static/handoff.js"' in code, "live.js does not load the page's shared script")


async def main():
    fx = Site(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    await DOOR.start()
    tests = [
        ("the allowlist", t_keys_table),
        ("the page's files", t_static),
        ("frames, one at a time", t_frames),
        ("screenshots, one at a time", t_screenshots),
        ("a scrolled page is sent scrolled", t_scrolled),
        ("the caret is told, which no frame shows", t_caret),
        ("a click's caret shows with moves after it", t_caret_after_moves),
        ("a field the page focuses shows its caret", t_caret_page_focus),
        ("the view follows a new tab", t_follows_tab),
        ("a relayed click clears a wall", t_wall),
        ("typing reaches a field", t_typing),
        ("what is typed is masked", t_typed),
        ("the agent edits a field the person typed into", t_typed_edits),
        ("typing into an editable element", t_typed_rich),
        ("typing into an editable element on a long page", t_typed_rich_long),
        ("typing a code into one-character boxes", t_typed_split),
        ("the boxes after a step back and a reload", t_typed_split_restored),
        ("a name that spells a ref", t_fake_ref),
        ("a reload restores what was typed", t_typed_restored),
        ("a page that reloads itself between actions", t_typed_reloads),
        ("a copy that cuts into what was typed", t_typed_cut),
        ("what was typed, in a field and in the page's text", t_typed_shown),
        ("a code too short to mask by value", t_typed_short),
        ("the person copies what they typed", t_typed_copy),
        ("typing past the cap is dropped", t_typed_full),
        ("copy and cut go to the person's own clipboard", t_clipboard),
        ("a numbered key that is no copy is answered", t_copy_answers),
        ("Control+Insert copies", t_control_insert),
        ("a page that freezes under a cut holds the relay only for a while", t_frozen_cut),
        ("a failed sweep drops a copy", t_clipboard_unswept),
        ("no frame shows the agent's secret", t_secret_frames),
        ("the frame rate with a secret held", t_secret_rate),
        ("keys outside the allowlist are dropped", t_dropped),
        ("malformed messages are dropped", t_malformed),
        ("the sweep runs before a click, Enter and space", t_sweep_order),
        ("a failed sweep drops what it guards", t_sweep_fails),
        ("moves are coalesced", t_moves),
        ("an upload opens no chooser", t_upload),
        ("browse mode still applies", t_browse),
        ("hand back", t_hand_back),
        ("input still on its way at a hand-back", t_hand_back_late),
        ("close", t_close),
        ("a second socket takes the view", t_second_socket),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")

    return await harness.run(tests, session_port.session_app(), fx, after_each=cleanup)


harness.main(main)
