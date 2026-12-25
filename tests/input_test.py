"""Tests for how an agent's click and typing reach a page (service/rynocrawl/actions.py):
where in its target a click lands, and the rhythm of typed keys. Run inside the image
against the fixture site on 127.0.0.1.

Playwright alone clicks the exact centre of a target, and holds every key of a
string for one time with the next pressed the moment it lets go. A page reads
both from its own events, so these tests read them the same way.

Never against a real site: tests/harness.py says how the tests are kept off
them, and tests/run.sh runs this file:

    tests/run.sh . tests/input_test.py
"""

import hashlib
import json
import os
import re
import statistics
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fail, Fixture, expect, site


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


harness.load_service(
    {
        "DATA_DIR": "/tmp/input-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s" % sha("agent-token"),
        "SESSION_SOURCES": "127.0.0.1/32",
        "SITE_GAP_MIN_MS": "0",
        "SITE_GAP_MAX_MS": "10",
        "GLOBAL_PER_MINUTE": "1000",
        "GLOBAL_PER_HOUR": "100000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "200",
    }
)

from aiohttp import web

from rynocrawl import actions, base, browser, session_port

# Each target records where each click on it landed, against its first box at that
# moment, and #cover records any click that reached it. The keys record when each
# went down and came up. Camoufox runs a test's script in a world that shares the
# document and none of the page's variables, so what the page learns goes into #out.
PAGE = """<title>Input</title>
<p><button id='big' style='width:200px;height:40px'>Big</button>
<button id='small' style='width:60px;height:24px'>Small</button></p>
<div style='position:relative;width:200px;height:40px'>
<button id='covered' style='width:200px;height:40px'>Covered</button>
<div id='cover' style='position:absolute;left:60px;top:0;width:80px;height:40px;background:#c33'></div>
</div>
<div style='position:relative;width:200px;height:40px'>
<button id='edge' style='width:200px;height:40px'>Edge</button>
<div id='edgecover' style='position:absolute;left:60.5px;top:0;width:80px;height:40px;background:#c33'></div>
</div>
<div style='width:130px'>Some words, then
<a id='wrapped' href='#'>a link that wraps onto its next line</a> and more.</div>
<div id='host'></div>
<iframe id='frame' style='transform:scale(0.77);transform-origin:0 0;width:300px;height:80px;border:0'
 srcdoc="<button id='framed' style='width:200px;height:40px'>Framed</button><script>
document.getElementById('framed').addEventListener('click', function (ev) {
  var r = this.getClientRects()[0];
  parent.o.clicks.push({id: 'framed', x: ev.clientX - r.left, y: ev.clientY - r.top, w: r.width, h: r.height,
                        trusted: ev.isTrusted, rects: 1});
  parent.save(); });</script>"></iframe>
<p><input id='words' aria-label='Words' style='width:300px'></p>
<p><textarea id='notes' aria-label='Notes'></textarea></p>
<pre id='out'>{}</pre>
<div style='height:2400px'></div>
<button id='far' style='width:120px;height:30px'>Far</button>
<script>
var o = {clicks: [], doubles: [], covered: 0, keys: [], stray: 0};
function save() { document.getElementById('out').textContent = JSON.stringify(o); }
var shadow = document.getElementById('host').attachShadow({mode: 'open'});
shadow.innerHTML = "<button id='shadowed' style='width:160px;height:36px'>Shadowed</button>";
['big', 'small', 'covered', 'edge', 'wrapped', 'far', 'shadowed'].forEach(function (id) {
  var e = id === 'shadowed' ? shadow.getElementById(id) : document.getElementById(id);
  e.addEventListener('click', function (ev) {
    ev.preventDefault();
    var r = e.getClientRects()[0];
    o.clicks.push({id: id, x: ev.clientX - r.left, y: ev.clientY - r.top, w: r.width, h: r.height,
                   trusted: ev.isTrusted, rects: e.getClientRects().length});
    save(); });
  e.addEventListener('dblclick', function () { o.doubles.push(id); save(); }); });
['cover', 'edgecover'].forEach(function (id) {
  document.getElementById(id).addEventListener('click', function () { o.covered++; save(); }); });
// A click that reaches the page's own body or the frame's box from outside it.
document.addEventListener('click', function (ev) {
  if (ev.target === document.body || ev.target.id === 'frame') { o.stray++; save(); } });
['words', 'notes'].forEach(function (id) {
  var e = document.getElementById(id);
  ['keydown', 'keyup'].forEach(function (kind) {
    e.addEventListener(kind, function (ev) {
      o.keys.push([id, kind === 'keydown' ? 'd' : 'u', ev.key, performance.now(), ev.shiftKey]); save(); });
  }); });
</script>"""


async def handler(fx, request):
    return web.Response(text="<!doctype html><html><body>%s</body></html>" % PAGE, content_type="text/html")


def ref(snapshot, role, name):
    m = re.search(r'%s "%s"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]' % (role, re.escape(name)), snapshot or "")
    if m is None:
        raise Fail("no %s %r in the snapshot:\n%s" % (role, name, snapshot))
    return m.group(1)


async def call(http, path, body=None):
    headers = {"Authorization": "Bearer agent-token"}
    async with http.post(harness.API + path, json=body, headers=headers) as r:
        return r.status, await r.json()


class Agent:
    def __init__(self, http, reply):
        self.http, self.id, self.snapshot = http, reply["id"], reply["snapshot"]
        self.page: Any = browser.sessions[self.id].current  # the tab, a Playwright page

    async def act(self, name, **body):
        st, b = await call(self.http, "/session/" + name, {"id": self.id, **body})
        expect(st == 200, "%s answered %s: %s" % (name, st, json.dumps(b)[:600]))
        self.snapshot = b.get("snapshot") or self.snapshot
        return b

    async def click(self, role, name, **body):
        return await self.act("click", ref=ref(self.snapshot, role, name), **body)

    async def out(self):
        return json.loads(await self.page.evaluate("document.getElementById('out').textContent"))


async def agent(http):
    st, b = await call(http, "/session/open", {"url": site("/input")})
    expect(st == 200, "open answered %s: %s" % (st, b))
    return Agent(http, b)


def inside(c, xs=(0.0, 1.0), ys=(0.0, 1.0)):
    """Whether click c landed within the fractions xs and ys of its target's box, give or
    take the pixel the browser rounds an event's point to."""
    return (
        xs[0] * c["w"] - 1 <= c["x"] <= xs[1] * c["w"] + 1
        and ys[0] * c["h"] - 1 <= c["y"] <= ys[1] * c["h"] + 1
    )


async def t_rhythm(http, fx):
    """key_rhythm() on its own: a time for every key, a varied one, inside the budget."""
    prose = "the quick brown fox jumps over the lazy dog, then naps. "
    for text in ("a", "ok", "hello", prose[:20], prose, (prose * 4)[:200]):
        for _ in range(300):
            keys = actions.key_rhythm(text)
            expect(len(keys) == len(text), "%d times for %d keys" % (len(keys), len(text)))
            expect(all(h > 0 and g >= 0 for h, g in keys), "a key held for no time, or a gap below 0")
            expect(keys[-1][1] == 0, "a gap after the last key: %s" % (keys[-1],))
            total = sum(h + g for h, g in keys)
            expect(
                total <= len(text) * actions.KEY_PACE_S + 1e-9,
                "%d keys took %.3f s, over the %.3f s budget"
                % (len(text), total, len(text) * actions.KEY_PACE_S),
            )
    holds = [statistics.stdev(h for h, _ in actions.key_rhythm(prose)) for _ in range(200)]
    expect(min(holds) > 0.004, "one string's holds barely varied: stdev %.1f ms" % (1000 * min(holds)))
    after: dict[str, list[float]] = {"letter": [], "space": []}
    for _ in range(300):
        for ch, (h, g) in zip(prose[:-1], actions.key_rhythm(prose)[:-1], strict=True):
            after["space" if ch == " " else "letter"].append(h + g)
    letter, space = statistics.median(after["letter"]), statistics.median(after["space"])
    expect(
        space > 1.2 * letter,
        "the step after a space (%.0f ms) against a letter's (%.0f ms)" % (1000 * space, 1000 * letter),
    )
    steps = after["letter"] + after["space"]
    paused = sum(1 for s in steps if s > 0.2) / len(steps)
    expect(0.01 < paused < 0.1, "%.1f%% of steps over 200 ms" % (100 * paused))


async def t_clicks(http, fx):
    """A click lands inside its target, near the middle, at a point of its own each time."""
    a = await agent(http)
    try:
        for _ in range(8):
            await a.click("button", "Big")
            await a.click("button", "Small")
            await a.click("button", "Shadowed")
        o = await a.out()
    finally:
        await call(http, "/session/close", {"id": a.id})
    clicks = o["clicks"]
    expect(len(clicks) == 24 and all(c["trusted"] for c in clicks), "the clicks: %s" % clicks)
    for c in clicks:
        expect(inside(c, actions.AIM_X, actions.AIM_Y), "a click outside the middle of its target: %s" % c)
    for name in ("big", "small", "shadowed"):
        points = {(c["x"], c["y"]) for c in clicks if c["id"] == name}
        expect(
            len(points) >= 5, "8 clicks on %s landed on %d points: %s" % (name, len(points), sorted(points))
        )
    big = [c for c in clicks if c["id"] == "big"]
    expect(
        sum(1 for c in big if (c["x"], c["y"]) == (c["w"] / 2, c["h"] / 2)) <= 1,
        "the big button's clicks kept to its centre: %s" % big,
    )


async def t_covered(http, fx):
    """A click goes where the target is its own, past something laid over its middle."""
    a = await agent(http)
    try:
        for _ in range(5):
            await a.click("button", "Covered")
        o = await a.out()
    finally:
        await call(http, "/session/close", {"id": a.id})
    expect(o["covered"] == 0, "%d clicks reached the cover" % o["covered"])
    clicks = [c for c in o["clicks"] if c["id"] == "covered"]
    expect(len(clicks) == 5, "the covered button took %d of 5 clicks" % len(clicks))
    for c in clicks:
        expect(not 61 <= c["x"] <= 139, "a click landed under the cover: %s" % c)


async def t_whole_pixel(http, fx):
    """A point is hit-tested at the whole pixel Firefox's mouse will click. #edgecover ends
    half way through a pixel. A point just past its edge is clear of it, and the pixel
    it floors to is not, so aim() must pass it over."""
    a = await agent(http)
    try:
        edge = a.page.locator("#edge")
        left, cover_right, width = await a.page.evaluate(
            "[document.getElementById('edge').getClientRects()[0].left,"
            " document.getElementById('edgecover').getBoundingClientRect().right,"
            " document.getElementById('edge').getClientRects()[0].width]"
        )
        expect(cover_right % 1 == 0.5, "the cover's right edge is at %s, not mid-pixel" % cover_right)
        past = (cover_right + 0.2 - left) / width  # clear as a point, covered as a pixel
        clear = (cover_right + 2.2 - left) / width
        got_past = await edge.evaluate(actions.AIM_JS, [[past, 0.5]])
        got_clear = await edge.evaluate(actions.AIM_JS, [[clear, 0.5]])
    finally:
        await call(http, "/session/close", {"id": a.id})
    expect(got_past is None, "a point whose pixel is under the cover was taken: %s" % got_past)
    expect(got_clear is not None and got_clear["x"] % 1 == 0.5, "a clear pixel's offset: %s" % got_clear)


async def t_wrapped_and_far(http, fx):
    """A wrapped link is clicked on its first line, a target below the fold after Playwright
    scrolls to it, and a double click is still one on the target."""
    a = await agent(http)
    try:
        for _ in range(4):
            await a.click("link", "a link that wraps onto its next line")
        await a.click("button", "Big", double=True)
        for _ in range(3):
            await a.click("button", "Framed")
        await a.click("button", "Far")
        o = await a.out()
    finally:
        await call(http, "/session/close", {"id": a.id})
    wrapped = [c for c in o["clicks"] if c["id"] == "wrapped"]
    expect(len(wrapped) == 4, "the link took %d of 4 clicks" % len(wrapped))
    for c in wrapped:
        expect(c["rects"] >= 2, "the link did not wrap: %s" % c)
        expect(inside(c), "a click on the link off its first line: %s" % c)
    expect(o["doubles"] == ["big"], "the double click: %s" % o["doubles"])
    # A frame scaled in its page, as a CAPTCHA's often is: Playwright's own centre.
    framed = [c for c in o["clicks"] if c["id"] == "framed"]
    expect(len(framed) == 3 and all(inside(c) for c in framed), "the scaled frame's button: %s" % framed)
    expect(o["stray"] == 0, "%d clicks landed on the page around the targets" % o["stray"])
    far = [c for c in o["clicks"] if c["id"] == "far"]
    expect(len(far) == 1 and inside(far[0], actions.AIM_X, actions.AIM_Y), "the far button: %s" % far)


def rhythm(keys, field):
    """The keys typed into field, each as (key, down, up). Delete, the field's clearing, is left
    out, and so is the Shift pressed about a capital or a shifted mark."""
    out, down = [], {}
    for where, kind, key, t, _shift in keys:
        if where != field or key in ("Delete", "Shift"):
            continue
        if kind == "d":
            down[key] = t
        elif key in down:
            out.append((key, down.pop(key), t))
    out.sort(key=lambda k: k[1])
    return out


async def t_typing(http, fx):
    """Typed keys are held and spaced each for a time of their own, and type what was sent.
    The harness takes the pace out of typing (base.PACE_SCALE); this puts it back."""
    text = "Hello there, General Kenobi! 42 apples & café for 3."
    note = "first line\nsecond line"
    a = await agent(http)
    base.PACE_SCALE = 1.0
    try:
        await a.act("type", ref=ref(a.snapshot, "textbox", "Words"), text=text)
        await a.act("type", ref=ref(a.snapshot, "textbox", "Notes"), text=note)
        words = await a.page.evaluate("document.getElementById('words').value")
        notes = await a.page.evaluate("document.getElementById('notes').value")
        o = await a.out()
    finally:
        base.PACE_SCALE = 0.0
        await call(http, "/session/close", {"id": a.id})
    expect(words == text, "the field holds %r" % words)
    expect(notes == note, "the textarea holds %r" % notes)
    keys = rhythm(o["keys"], "words")
    # é has no key on the keyboard and goes in as text, with no key events.
    expect(
        len(keys) == len(text) - 1,
        "%d key presses for %d characters: %s" % (len(keys), len(text), [k[0] for k in keys]),
    )
    holds = [up - down for _, down, up in keys]
    steps = [keys[i + 1][1] - keys[i][1] for i in range(len(keys) - 1)]
    gaps = [keys[i + 1][1] - keys[i][2] for i in range(len(keys) - 1)]
    print(
        "      holds %.0f to %.0f ms (stdev %.1f); steps %.0f to %.0f ms (stdev %.1f); gaps from %.0f ms"
        % (
            min(holds),
            max(holds),
            statistics.stdev(holds),
            min(steps),
            max(steps),
            statistics.stdev(steps),
            min(gaps),
        ),
        flush=True,
    )
    capitals = [k for k in o["keys"] if k[0] == "words" and k[1] == "d" and k[2] in "HGK!&"]
    expect(
        len(capitals) == 5 and all(k[4] for k in capitals),
        "a capital or shifted mark went down without Shift: %s" % capitals,
    )
    expect(statistics.stdev(holds) > 4, "the holds barely varied: %s" % holds)
    expect(statistics.stdev(steps) > 8, "the steps barely varied: %s" % steps)
    expect(
        sum(1 for g in gaps if g >= 3) >= 0.9 * len(gaps),
        "keys pressed the moment the last let go: %s" % gaps,
    )


async def main():
    fx = Fixture(handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("the rhythm of typed keys", t_rhythm),
        ("a click lands inside its target, at a point of its own", t_clicks),
        ("a click goes past a cover over its target", t_covered),
        ("a point is tested at the whole pixel clicked", t_whole_pixel),
        ("a wrapped link, a double click, a scaled frame, and a target below the fold", t_wrapped_and_far),
        ("typed keys, held and spaced as a person's", t_typing),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")

    return await harness.run(tests, session_port.session_app(), fx, after_each=cleanup)


harness.main(main)
