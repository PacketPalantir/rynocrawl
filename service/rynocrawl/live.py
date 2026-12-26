"""The live view: the session's own tab, streamed to the person's page, and
driven by their clicks and keys.

The tab stays where it is. Nothing is reloaded and nothing moves to another
browser, so the session's Guard, its Pacer, its mode, its tab limit and its
refusal of downloads go on applying to what the person does. What reaches the
page is narrower than what the person's browser sends:

- One frame at a time: a screenshot of the tab, taken once the person's page
  has drawn the last, so a slow link never builds a queue. The view takes no
  screencast: headless Firefox's draws a scrolled page as if it were at its
  top, so the person scrolled and saw nothing move.
- The pointer's moves, at most MOVES_PER_S a second, the latest kept. Camoufox's
  humanize draws each move's path, so the page sees the person's targets and
  clicks, and a recorded path between them.
- The left button, the keys KEYS names and any printable one, and Control with
  a letter of CHORDS or with Insert, the other copy key. Every other key is
  dropped, and the person is told.
- Copy, cut and paste never reach the browser as keys: its clipboard is one for
  every session. The person's copy and cut are read by the service, under the
  session clipboard's refusals (clipboard.own_copy), and go to their own
  device's clipboard in a copied message. What their device pastes comes as
  text, in a paste message. The session's own clipboard takes no part.
- The core's secret sweep runs before each click, each Enter and each space,
  which presses a focused button, so a password typed into the page is masked
  in what the agent reads before a form can send it on to a page that shows it.
- Every run of typing and every paste is masked in what the agent reads, as
  the person sent it (handoff.Typed), whatever field the page gave it.
- No frame that shows a secret the agent typed. While the session holds one,
  each frame goes out only after a look at what the tabs show that began after
  the frame was made (clear_to_show), and a look that finds one ends the
  handoff as failed, as the core's own watch does.
- A view claimed from the address that asked for it may be the agent's own.
  Its frames are held to the agent's own screenshot rule for what a person
  typed before the claim, looked at the same way (handoff_shown.Earlier). Its
  copy and cut keep to the agent's copy rule.
- A file chooser the page asks for is never opened. The session refuses every
  one on every tab (Session.on_page), the person's clicks included.

The door (handoff_port) serves the person's page, live.html, and the files it
loads, from STATIC_DIR, checks the claim, and hands the page's WebSocket to
serve(). Messages on it are JSON text, each with a type in "t", and frames are
binary, one JPEG each:

  to the page    size {w, h}       the tab's viewport, in the page's CSS pixels,
                                   which every x and y below is given in
                 where {text, secure}  the tab's scheme and host
                 note {text}       something the view did not pass on, and why
                 caret {x, y, h, color}  where the focused field's caret is, which
                                   headless Firefox does not draw; {} for none
                 copied {copy, text}  what the person copied or cut, for their own
                                   clipboard, for the key with that copy number;
                                   empty when refused, and a note says why
                 end {end}         the handoff ended, as one of handoff_view.ENDS
  from the page  ack               the last frame is drawn
                 move {x, y}, down {x, y, n}, up {x, y, n}, wheel {dx, dy}
                 key {key, ctrl, meta, alt}, or {key: "Shift", up} for Shift;
                   a key the page takes for a copy or cut carries copy, a number
                 paste {text}
                 hand-back         the person is done
"""

import asyncio
import contextlib
import json
import math
import os
import time
from collections import deque
from typing import Any
from urllib.parse import urlsplit

from aiohttp import WSCloseCode, WSMsgType, web

from . import clipboard, handoff
from .base import ApiError, log, log_line
from .handoff_view import UNCHECKED, View


# The person's page and the files it loads.
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


# Each frame's JPEG quality, 0 to 100. A frame is the viewport at its own size,
# which a high-density screen draws twice as large, so text needs the quality.
QUALITY = 85


# The fewest seconds between two frames. Ten a second is more than a person
# clicking through a challenge needs, and keeps the browser's encoding of them
# small beside the scrapes it serves.
FRAME_GAP_S = 0.1


# Where the focused field's caret is, from the field's own border box: {x, y,
# h, color}, or null when the focus has no caret, or holds a selection in its
# place. Headless Firefox draws no caret in a frame, so the person's page draws
# this one. Nothing is added to the page: the text before the caret is
# measured on a canvas of the script's own, never attached. A field's own
# alignment, letter spacing or indent can set it a little off.
CARET_JS = """(el) => {
  const box = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  const px = (v) => parseFloat(v) || 0;
  const color = cs.caretColor && cs.caretColor !== "auto" ? cs.caretColor : cs.color;
  // A caret is as tall as the font, inside a line box that may be taller.
  const glyph = px(cs.fontSize) * 1.2;
  const line = cs.lineHeight === "normal" ? glyph : Math.max(glyph, px(cs.lineHeight));
  const left = px(cs.borderLeftWidth) + px(cs.paddingLeft);
  const top = px(cs.borderTopWidth) + px(cs.paddingTop);
  const textual = ["", "text", "search", "url", "tel", "email", "password"];
  const field = el.tagName === "TEXTAREA"
    || (el.tagName === "INPUT" && textual.includes((el.getAttribute("type") || "").toLowerCase()));
  if (field) {
    let at;
    try { at = el.selectionStart; } catch (e) { return null; }
    if (at === null || at !== el.selectionEnd) return null;
    const ctx = el.ownerDocument.createElement("canvas").getContext("2d");
    ctx.font = [cs.fontStyle, cs.fontWeight, cs.fontSize, cs.fontFamily].join(" ");
    const value = el.type === "password" ? "\\u25cf".repeat(el.value.length) : el.value;
    const before = value.slice(0, at);
    if (el.tagName === "INPUT") {
      const inner = box.height - top - px(cs.borderBottomWidth) - px(cs.paddingBottom);
      const h = Math.min(glyph, inner);
      const x = left + ctx.measureText(before).width - el.scrollLeft;
      return { x: x, y: top + (inner - h) / 2, h: h, color: color };
    }
    // A textarea wraps at spaces, line by line, as wide as its content box.
    const width = el.clientWidth - px(cs.paddingLeft) - px(cs.paddingRight);
    let row = 0;
    let rest = "";
    const lines = before.split("\\n");
    lines.forEach((text, i) => {
      rest = "";
      for (const word of text.split(/(\\s+)/)) {
        if (rest && ctx.measureText(rest + word).width > width) {
          row += 1;
          rest = word.replace(/^\\s+/, "");
        } else {
          rest += word;
        }
      }
      if (i < lines.length - 1) row += 1;
    });
    const x = left + ctx.measureText(rest).width - el.scrollLeft;
    return { x: x, y: top + row * line + (line - glyph) / 2 - el.scrollTop, h: glyph, color: color };
  }
  if (!el.isContentEditable) return null;
  const sel = el.ownerDocument.getSelection();
  if (!sel || !sel.rangeCount || !sel.isCollapsed) return null;
  const r = sel.getRangeAt(0).getClientRects()[0];
  if (!r || !r.height) return { x: left, y: top + (line - glyph) / 2, h: glyph, color: color };
  return { x: r.left - box.left, y: r.top - box.top, h: r.height, color: color };
}"""


# Seconds between reads of the caret, for what shows or moves it with no input
# of the person's: a field the page's own script focuses, or a smooth scroll
# that ends after the wheel. A read is sent on only when the caret changed.
CARET_S = 0.5


# The inputs after which the caret is read again, once the inbox is empty. A
# move after one, as a hand on a mouse makes, does not cancel the read.
CARETED = ("down", "up", "type", "press", "paste", "wheel")


# The viewport of a tab that has none of its own.
VIEWPORT = (1280, 720)


# How often the view looks at which tab is current and where it is, and tells
# the person what it did not pass on.
TICK_S = 0.25


# The pointer's moves relayed a second, at most.
MOVES_PER_S = 20


# The most characters one paste puts into the page.
PASTE_MAX = 2000


# The longest message the person's page sends: a paste of PASTE_MAX characters,
# each at most six bytes of JSON, and the rest of the message. The view drops a
# longer one. The door closes the socket on one over View.msg_max, 16 KiB, so a
# larger PASTE_MAX also needs a larger msg_max here.
MSG_MAX = 6 * PASTE_MAX + 256


# Inputs waiting to be relayed, at most. Past it the view reads no more from
# the socket until the tab has taken some.
INBOX_MAX = 64


# Seconds one relayed input may take. A move's drawn path is at most 1.5 s.
ACT_S = 10


# Seconds the core's sweep may take before the click or Enter it guards is dropped.
SWEEP_S = 10


# Seconds a hand-back waits for relayed input to reach the tab. ACT_S lets the input in
# progress finish or time out by itself.
DRAIN_S = ACT_S + 2


# Seconds one frame may take to go out before the person's page is taken to be gone.
SEND_S = 30


# Seconds for one call to the browser or the socket while the view starts or stops.
STEP_S = 5


# The longest scroll one wheel message relays, in pixels each way.
WHEEL_MAX = 2000


# Keys relayed by name, beside any printable one.
KEYS = frozenset(
    {
        "Enter",
        "Tab",
        "Backspace",
        "Delete",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Home",
        "End",
        "Escape",
    }
)


# Letters relayed with Control or Meta: select all, copy, cut, paste and undo.
# Meta goes to the page as Control, which its browser, on Linux, reads as the
# same chord a Mac's Command makes. Select all and undo are pressed in the
# tab. The service does a copy or a cut itself and sends the text to the person's
# own clipboard. The person's paste arrives as a paste message. A paste chord
# pastes the session's clipboard, which a handoff starts and keeps empty.
CHORDS = frozenset("acxvz")


async def caret(page):
    """Where the caret of page's focused field is, in the viewport: {x, y, h,
    color}, or None. A field in a frame is placed by the frame's own box."""
    frame = await clipboard.focused_frame(page)
    handle = await frame.evaluate_handle(clipboard.FOCUS_JS)
    try:
        element = handle.as_element()
        if element is None:
            return None
        at = await element.evaluate(CARET_JS)
        box = await element.bounding_box() if at else None
    finally:
        with contextlib.suppress(Exception):
            await handle.dispose()
    if not at or box is None:
        return None
    numbers = [at.get(k) for k in ("x", "y", "h")]
    if not all(isinstance(n, (int, float)) and math.isfinite(n) for n in numbers):
        return None
    return {
        "x": round(box["x"] + numbers[0], 1),
        "y": round(box["y"] + numbers[1], 1),
        "h": round(numbers[2], 1),
        "color": str(at.get("color", ""))[:64],
    }


def relayed_key(key, ctrl=False, meta=False, alt=False, shifted=False):
    """What the page is sent for a key the person pressed: ("type", text) for a
    printable key, ("press", name) for a named key or a chord, or None for any
    key outside the allowlist, which is dropped.

    A printable key arrives as the character it made, so the modifiers that made
    it are not sent on: Control and Alt from AltGr, or Option on a Mac. A letter
    or digit with Alt alone is a chord, and dropped. Shift is held on the page
    as the person holds it, through its own message, so a chord made while it
    is down would reach the page as Control+Shift, and is dropped."""
    if not isinstance(key, str) or not key:
        return None
    if (ctrl or meta) and not alt:
        if key == "Insert" and not shifted:
            # The other copy key beside Control+c, done by the service (clipboard.chord).
            return ("press", "Control+Insert")
        chord = len(key) == 1 and key.lower() in CHORDS and not shifted
        return ("press", "Control+" + key.lower()) if chord else None
    if len(key) == 1 and key.isprintable():
        return None if alt and key.isascii() and key.isalnum() else ("type", key)
    return ("press", key) if key in KEYS and not alt else None


def key_name(key, ctrl=False, meta=False, alt=False):
    """A key as the person pressed it, for the note that says it was dropped."""
    held = [name for name, on in (("Control", ctrl), ("Meta", meta), ("Alt", alt)) if on]
    return "+".join([*held, str(key)[:20]])


def number(value):
    """value as a finite float, or None when it is not a number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def wheel_delta(value):
    return min(max(value, -WHEEL_MAX), WHEEL_MAX)


def viewport(page):
    """page's viewport as (width, height), in CSS pixels."""
    size = page.viewport_size
    return (size["width"], size["height"]) if size else VIEWPORT


def where(page):
    """The where message for page: its scheme and host, read from the tab's own
    address and never from anything the page draws, and whether it is https."""
    url = page.url if page is not None else ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return {"t": "where", "text": "", "secure": False}
    host = parts.hostname or ""
    if ":" in host:
        host = "[%s]" % host
    if port is not None:
        host += ":%d" % port
    # about:blank, and the like, hold no host to show.
    shown = url if len(url) <= 40 else parts.scheme + ":"
    text = "%s://%s" % (parts.scheme, host) if host else shown
    return {"t": "where", "text": text, "secure": parts.scheme == "https"}


class Live(View):
    """The session's current tab, streamed to the person's page and driven from it."""

    name = "live"

    # The page the door serves at /h/<id>, and the files it loads from /static/,
    # all in STATIC_DIR.
    html = "live.html"
    assets = ("live.js", "live.css") + handoff.PAGE_ASSETS

    def __init__(self, session, sweep):
        super().__init__(session, sweep)
        self.ended = None  # the end close() was given
        self.handed_back = False  # the person pressed Hand back
        self.ws = None  # the socket being served
        self.reader = None  # the task reading it
        self.idle = asyncio.Event()  # set while no socket is served
        self.idle.set()
        self.sending = asyncio.Lock()
        # The stream.
        # Tabs are Playwright pages, which session.py holds untyped.
        self.shown: Any = None  # the tab streamed, the one input goes to
        self.shooter = None  # the screenshot loop of the shown tab
        self.acked = asyncio.Event()  # the person's page drew the last frame
        self.acked_at = 0.0
        self.sent_at = 0.0
        self.size = VIEWPORT  # the shown tab's viewport
        self.told = {}  # the size and where the person's page was last sent
        self.copies: deque[tuple[int, str]] = deque(maxlen=8)  # (number, text) for the person's clipboard
        self.caret_at = 0.0  # when the caret was last read
        self.caret_due = False  # an input that can move the caret was relayed since
        # The input.
        self.inbox: deque[tuple] = deque()  # inputs not yet relayed, in order
        self.waiting = asyncio.Event()  # the inbox holds one
        self.room = asyncio.Event()  # the inbox has room
        self.acting = False  # an input is being relayed
        self.moved_at = 0.0
        self.pointer = None  # where the tab's pointer is, as last relayed
        self.pressed: Any = None  # the tab the button is held down on
        self.shift: Any = None  # the tab Shift is held down on
        self.shifted = False  # Shift is down, as the messages read so far have it
        self.hidden = False  # a secret the agent typed came into view: no frame goes out
        self.typed = handoff.Typed(session)  # what the person typed, masked for the agent
        self.focus: Any = None  # (frame, field) the last character went into (handoff.watch_focus)
        self.failing: set[asyncio.Task] = set()  # the end that began, held until it is done
        # Counts, for the closing log line.
        self.frames = self.moves = self.dropped = 0

    # -- the View interface ----------------------------------------------------

    async def open(self):
        s = self.session
        if s.closed or not s.alive():
            raise ApiError(410, "the session is closed; open another")
        s.page()  # a 409 when no tab is open
        log.info("session %s: live view open", s.tag)

    async def serve(self, ws: web.WebSocketResponse) -> None:
        if self.ws is not None:
            # The page was loaded again: the newest has the view.
            await self.hang_up(self.ws, "the view was opened in another page")
            if self.reader is not None:
                self.reader.cancel()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.idle.wait(), STEP_S * 3)
        if self.ended is not None or not self.idle.is_set():
            await self.hang_up(ws, "the handoff has ended" if self.ended else "the view is busy")
            return
        self.idle.clear()
        self.ws, self.told, self.handed_back = ws, {}, False
        self.acked.set()
        self.acked_at = time.monotonic()
        self.inbox.clear()
        self.waiting.clear()
        self.room.set()
        reader = self.reader = asyncio.create_task(self.read(ws))
        tasks = (reader, asyncio.create_task(self.pump(ws)), asyncio.create_task(self.relay()))
        try:
            await asyncio.wait({reader})
            if self.handed_back:
                await self.drain()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A frame waiting for an ack that will not come now stops waiting.
            self.acked.set()
            self.typed.end()
            await self.stop_stream()
            await self.release()
            if self.handed_back or self.ended is not None:
                # The socket stays for tell(), which says how the handoff ended. The
                # core closes it either way.
                self.reader = None
            else:
                await self.hang_up(ws, "the view closed")
                self.ws = self.reader = None
            self.idle.set()

    async def close(self, end):
        if self.ended is not None:
            return
        self.ended = end
        if self.reader is not None:
            self.reader.cancel()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.idle.wait(), STEP_S * 3)
        # Whatever serve() left, or all of it when no page ever connected. What
        # was typed is masked by now whether or not serve() got to its end: the
        # agent reads the session from here on.
        self.typed.end()
        await self.stop_stream()
        await self.release()
        log.info(
            "session %s: live view closed (%s): %d frames, %d moves, %d inputs dropped",
            self.session.tag,
            end,
            self.frames,
            self.moves,
            self.dropped,
        )
        if not self.idle.is_set():
            raise RuntimeError("the person's input did not stop")

    async def tell(self, end):
        ws, self.ws = self.ws, None
        if ws is not None:
            await self.send(ws, {"t": "end", "end": end})

    def url(self):
        page = self.session.current
        return self.session.scrub(page.url) if page is not None else None

    # -- the socket ------------------------------------------------------------

    async def send(self, ws, data):
        """Send a frame's bytes or a message, one at a time. False when the person's
        page is gone, or too slow to take it in SEND_S, which ends the socket."""
        if ws.closed:
            return False
        async with self.sending:
            try:
                if isinstance(data, bytes):
                    await asyncio.wait_for(ws.send_bytes(data), SEND_S)
                else:
                    await asyncio.wait_for(ws.send_str(json.dumps(data)), SEND_S)
            except TimeoutError:
                log.info(
                    "session %s: live view: the person's page took no frame in %ds", self.session.tag, SEND_S
                )
                await self.hang_up(ws, "the page stopped taking frames")
                return False
            except Exception:  # the person's page went away mid-send
                return False
        return True

    async def hang_up(self, ws, why):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(code=WSCloseCode.GOING_AWAY, message=why.encode()), STEP_S)

    async def read(self, ws):
        """Take the person's messages until the socket closes or they hand back."""
        async for msg in ws:
            if msg.type != WSMsgType.TEXT or len(msg.data) > MSG_MAX:
                self.dropped += 1
                continue
            if self.take(msg.data) == "hand-back":
                self.handed_back = True
                return
            while len(self.inbox) >= INBOX_MAX:
                self.room.clear()
                await self.room.wait()

    def take(self, text):
        """Queue the input one message carries, or count it dropped. "hand-back" when
        the person handed the page back."""
        try:
            msg = json.loads(text)
        except ValueError:
            msg = None
        kind = msg.get("t") if isinstance(msg, dict) else None
        if kind == "ack":
            self.acked.set()
            self.acked_at = time.monotonic()
            return None
        if kind == "hand-back":
            return kind
        parse = {
            "move": self.read_point,
            "down": self.read_point,
            "up": self.read_point,
            "wheel": self.read_wheel,
            "key": self.read_key,
            "paste": self.read_paste,
        }.get(kind if isinstance(kind, str) else "")
        event = parse(msg) if parse is not None else None
        if event is None:
            self.dropped += 1
            return None
        self.last_input = time.monotonic()
        self.queue(event)
        return None

    def read_point(self, msg):
        """("move", x, y), or (down or up, x, y, clicks), held to the tab's viewport."""
        x, y = number(msg.get("x")), number(msg.get("y"))
        if x is None or y is None:
            return None
        width, height = self.size
        x, y = min(max(x, 0.0), width - 1.0), min(max(y, 0.0), height - 1.0)
        if msg["t"] == "move":
            return ("move", x, y)
        n = msg.get("n", 1)
        n = n if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 3 else 1
        return (msg["t"], x, y, n)

    def read_wheel(self, msg):
        dx, dy = number(msg.get("dx", 0)), number(msg.get("dy", 0))
        if dx is None or dy is None:
            return None
        return ("wheel", wheel_delta(dx), wheel_delta(dy))

    def read_key(self, msg):
        key = msg.get("key")
        if key == "Shift":
            self.shifted = msg.get("up") is not True
            return ("shift", self.shifted)
        ctrl, meta, alt = (msg.get(k) is True for k in ("ctrl", "meta", "alt"))
        relayed = relayed_key(key, ctrl, meta, alt, self.shifted)
        # The page waits on a key it took for a copy until its number is answered.
        copy = msg.get("copy")
        copy = copy if type(copy) is int and 0 < copy < 2**31 else None
        if relayed is None:
            self.say("%s is not passed to the page." % key_name(key, ctrl, meta, alt))
        if copy is not None and (relayed is None or relayed[0] != "press"):
            self.copies.append((copy, ""))
        elif copy is not None:
            relayed = (*relayed, copy)
        return relayed

    def read_paste(self, msg):
        text = msg.get("text")
        if not isinstance(text, str) or not text:
            return None
        if len(text) > PASTE_MAX:
            self.say(
                "A paste of %d characters is more than the %d this view passes on, so none of it was sent."
                % (len(text), PASTE_MAX)
            )
            return None
        return ("paste", text)

    def queue(self, event):
        """Add event to the inbox. A move replaces a move waiting at its end, and a
        wheel adds to a wheel there, so a burst of either is relayed as one."""
        last = self.inbox[-1] if self.inbox else None
        if last is not None and last[0] == event[0] == "move":
            self.inbox[-1] = event
        elif last is not None and last[0] == event[0] == "wheel":
            self.inbox[-1] = ("wheel", wheel_delta(last[1] + event[1]), wheel_delta(last[2] + event[2]))
        else:
            self.inbox.append(event)
        self.waiting.set()

    # -- input -----------------------------------------------------------------

    async def relay(self):
        """Relay the inbox to the shown tab, one input at a time, in order. A move
        waits until 1 / MOVES_PER_S after the last began, and a later move that
        arrives meanwhile takes its place."""
        while True:
            await self.waiting.wait()
            if not self.inbox:
                self.waiting.clear()
                continue
            if self.inbox[0][0] == "move":
                gap = self.moved_at + 1 / MOVES_PER_S - time.monotonic()
                if gap > 0:
                    await asyncio.sleep(gap)
            event = self.inbox.popleft()
            if not self.inbox:
                self.waiting.clear()
            self.room.set()
            self.acting = True
            try:
                await asyncio.wait_for(self.act(event), ACT_S)
            except Exception as exc:  # the tab closed or moved under it: the next input goes on
                why = log_line(exc)
                log.debug("session %s: live view: %s not relayed: %s", self.session.tag, event[0], why)
            finally:
                self.acting = False
            if event[0] in CARETED:
                self.caret_due = True
            if not self.inbox and self.caret_due:
                await self.tell_caret()

    async def tell_caret(self):
        """Tell the person's page where the caret of the shown tab's focused field is,
        when that changed."""
        page, ws = self.shown, self.ws
        self.caret_at = time.monotonic()
        self.caret_due = False
        if page is None or page.is_closed() or ws is None or ws.closed:
            return
        try:
            at = await asyncio.wait_for(caret(page), STEP_S)
        except Exception as exc:  # mid-navigation there is nothing to read
            log.debug("session %s: live view: the caret was not read: %s", self.session.tag, log_line(exc))
            at = None
        msg = {"t": "caret", **at} if at else {"t": "caret"}
        if self.told.get("caret") != msg and await self.send(ws, msg):
            self.told["caret"] = msg

    async def act(self, event):
        page = self.shown
        if page is None or page.is_closed() or self.ended is not None:
            self.dropped += 1
            return
        kind, *args = event
        if kind in ("type", "paste") and not self.typed.room():
            self.dropped += 1
            self.say("This view passes on no more typing. Hand the page back.")
            return
        if kind == "move":
            await self.move(page, *args)
        elif kind == "down":
            await self.button_down(page, *args)
        elif kind == "up":
            await self.button_up(page, *args)
        elif kind == "wheel":
            await page.mouse.wheel(*args)
        elif kind == "type":
            await self.type_char(page, *args)
        elif kind == "press":
            await self.press_key(page, *args)
        elif kind == "shift":
            await self.hold_shift(page, *args)
        elif kind == "paste":
            await self.watch(page)
            # Masked before it reaches the page, as a typed character is.
            self.typed.paste(*args)
            await page.keyboard.insert_text(*args)

    async def move(self, page, x, y):
        self.moved_at = time.monotonic()
        self.pointer = None  # where the drawn path leaves it, should the move fail
        await page.mouse.move(x, y)
        self.pointer = (x, y)
        self.moves += 1

    async def button_down(self, page, x, y, n):
        # A click may move to another field, or the caret in this one.
        self.typed.end()
        if not await self.swept("click"):
            return
        if self.pointer != (x, y):
            await self.move(page, x, y)
        await page.mouse.down(click_count=n)
        self.pressed = page

    async def button_up(self, page, x, y, n):
        if self.pressed is not page:
            return  # its press was dropped, or went to a tab no longer shown
        if self.pointer != (x, y):
            await self.move(page, x, y)
        self.pressed = None
        await page.mouse.up(click_count=n)

    async def type_char(self, page, text):
        # A space presses a focused button as a click does.
        if text == " " and not await self.swept("space"):
            return
        await self.watch(page)
        self.typed.insert(text)
        await page.keyboard.type(text)

    async def watch(self, page):
        """Have the field the next character goes into watched. A page may move the
        focus after any key, as a code's one-character boxes do, so this is
        asked before each character: one question to the page while the focus
        stays where it was. When the focus cannot be read the next character
        tries again, and the run is masked either way."""
        try:
            if not await handoff.still_focused(self.focus):
                self.focus = None
                self.focus = await asyncio.wait_for(handoff.watch_focus(self.session, page), STEP_S)
        except Exception as exc:
            log.debug("session %s: live view: the focus was not read: %s", self.session.tag, log_line(exc))

    async def press_key(self, page, name, copy=None):
        self.typed.key(name, self.shift is page)
        if name == "Enter" and not await self.swept("Enter"):
            return
        # Shift is held in the tab as the person holds it, and Shift+Delete cuts.
        op = clipboard.chord("Shift+" + name if self.shift is page else name)
        if op is not None:
            await self.clip(page, op, copy)
            return
        if copy is not None:
            self.copies.append((copy, ""))
        await page.keyboard.press(name)

    async def clip(self, page, op, copy=None):
        """A copy or cut for the person's own clipboard, or a paste of the session's
        (Control+v), and tell the person what happened. The person's page
        is waiting on every copy and cut it numbered, so each gets a copied
        message, empty when refused. The sweep runs first, so a password the person typed
        is known before it could be copied or pasted to where the agent reads it."""
        copying = op in ("copy", "cut")
        answer = copying and copy is not None
        if not await self.swept(op):
            if answer:
                self.copies.append((copy, ""))
            return
        # A cut deletes with the Delete key. With Shift still down in the tab
        # that would be the browser's own cut, onto its own clipboard.
        held = self.shift is page
        if held:
            await self.release_shift()
        pasting = self.session.clipboard if op == "paste" else ""
        if pasting:
            await self.watch(page)
        text = None
        try:
            if copying:
                # From the agent's own address, the copy is held to the agent's rule.
                text, said = await clipboard.own_copy(
                    self.session, page, cut=op == "cut", person=self.earlier is None
                )
            else:
                said = await clipboard.run(self.session, page, op, person=True)
            if pasting and said.startswith(clipboard.PASTED):
                # What the person pastes is masked as what they type is: a
                # piece of a value they typed, copied out, is not left in clear.
                self.typed.paste(pasting)
        finally:
            if answer:
                self.copies.append((copy, text or ""))
            if held and self.shifted:
                # This also runs after ACT_S has stopped the cut, with no bound of
                # its own. A page that stopped answering would hold the relay for good.
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.hold_shift(page, True), STEP_S)
        self.say(said[0].upper() + said[1:] + ".")

    async def hold_shift(self, page, down):
        if down and self.shift is not page:
            await self.release_shift()
            self.shift = page
            await page.keyboard.down("Shift")
        elif not down:
            await self.release_shift()

    async def release_shift(self):
        held, self.shift = self.shift, None
        if held is not None and not held.is_closed():
            await held.keyboard.up("Shift")

    async def swept(self, what):
        """Run the core's sweep before what: a click, Enter, space, copy, cut or paste. False, with
        the person told, when it fails: what it guards is dropped, since a password
        typed into the page could then reach the agent unmasked."""
        # What was typed so far is masked when the fields are, the run left open.
        self.typed.mark()
        try:
            await asyncio.wait_for(self.sweep(), SWEEP_S)
        except Exception as exc:
            log.warning(
                "session %s: live view: the sweep before %s %s failed, so it was dropped: %s",
                self.session.tag,
                "an" if what == "Enter" else "a",
                what,
                log_line(exc),
            )
            self.dropped += 1
            self.say(UNCHECKED % what)
            return False
        return True

    async def release(self):
        """Let go of the button and Shift, should the person have left either down.
        Letting go of the button is a click's end, so the sweep runs first, and
        without it the button stays down."""
        self.shifted = False
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.release_shift(), STEP_S)
        pressed, self.pressed = self.pressed, None
        if pressed is not None and not pressed.is_closed() and await self.swept("click"):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pressed.mouse.up(), STEP_S)

    async def drain(self):
        """Wait up to DRAIN_S for input sent before the hand-back to reach the tab. Input still
        queued then is dropped, and a note tells the agent."""
        until = time.monotonic() + DRAIN_S
        while (self.inbox or self.acting) and time.monotonic() < until:
            await asyncio.sleep(0.05)
        if self.inbox or self.acting:
            self.session.note(
                "the person handed back while the page was still taking their last input, and some of "
                "it may not have reached the page"
            )

    # -- the stream ------------------------------------------------------------

    async def pump(self, ws):
        """Keep the stream on the session's current tab, which a click that opens a
        tab changes, and tell the person where it is and what was not passed on."""
        while not ws.closed:
            page = self.session.current
            if page is not None and page.is_closed():
                page = None
            if page is not self.shown:
                await self.show(ws, page)
            told = where(page)
            if self.told.get("where") != told and await self.send(ws, told):
                self.told["where"] = told
                # The person's page drops its caret with the page it was on.
                self.told.pop("caret", None)
            if page is not None and not self.acting and time.monotonic() - self.caret_at > CARET_S:
                await self.tell_caret()
            while self.copies:
                n, text = self.copies.popleft()
                await self.send(ws, {"t": "copied", "copy": n, "text": text})
            while self.notes:
                await self.send(ws, {"t": "note", "text": self.notes.popleft()})
            await asyncio.sleep(TICK_S)

    async def show(self, ws, page):
        """Stream page in place of what was shown."""
        await self.stop_stream()
        await self.release()
        self.typed.end()  # the next key goes to another tab
        self.shown = page
        if page is None:
            return
        self.size = viewport(page)
        self.acked_at = time.monotonic()
        self.shooter = asyncio.create_task(self.shoot(ws, page))

    async def shoot(self, ws, page):
        """Screenshots of page, at most one each FRAME_GAP_S, each sent once the last is
        drawn. caret is asked for, and headless Firefox draws none all the same."""
        while not ws.closed and page is self.shown and not page.is_closed():
            began = time.monotonic()
            try:
                data = await page.screenshot(
                    type="jpeg", quality=QUALITY, caret="initial", timeout=STEP_S * 1000
                )
            except Exception:  # mid-navigation there may be nothing to take
                data = None
            if data is not None:
                await self.send_frame(ws, page, data, viewport(page))
            await asyncio.sleep(max(0.0, began + FRAME_GAP_S - time.monotonic()))

    async def send_frame(self, ws, page, data, size):
        """Send a frame of page once the last is drawn and FRAME_GAP_S has passed,
        then wait until it is drawn. A frame of a tab no longer shown is dropped."""
        while not self.acked.is_set():
            if ws.closed or page is not self.shown:
                return
            await self.acked.wait()
        if ws.closed or page is not self.shown:
            return
        self.acked.clear()
        sent = False
        try:
            await asyncio.sleep(max(0.0, self.sent_at + FRAME_GAP_S - time.monotonic()))
            if ws.closed or page is not self.shown or not await self.clear_to_show():
                return
            self.size = size
            if self.told.get("size") != size:
                await self.send(ws, {"t": "size", "w": size[0], "h": size[1]})
                self.told["size"] = size
            self.sent_at = time.monotonic()
            sent = await self.send(ws, data)
        finally:
            if not sent:
                self.acked.set()
        if sent:
            self.frames += 1
            await self.acked.wait()

    async def clear_to_show(self):
        """Whether a frame made before now may go to the person: no tab shows a secret
        the agent typed, and, for a view claimed from the agent's own address,
        none shows what a person typed before the claim where the agent's own
        screenshot is refused for it (handoff.withheld). With no secret in the
        session, and nothing recorded at the claim, this asks the page nothing.

        The core looks every WATCH_S, and frames made between two looks would
        carry a secret that came into view to the person's screen. So the look
        here begins after the frame was made, and the frame waits for it. One
        that finds a secret drops the frame and ends the handoff as failed. A
        tab that cannot be read, mid-load, costs its frame and no more."""
        s = self.session
        if self.hidden:
            return False
        if await handoff.withheld(s, self.earlier, strict=True) is None:
            return True
        why = await handoff.withheld(s, self.earlier, strict=False)
        if why is not None:
            self.hidden = True
            log.warning("session %s: live view: a typed secret came into view; ending", s.tag)
            held = s.handoff()
            if held is not None:
                held.error = why
            # A task of its own: the end closes this view, which waits for the
            # stream this frame is part of.
            task = asyncio.ensure_future(held.end("failed") if held is not None else self.close("failed"))
            self.failing.add(task)
            task.add_done_callback(self.failing.discard)
        return False

    async def stop_stream(self):
        """Stop streaming the shown tab."""
        self.shown = None
        shooter, self.shooter = self.shooter, None
        if shooter is not None:
            shooter.cancel()
            await asyncio.gather(shooter, return_exceptions=True)
