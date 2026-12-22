"""Tests for a session's own clipboard (service/rynocrawl/clipboard.py), run inside
the image against the fixture site on 127.0.0.1.

Every session is a context in one browser process, whose clipboard is one for
all of them. These tests hold the service to copying, cutting and pasting on
each session's own text, and measure what a page can read of the browser's
clipboard by itself.

The fixture site is http, where a page has no navigator.clipboard at all. A
real site is https. So the browser is launched here with site.test and
other.test named as secure contexts (dom.securecontext.allowlist), which
changes nothing else, and the pages get the clipboard API a real site gets.

Never against a real site: tests/harness.py says how the tests are kept off
them, and tests/run.sh runs this file:

    tests/run.sh . tests/clipboard_test.py
"""

import asyncio
import contextlib
import hashlib
import json
import os
import re
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fail, Fixture, expect, site


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


harness.load_service(
    {
        "DATA_DIR": "/tmp/clipboard-test",
        "SESSION_PORT": "0",
        # Two tokens, as two agents have: each sees only its own sessions.
        "SESSION_CALLERS": "agent:act:%s other:act:%s" % (sha("agent-token"), sha("other-token")),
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

from rynocrawl import actions, browser, session_port

try:
    from rynocrawl import clipboard
except ImportError:  # the code before this change, which "another session" is run against
    clipboard = None  # type: ignore[assignment]

browser.LAUNCH["firefox_user_prefs"]["dom.securecontext.allowlist"] = "site.test,other.test"


SECRET = "s3cret-Horse-battery"


CODE = "424242"


# A page with each kind of thing text is copied from and pasted into, and
# buttons that use the browser's clipboard as a page's own script can. What the
# script learns goes into #out as JSON, with the page's keydowns and clipboard
# events: Camoufox runs a test's script in a world that shares the document and
# none of the page's variables.
CLIP = """<title>Clip</title>
<input id='i' aria-label='Field' value='alpha' style='width:300px'>
<input id='m' type='email' aria-label='Mail' value='me@site.test'>
<input id='n' type='number' aria-label='Count' value='31337'>
<textarea id='t' aria-label='Area'></textarea>
<div id='ce' contenteditable='true' role='textbox' aria-label='Rich'
 style='min-height:30px;width:300px;border:1px solid'>richtext</div>
<p id='p'>plainparagraph</p>
<input id='pw' type='password' aria-label='Password'>
<input id='code' aria-label='Code'>
<input id='user' aria-label='User'>
<button id='w' style='width:120px;height:40px'>Write</button>
<button id='c' style='width:120px;height:40px'>ExecCopy</button>
<button id='r' style='width:120px;height:40px'>Read</button>
<button id='e' style='width:120px;height:40px'>ExecPaste</button>
<pre id='out'>{}</pre>
<script>
var out = {keys: [], events: []};
function put(k, v) {
  if (k) out[k] = v;
  document.getElementById('out').textContent = JSON.stringify(out);
}
function timed(p) { return Promise.race([p, new Promise(function (r) {
  setTimeout(function () { r(null); }, 4000); })]); }
function read(tag) {
  put(tag + 'secure', window.isSecureContext);
  put(tag + 'has', typeof (navigator.clipboard && navigator.clipboard.readText));
  try { timed(navigator.clipboard.readText()).then(
    function (t) { put(tag + 'readText', t === null ? 'no answer' : 'got:' + t); },
    function (e) { put(tag + 'readText', 'refused:' + e.name); }); }
  catch (e) { put(tag + 'readText', 'threw:' + e.name); }
}
function execPaste(tag) {
  var ta = document.getElementById('t'); ta.value = ''; ta.focus();
  put(tag + 'exec', 'no answer');
  try { put(tag + 'exec', 'ret:' + document.execCommand('paste') + ' value:' + ta.value); }
  catch (e) { put(tag + 'exec', 'threw:' + e.name); }
}
addEventListener('keydown', function (e) {
  out.keys.push((e.ctrlKey ? 'Control+' : '') + (e.metaKey ? 'Meta+' : '') + e.key); put(); }, true);
['copy', 'cut', 'paste'].forEach(function (kind) { addEventListener(kind, function (e) {
  out.events.push(kind + ':' + (kind === 'paste' ? e.clipboardData.getData('text/plain') : ''));
  put(); }, true); });
if (location.search.indexOf('read') >= 0) { read('load:'); execPaste('load:'); }
document.getElementById('r').addEventListener('click', function () { read('click:'); });
document.getElementById('e').addEventListener('click', function () { execPaste('click:'); });
document.getElementById('w').addEventListener('click', function () {
  try { navigator.clipboard.writeText(location.hash.slice(1) || 'written-by-page').then(
    function () { put('write', 'ok'); }, function (e) { put('write', 'refused:' + e.name); }); }
  catch (e) { put('write', 'threw:' + e.name); } });
document.getElementById('c').addEventListener('click', function () {
  var i = document.getElementById('i'); i.value = location.hash.slice(1) || 'exec-copied';
  i.focus(); i.select();
  try { put('execCopy', document.execCommand('copy')); } catch (e) { put('execCopy', 'threw:' + e.name); } });
document.getElementById('pw').addEventListener('input', function () {
  if (location.search.indexOf('echo') < 0) return;
  document.getElementById('p').textContent = 'You typed ' + this.value; });
</script>"""


async def handler(fx, request):
    if request.path == "/framed":
        body = "<title>Framed</title><h1>Outer</h1><iframe src='/clip' width='700' height='500'></iframe>"
    else:
        body = CLIP
    return web.Response(text="<!doctype html><html><body>%s</body></html>" % body, content_type="text/html")


def ref(snapshot, role, name):
    m = re.search(r'%s "%s"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]' % (role, re.escape(name)), snapshot or "")
    if m is None:
        raise Fail("no %s %r in the snapshot:\n%s" % (role, name, snapshot))
    return m.group(1)


def text_ref(snapshot, text):
    """The ref of the snapshot line that carries text."""
    m = re.search(r"\[ref=([A-Za-z0-9_-]+)\][^\n]*" + re.escape(text), snapshot or "")
    if m is None:
        raise Fail("no %r in the snapshot:\n%s" % (text, snapshot))
    return m.group(1)


async def call(http, path, body=None, token="agent-token"):
    headers = {"Authorization": "Bearer " + token}
    async with http.post(harness.API + path, json=body, headers=headers) as r:
        return r.status, await r.json()


async def act(http, name, sid, token="agent-token", want=200, **body):
    st, b = await call(http, "/session/" + name, {"id": sid, **body}, token)
    expect(st == want, "%s answered %s, wanted %s: %s" % (name, st, want, json.dumps(b)[:600]))
    return b


class Agent:
    """One token's session on a page, driven through the session API as an agent
    drives it. page is the tab itself, for a test to read and to set a scene on."""

    def __init__(self, http, token, reply):
        self.http, self.token = http, token
        self.id = reply["id"]
        self.snapshot = reply["snapshot"]
        self.s = browser.sessions[self.id]
        self.page: Any = self.s.current  # the tab, a Playwright page

    async def act(self, name, want=200, **body):
        b = await act(self.http, name, self.id, self.token, want, **body)
        if b.get("snapshot"):
            self.snapshot = b["snapshot"]
        return b

    async def press(self, key):
        """Press key, and return the reply's notes."""
        return (await self.act("press", key=key))["notes"]

    async def focus(self, name):
        await self.act("click", ref=ref(self.snapshot, "textbox", name))

    async def select_all(self, name):
        await self.focus(name)
        await self.press("Control+a")

    async def value(self, selector, frame=None):
        where = frame or self.page
        return await where.evaluate(
            "(q) => { const e = document.querySelector(q); return 'value' in e ? e.value : e.textContent; }",
            selector,
        )

    async def out(self):
        return json.loads(await self.page.evaluate("document.getElementById('out').textContent"))


@contextlib.asynccontextmanager
async def agent(http, path="/clip", token="agent-token", host="site.test"):
    st, b = await call(http, "/session/open", {"url": site(path, host)}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    try:
        yield Agent(http, token, b)
    finally:
        await call(http, "/session/close", {"id": b["id"]}, token)


async def poison(a, word):
    """Put word on the browser's own clipboard from session a, as the code before
    this change did for every copy: the real chord, pressed in the tab."""
    await a.page.evaluate(
        "(w) => { const i = document.getElementById('i'); i.value = w; i.focus(); i.select(); }", word
    )
    await a.page.keyboard.press("Control+c")


async def raw_paste(b):
    """What the browser's own clipboard holds, read with the real chord in b's tab."""
    await b.page.evaluate("() => { const t = document.getElementById('t'); t.value = ''; t.focus(); }")
    await b.page.keyboard.press("Control+v")
    return await b.value("#t")


def no_text(notes, *words):
    """No note carries any of words: what a reply says of a copy is a count."""
    for word in words:
        expect(not any(word in n for n in notes), "a note carries the copied text %r: %s" % (word, notes))


# -- the chords ---------------------------------------------------------------


async def t_chords(http, fx):
    """chord(), which decides what never reaches the browser as a key."""
    cases = {
        "Control+c": "copy",
        "Control+C": "copy",
        "Control+KeyC": "copy",
        "Meta+c": "copy",
        "ControlOrMeta+c": "copy",
        "Control+Shift+c": "copy",
        "Control+Insert": "copy",
        "Control+Numpad0": "copy",
        "Control+x": "cut",
        "Meta+X": "cut",
        "Shift+Delete": "cut",
        "Shift+NumpadDecimal": "cut",
        "Control+v": "paste",
        "Control+Shift+v": "paste",
        "Control+Alt+v": "paste",
        "Alt+Control+KeyV": "paste",
        "Meta+v": "paste",
        "Shift+Insert": "paste",
        "Control+Shift+Insert": "paste",
        "Shift+Numpad0": "paste",
        "Control+a": None,
        "Control+z": None,
        "Control+Shift+z": None,
        "c": None,
        "v": None,
        "x": None,
        "Shift+c": None,
        "Alt+v": None,
        "Insert": None,
        "Delete": None,
        "Control+Delete": None,
        "Enter": None,
        "+": None,
        "Control++": None,
        "": None,
    }
    for key, want in cases.items():
        got = clipboard.chord(key)
        expect(got == want, "chord(%r) is %s, wanted %s" % (key, got, want))
    expect(clipboard.chord(None) is None, "chord(None)")


# -- one session never reads another's -----------------------------------------


async def t_another_session(http, fx):
    """What one token's session copies, another token's session does not paste. This
    is the test that fails on the code before the change: there the second
    session's field holds the first one's text."""
    async with agent(http) as a, agent(http, token="other-token") as b:
        await a.page.evaluate("document.getElementById('i').value = 'copied-in-session-a'")
        await a.select_all("Field")
        await a.press("Control+c")
        await b.focus("Area")
        await b.press("Control+v")
        got = await b.value("#t")
        expect(got == "", "session b pasted %r, which session a copied" % got)
        # And the other way about, with cut.
        await b.page.evaluate("document.getElementById('i').value = 'cut-in-session-b'")
        await b.select_all("Field")
        await b.press("Control+x")
        await a.focus("Area")
        await a.press("Control+v")
        got = await a.value("#t")
        expect(got == "copied-in-session-a", "session a pasted %r, wanted its own copy" % got)


# Every key the press action takes that the browser answers with a paste, and a
# few it does not. Measured raw in the image: Control+v, Control+Shift+v,
# Control+KeyV and Shift+Insert paste.
PASTES = (
    "Control+v",
    "Control+V",
    "Control+KeyV",
    "Control+Shift+v",
    "Control+Alt+v",
    "Meta+v",
    "ControlOrMeta+v",
    "Shift+Insert",
    "Control+Shift+Insert",
    "Shift+Numpad0",
)


async def t_browser_clipboard(http, fx):
    """Whatever the browser's own clipboard holds, no key an agent presses pastes it:
    another session's raw copy, a page's writeText, a page's execCommand copy."""
    async with agent(http) as a, agent(http, token="other-token") as b:
        await poison(a, "on-the-browser-clipboard")
        # The scene is real: the browser's clipboard holds it, and a real paste in b reads it.
        expect(await raw_paste(b) == "on-the-browser-clipboard", "the browser's clipboard was not set")
        await b.page.evaluate("document.getElementById('t').value = ''")
        before = len((await b.out())["keys"])  # the real paste above is among them
        await b.focus("Area")
        for key in PASTES:
            notes = await b.press(key)
            got = await b.value("#t")
            expect(got == "", "%s in session b pasted %r from the browser's clipboard" % (key, got))
            expect(any("clipboard is empty" in n for n in notes), "%s: the notes are %s" % (key, notes))
        keys = (await b.out())["keys"][before:]
        seen = [k for k in keys if k.lower() in ("control+v", "insert", "control+insert")]
        expect(not seen, "the page saw a paste chord as keys: %s" % keys)

        # A page's own copy button, both ways a page has.
        for button, word in (("#w", "written-by-a-page"), ("#c", "exec-copied-by-a-page")):
            await a.page.goto(site("/clip#" + word))
            await a.page.locator(button).click()
            await asyncio.sleep(0.5)
            wrote = await a.out()
            expect(
                wrote.get("write") == "ok" or wrote.get("execCopy") is True,
                "a's page wrote nothing: %s" % wrote,
            )
            expect(await raw_paste(b) == word, "the page's write did not reach the browser's clipboard")
            await b.page.evaluate("document.getElementById('t').value = ''")
            await b.focus("Area")
            for key in ("Control+v", "Shift+Insert"):
                await b.press(key)
                got = await b.value("#t")
                expect(got == "", "%s in session b pasted %r, which a's page wrote" % (key, got))
            # Nor does a's own paste read what its page wrote: its clipboard is the service's.
            a.snapshot = (await a.act("snapshot"))["snapshot"]
            await a.focus("Area")
            await a.press("Control+v")
            expect(await a.value("#t") == "", "session a pasted its page's write: %r" % await a.value("#t"))


async def t_context_menu(http, fx):
    """A measurement: the browser's context menu has a Paste of its own, and the keys
    that would open and drive it paste nothing in a headless tab."""
    async with agent(http) as a, agent(http, token="other-token") as b:
        await poison(a, "for-the-context-menu")
        got = {}
        for opener in ("ContextMenu", "Shift+F10"):
            for then in (["p"], *[["ArrowDown"] * n + ["Enter"] for n in range(1, 9)]):
                await b.page.evaluate(
                    "() => { const t = document.getElementById('t'); t.value = ''; t.focus(); }"
                )
                await b.page.keyboard.press(opener)
                await asyncio.sleep(0.2)
                for key in then:
                    await b.page.keyboard.press(key)
                await asyncio.sleep(0.1)
                value = await b.value("#t")
                await b.page.keyboard.press("Escape")
                if "for-the-context-menu" in value:
                    got["%s, %s" % (opener, " ".join(then))] = value
        expect(not got, "the context menu pasted the browser's clipboard: %s" % got)


# -- within one session ---------------------------------------------------------


async def t_within(http, fx):
    """Copy and paste inside one session: from an input to a textarea, to a
    contenteditable and back, with the text never in a reply's notes."""
    async with agent(http) as a:
        await a.select_all("Field")
        notes = await a.press("Control+c")
        expect(any("copied 5 characters" in n for n in notes), "the copy's notes: %s" % notes)
        no_text(notes, "alpha")
        expect(a.s.clipboard == "alpha", "the session holds %r" % a.s.clipboard)
        await a.focus("Area")
        notes = await a.press("Control+v")
        expect(any("pasted 5 characters" in n for n in notes), "the paste's notes: %s" % notes)
        no_text(notes, "alpha")
        expect(await a.value("#t") == "alpha", "the textarea holds %r" % await a.value("#t"))
        await a.press("Control+v")
        expect(await a.value("#t") == "alphaalpha", "a second paste left %r" % await a.value("#t"))
        # A paste replaces what is selected.
        await a.select_all("Rich")
        await a.press("Meta+v")
        expect(await a.value("#ce") == "alpha", "the contenteditable holds %r" % await a.value("#ce"))
        # From a textarea, and from a contenteditable.
        await a.select_all("Area")
        await a.press("Control+Insert")
        expect(a.s.clipboard == "alphaalpha", "from the textarea: %r" % a.s.clipboard)
        await a.page.evaluate("document.getElementById('ce').textContent = 'rich words'")
        await a.select_all("Rich")
        await a.press("Control+c")
        expect(a.s.clipboard == "rich words", "from the contenteditable: %r" % a.s.clipboard)
        await a.select_all("Field")
        await a.press("Shift+Insert")
        expect(await a.value("#i") == "rich words", "the input holds %r" % await a.value("#i"))
        # A part of a field: Shift with the arrows selects, as a person does.
        await a.press("Home")
        for _ in range(4):
            await a.press("Shift+ArrowRight")
        await a.press("Control+c")
        expect(a.s.clipboard == "rich", "a part of the field: %r" % a.s.clipboard)
        # Fields that give no selectionStart, an email and a number.
        await a.select_all("Mail")
        await a.press("Control+c")
        expect(a.s.clipboard == "me@site.test", "from the email field: %r" % a.s.clipboard)
        # Text of the page that is no field, selected by a double click.
        await a.act("click", ref=text_ref(a.snapshot, "plainparagraph"), double=True)
        await a.press("Control+c")
        expect(a.s.clipboard == "plainparagraph", "from the page's text: %r" % a.s.clipboard)


async def t_real_keys(http, fx):
    """Select all and undo are still the browser's own keys, the page sees no
    clipboard chord and no clipboard event, and the browser's clipboard takes
    none of what a session copies."""
    async with agent(http) as a:
        await a.select_all("Field")
        await a.press("Control+c")
        await a.focus("Area")
        await a.press("Control+v")
        await a.select_all("Area")
        await a.press("Control+x")
        await a.press("Shift+Insert")
        expect(await a.value("#t") == "alpha", "the textarea holds %r" % await a.value("#t"))
        out = await a.out()
        expect("Control+a" in out["keys"], "Control+a did not reach the page: %s" % out["keys"])
        expect(
            not [k for k in out["keys"] if k.lower() in ("control+c", "control+v", "control+x", "insert")],
            "a clipboard chord reached the page as keys: %s" % out["keys"],
        )
        expect(out["events"] == [], "the page saw clipboard events: %s" % out["events"])
        await a.focus("Area")
        was = await a.value("#t")
        await a.press("x")
        expect(await a.value("#t") != was, "x typed nothing")
        await a.press("Control+z")
        expect(await a.value("#t") == was, "Control+z left %r, wanted %r" % (await a.value("#t"), was))
        # The browser's own clipboard took none of it.
        async with agent(http, token="other-token") as b:
            got = await raw_paste(b)
            expect(
                "alpha" not in got,
                "the browser's own clipboard holds %r" % got,
            )


async def t_cut(http, fx):
    """Cut keeps the selection and removes it from a field, and from nothing else."""
    async with agent(http) as a:
        await a.select_all("Field")
        notes = await a.press("Control+x")
        expect(any("cut 5 characters" in n for n in notes), "the cut's notes: %s" % notes)
        no_text(notes, "alpha")
        expect(await a.value("#i") == "", "the input still holds %r" % await a.value("#i"))
        expect(a.s.clipboard == "alpha", "the session holds %r" % a.s.clipboard)
        await a.select_all("Rich")
        await a.press("Shift+Delete")
        expect((await a.value("#ce")).strip() == "", "the contenteditable holds %r" % await a.value("#ce"))
        expect(a.s.clipboard == "richtext", "the session holds %r" % a.s.clipboard)
        await a.focus("Area")
        await a.press("Control+v")
        expect(await a.value("#t") == "richtext", "the textarea holds %r" % await a.value("#t"))
        # A part of a field.
        await a.press("Home")
        for _ in range(4):
            await a.press("Shift+ArrowRight")
        await a.press("Control+x")
        expect(await a.value("#t") == "text", "cutting a part left %r" % await a.value("#t"))
        expect(a.s.clipboard == "rich", "the session holds %r" % a.s.clipboard)
        # The page's own text is copied and stays.
        await a.act("click", ref=text_ref(a.snapshot, "plainparagraph"), double=True)
        notes = await a.press("Control+x")
        expect(any("it stays" in n for n in notes), "a cut of the page's text: %s" % notes)
        expect(await a.value("#p") == "plainparagraph", "the paragraph is %r" % await a.value("#p"))
        expect(a.s.clipboard == "plainparagraph", "the session holds %r" % a.s.clipboard)
        # A read-only field keeps its text.
        await a.page.evaluate(
            "() => { const i = document.getElementById('i'); i.value = 'fixed'; i.readOnly = true; }"
        )
        await a.select_all("Field")
        await a.press("Control+x")
        expect(await a.value("#i") == "fixed", "a read-only field lost its text")
        out = await a.out()
        expect(out["events"] == [], "the page saw clipboard events: %s" % out["events"])


async def t_frame(http, fx):
    """The selection is read, and the paste typed, in the frame that has the focus."""
    async with agent(http, "/framed") as a:
        frame = a.page.frames[1]
        await a.select_all("Field")
        await a.press("Control+c")
        expect(a.s.clipboard == "alpha", "from a field in a frame: %r" % a.s.clipboard)
        await a.focus("Area")
        await a.press("Control+v")
        got = await a.value("#t", frame)
        expect(got == "alpha", "the frame's textarea holds %r" % got)
        await a.select_all("Area")
        await a.press("Control+x")
        expect(await a.value("#t", frame) == "", "the cut left %r in the frame" % await a.value("#t", frame))


async def t_empty(http, fx):
    """An empty clipboard pastes nothing, nothing selected copies nothing and keeps
    what was there, a long selection is not copied, and the text goes with the session."""
    async with agent(http) as a:
        await a.focus("Area")
        notes = await a.press("Control+v")
        expect(any("clipboard is empty" in n for n in notes), "an empty paste's notes: %s" % notes)
        expect(await a.value("#t") == "", "an empty clipboard pasted %r" % await a.value("#t"))
        await a.select_all("Field")
        await a.press("Control+c")
        await a.focus("Area")  # an empty field: nothing is selected
        notes = await a.press("Control+c")
        expect(any("nothing is selected" in n for n in notes), "an empty copy's notes: %s" % notes)
        expect(a.s.clipboard == "alpha", "an empty copy changed the clipboard to %r" % a.s.clipboard)
        long = "w" * (clipboard.CLIPBOARD_MAX + 1)
        await a.page.evaluate("(v) => { document.getElementById('t').value = v; }", long)
        await a.select_all("Area")
        notes = await a.press("Control+c")
        expect(
            any("more than the %d" % clipboard.CLIPBOARD_MAX in n for n in notes), "a long copy: %s" % notes
        )
        expect(a.s.clipboard == "alpha", "a long copy changed the clipboard")
        await a.page.evaluate("(v) => { document.getElementById('t').value = v; }", long[:-1])
        await a.select_all("Area")
        await a.press("Control+x")
        expect(
            len(a.s.clipboard) == clipboard.CLIPBOARD_MAX, "the longest copy holds %d" % len(a.s.clipboard)
        )
    # The same token's next session starts with nothing.
    async with agent(http) as a:
        expect(a.s.clipboard == "", "a new session holds %r" % a.s.clipboard)
        await a.focus("Area")
        await a.press("Control+v")
        expect(await a.value("#t") == "", "a new session pasted %r" % await a.value("#t"))


# -- secrets ----------------------------------------------------------------------


async def t_password(http, fx):
    """Nothing is copied or cut from a password field, whoever typed into it."""
    async with agent(http) as a:
        await a.act("type", ref=ref(a.snapshot, "textbox", "Password"), text="typed-plainly")
        for key in ("Control+c", "Control+x", "Shift+Delete", "Control+Insert"):
            await a.select_all("Password")
            notes = await a.press(key)
            expect(any("password field" in n for n in notes), "%s in a password field: %s" % (key, notes))
            expect(a.s.clipboard == "", "%s copied %r from a password field" % (key, a.s.clipboard))
            expect(await a.value("#pw") == "typed-plainly", "%s changed the password field" % key)
        # A paste into one is typing, and allowed.
        await a.select_all("Field")
        await a.press("Control+c")
        await a.select_all("Password")
        await a.press("Control+v")
        expect(await a.value("#pw") == "alpha", "the password field holds %r" % await a.value("#pw"))


async def t_secret(http, fx):
    """A secret typed in the session is never copied, in whole or in part, and never
    pasted to where a snapshot would show it in clear."""
    actions.SECRET_SCHEMES = ("https", "http")  # the fixture site is http
    try:
        # A one-time code, typed concealed into a plain field: the field shows it.
        async with agent(http) as a:
            await a.act(
                "type_secret",
                ref=ref(a.snapshot, "textbox", "Code"),
                text=CODE,
                sites=["site.test"],
                kind="code",
            )
            await a.select_all("Code")
            notes = await a.press("Control+c")
            expect(
                any("a secret typed in this session" in n for n in notes), "a copy of the code: %s" % notes
            )
            expect(a.s.clipboard == "", "the code was copied: %r" % a.s.clipboard)
            # A part of it, which no mask would know again.
            await a.press("Home")
            await a.press("Shift+ArrowRight")
            await a.press("Shift+ArrowRight")
            await a.press("Shift+ArrowRight")
            notes = await a.press("Control+x")
            expect(a.s.clipboard == "", "a part of the code was cut: %r" % a.s.clipboard)
            expect(await a.value("#code") == CODE, "the refused cut changed the field")
            # While the page shows it, nothing else is copied from the page either.
            await a.select_all("Field")
            notes = await a.press("Control+c")
            expect(
                any("a secret typed in this session" in n for n in notes),
                "a copy beside the code: %s" % notes,
            )
            expect(a.s.clipboard == "", "copied %r from a page that shows a secret" % a.s.clipboard)

        # A password in a password field shows dots: the rest of the page is copied.
        async with agent(http) as a:
            pw = ref(a.snapshot, "textbox", "Password")
            await a.act("type_secret", ref=pw, text=SECRET, sites=["site.test"])
            await a.select_all("Password")
            notes = await a.press("Control+c")
            expect(any("password field" in n for n in notes), "a copy of the password: %s" % notes)
            expect(a.s.clipboard == "", "the password was copied")
            await a.select_all("Field")
            await a.press("Control+c")
            expect(a.s.clipboard == "alpha", "beside a dotted password, copied %r" % a.s.clipboard)
            # A clipboard that holds a secret, however it came to, is emptied at the paste.
            a.s.clipboard = "before " + SECRET
            await a.focus("Area")
            notes = await a.press("Control+v")
            expect(any("held a secret" in n for n in notes), "a paste of a secret: %s" % notes)
            expect(await a.value("#t") == "" and a.s.clipboard == "", "a secret was pasted")
            b = await a.act("snapshot")
            expect(SECRET not in json.dumps(b), "the reply carries the secret")

        # A page that writes the password into its own text: a word of it is not copied.
        async with agent(http, "/clip?echo") as a:
            pw = ref(a.snapshot, "textbox", "Password")
            b = await a.act("type_secret", ref=pw, text=SECRET, sites=["site.test"])
            expect(SECRET not in json.dumps(b) and "[secret]" in b["snapshot"], "the echo is not masked")
            await a.act("click", ref=text_ref(a.snapshot, "You typed"), double=True)
            notes = await a.press("Control+c")
            expect(
                any("a secret typed in this session" in n for n in notes), "a copy of the echo: %s" % notes
            )
            expect(a.s.clipboard == "", "copied %r from the echoed password" % a.s.clipboard)
    finally:
        actions.SECRET_SCHEMES = ("https",)


# -- what a page reads by itself ----------------------------------------------------


async def clicked(page, selector, wait):
    """Click selector as a person does, a real click that gives the page its user
    activation, and wait. A page whose handler never returns keeps the click
    from returning, so it is not waited for."""
    task = asyncio.ensure_future(page.locator(selector).click(no_wait_after=True, timeout=8000))
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    await asyncio.sleep(wait)


async def pressed(page, *keys):
    """Press keys in page, none waited for longer than 5 s: a page held in its own
    script answers no key."""
    for key in keys:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(page.keyboard.press(key), 5)


async def t_page_reads(http, fx):
    """A measurement of what a page reads of the browser's clipboard by itself, in a
    headless tab. The clipboard holds what another session put there.

    Without a click the page is refused. With one, navigator.clipboard.readText()
    of text from another session waits for the browser's own Paste prompt, which
    a headless browser shows to no one and no key or click answers, and
    document.execCommand('paste') does not return. Neither is given the text.
    A page does read what its own origin wrote in its own session."""
    measured = {}
    async with agent(http, "/clip#from-session-a") as a, agent(http, token="other-token") as b:
        await a.page.locator("#w").click()
        await asyncio.sleep(0.5)
        expect((await a.out()).get("write") == "ok", "a's page wrote nothing: %s" % await a.out())
        expect(await raw_paste(b) == "from-session-a", "the browser's clipboard was not set")

        for origin, host in (("same origin", "site.test"), ("another origin", "other.test")):
            await b.page.goto(site("/clip?read", host))
            await asyncio.sleep(1)
            out = await b.out()
            expect(
                out.get("load:secure") is True and out.get("load:has") == "function",
                "no clipboard API: %s" % out,
            )
            measured["other session, %s, no click" % origin] = (
                out.get("load:readText"),
                out.get("load:exec"),
            )
            expect(str(out.get("load:readText")).startswith("refused:"), "readText with no click: %s" % out)
            expect(out.get("load:exec") == "ret:false value:", "execCommand paste with no click: %s" % out)

            await b.page.goto(site("/clip", host))
            await clicked(b.page, "#r", 1)
            # Whatever the prompt is, the keys a caller may press do not answer it.
            await pressed(b.page, "Enter", "ArrowDown", "Enter", "Escape")
            await asyncio.sleep(5)
            out = await b.out()
            measured["other session, %s, readText after a click" % origin] = out.get("click:readText")
            expect("from-session-a" not in json.dumps(out), "readText gave the page the text: %s" % out)
            expect(
                out.get("click:readText") in ("no answer", "refused:NotAllowedError"), "readText: %s" % out
            )

            await b.page.goto(site("/clip", host))
            await clicked(b.page, "#e", 1)
            await pressed(b.page, "Enter", "ArrowDown", "Enter")
            await asyncio.sleep(3)
            out = await asyncio.wait_for(b.out(), 10)
            measured["other session, %s, execCommand paste after a click" % origin] = out.get("click:exec")
            expect(
                "from-session-a" not in json.dumps(out), "execCommand paste gave the page the text: %s" % out
            )
            filled = await asyncio.wait_for(b.value("#t"), 10)
            expect("from-session-a" not in filled, "execCommand paste filled the field")

        # The same session, the same origin, another tab: the page reads its own write.
        tab = await a.s.context.new_page()
        await tab.goto(site("/clip"))
        await clicked(tab, "#r", 2)
        own = json.loads(await tab.evaluate("document.getElementById('out').textContent"))
        measured["same session, same origin, readText after a click"] = own.get("click:readText")
    print("      measured: %s" % json.dumps(measured, indent=8), flush=True)


async def main():
    fx = Fixture(handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("the chords", t_chords),
        ("another session pastes nothing of this one's", t_another_session),
        ("no key pastes the browser's clipboard", t_browser_clipboard),
        ("the context menu pastes nothing", t_context_menu),
        ("copy and paste within a session", t_within),
        ("select all and undo stay real keys", t_real_keys),
        ("cut", t_cut),
        ("a frame", t_frame),
        ("empty, long, and gone with the session", t_empty),
        ("a password field is never copied", t_password),
        ("a typed secret is never copied or pasted", t_secret),
        ("what a page reads by itself", t_page_reads),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")

    return await harness.run(tests, session_port.session_app(), fx, after_each=cleanup)


harness.main(main)
