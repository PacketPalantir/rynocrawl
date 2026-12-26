"""The VNC view: the session moved into a headed browser on an X server of its
own, which the person sees and drives through noVNC.

It is for what the live view cannot carry: the person's own pointer, moving as
their hand moves it, for a challenge that scores movement or wants something
dragged. It costs an X server and a second browser for as long as it is open,
so it is in the -vnc image alone, behind HANDOFF_VNC, and at most
HANDOFF_VNC_MAX run at once.

Opening it moves the session (Session.move): its cookies and storage go into a
new context in the headed browser, behind the same Guard and with the same
handlers, and the page it was on is loaded there once. Closing it moves the
session back into the headless browser, onto a blank tab, and loads nothing.
The X server and the headed browser are then stopped, and nothing of them is
left.

The person's page is noVNC, and its WebSocket carries RFB, the VNC protocol.
The X server takes RFB on a unix socket in a directory only the service's user
can enter, and listens on no port. serve() stands between the two, and what
the person's browser sends is read message by message (Stream):

- The pointer goes to the X server, so the page sees real movement. Only the
  left button and the wheel go with it. The right button would open the
  browser's own menu and the middle one pastes the X selection. Nothing is
  pressed over the browser's toolbar, the top of the screen, which the pointer
  is kept below.
- No key goes to the X server. A key is typed into the session's tab through
  the browser's automation channel, as the live view and the agent type. A key
  sent that way reaches the page and never the browser, so no shortcut of the
  browser's can be pressed. Through the X server, with the toolbar there to
  take the focus, Tab alone walks into it, and from there the keys this view
  allows open the browser's own windows (tests/vnc_test.py shows it). Shift
  stays out of the X server too, so a click is never a Shift-click: a key the
  X server delivers while the automation channel types breaks the typed key
  in two, and its second half is lost.
- The keys are the live view's: printable ones, Enter, Tab, Backspace, Delete,
  the arrows, Home, End, Escape and Shift, and Control with a or z. A Mac's
  Command is taken as Control. noVNC sends the left Command as Alt, so the
  page (static/vnc.js) sends Command with a, c, x, v or z as Control itself,
  and Meta, the right Command, is Control here. Every other chord and key is
  dropped.
- Copy, cut and paste are the session's own (clipboard.py): Control with c, x
  or v, and the Insert and Shift+Delete forms, are done by the service on the
  session's clipboard and never reach the browser as keys. Nothing crosses
  between the person's own clipboard and the browser's.
- Every run of typing and every paste is masked in what the agent reads, as
  the person sent it (handoff.Typed), whatever field the page gave it, and the
  field each character goes into is watched (watch_focus).
- Cut text, the VNC clipboard, is dropped, and the X server is started sending
  none.
- The encodings the page asks for are cut to the ones this view carries, which
  leaves the X server sending and expecting nothing else. A message of any
  other kind ends the socket.
- The core's secret sweep runs before each click, Enter, space, copy, cut and paste.
  One that fails drops what it guards, and the person is told.
- What the person is told (say) goes to their page as a text message on the same
  socket. RFB has no message for it. static/vnc.js takes the text messages before
  noVNC, which reads the binary ones.
- No pixels that show a secret the agent typed. What the X server sends is the
  screen, as the live view's frames are. While the session holds a typed
  secret, each piece read from the X server goes to the person only after a
  look at what the tabs show that began after the piece was read, and so after
  its pixels were drawn (clear_to_show). A look that finds one ends the handoff
  as failed, and nothing more is sent. RFB cannot leave a piece out, so one a
  look could not clear, a tab being mid-load, is held until a look can.
- A view claimed from the address that asked for it may be the agent's own.
  Its screen is held to the agent's own screenshot rule for what a person
  typed before the claim, looked at the same way (handoff_shown.Earlier).

A person who gets past all of that still has a browser under the image's
policies (vnc-policies.json: no developer tools, no file dialogs, no file:
pages, no about:config), every load of which goes through the session's Guard,
whichever window it is in (browser.headed_options).
"""

import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import struct
import tempfile
import time
from typing import Any

from aiohttp import WSCloseCode, WSMsgType, web

from . import clipboard, handoff
from .base import ApiError, log, log_line
from .browser import HEADED_CLOSE_S, KILLED_S, holder, launch_headed, taken
from .handoff_settings import NOVNC_DIR
from .handoff_view import UNCHECKED, View


# The person's page and the files it loads.
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


# The X server's screen, which is the browser window's size: Playwright's
# viewport, 1280 by 720, under the 85 pixels of Firefox's toolbar. The headless
# browser gives a page the same window, one pixel taller.
SCREEN = (1280, 805)


# The least memory the container must have free for a VNC handoff to start, in
# megabytes: an X server and a second browser, measured at about 1070 MiB under
# emulation and estimated at 550 on the machine it runs on.
HEADROOM_MB = 900


# The first X display number tried.
DISPLAY_FIRST = 100


# Seconds the X server has to start, and to stop before it is killed.
X_START_S = 10


X_STOP_S = 3


# Seconds the person's socket, and then the page's load, have to let go when the view closes.
LET_GO_S = 2


# Seconds open() waits for the page's one load in the headed browser. A load
# still going then goes on under the person's eyes.
LOAD_S = 20


# Seconds the session has to move back to the headless browser when the view closes.
MOVE_S = 10


# The longest the view's teardown takes, each of its steps at its bound: the
# socket and the load let go, the session moves back, the headed browser
# closes or is killed, the X server stops or is killed. A handoff's end waits
# handoff.VIEW_CLOSE_S for it, and holds the agent out for that long. This is
# kept under it, so the agent is never let in while the session is moving.
TEARDOWN_S = 2 * LET_GO_S + MOVE_S + HEADED_CLOSE_S + KILLED_S + X_STOP_S
if TEARDOWN_S >= handoff.VIEW_CLOSE_S:
    raise RuntimeError(
        "the VNC view's teardown can take %ds, and a handoff's end waits %ds"
        % (TEARDOWN_S, handoff.VIEW_CLOSE_S)
    )


# Seconds one key has to reach the page.
KEY_S = 5


# Seconds between two looks for a typed secret, while a tab cannot be read.
RELOOK_S = 0.2


# The most bytes of cut text skipped in one message. A longer one ends the socket.
CUT_MAX = 256 * 1024


# How many bytes are read from the X server at a time.
CHUNK = 64 * 1024


# -- memory -------------------------------------------------------------------------


def _number(path):
    try:
        with open(path, encoding="ascii") as f:
            return int(f.read().split()[0])
    except (OSError, ValueError, IndexError):  # no such file, or "max"
        return None


def _field(path, name):
    """The value of one "name value" line of a file, or None."""
    try:
        with open(path, encoding="ascii") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0].rstrip(":") == name:
                    return int(parts[1])
    except (OSError, ValueError):
        pass
    return None


def headroom_mb():
    """The memory the container has left, in megabytes, or None when it cannot be read.

    Under a memory limit it is the limit less what the container's group holds,
    not counting the file cache the kernel gives back when asked. With no
    limit it is what the machine has available."""
    limit = _number("/sys/fs/cgroup/memory.max")
    used = _number("/sys/fs/cgroup/memory.current")
    if limit is not None and used is not None:
        cache = _field("/sys/fs/cgroup/memory.stat", "inactive_file") or 0
        return max(0, limit - used + cache) // (1 << 20)
    available = _field("/proc/meminfo", "MemAvailable")  # in kB
    return available // 1024 if available is not None else None


def short_of_memory():
    """Why there is too little memory for a VNC handoff, in words, or None. Memory that
    cannot be read is too little: the view starts a second browser only where
    it knows there is room for one."""
    free = headroom_mb()
    if free is None:
        return (
            "the VNC view needs %d MB of memory free, and the service cannot read how much it has: "
            "neither its cgroup's memory files nor /proc/meminfo answered; the live view is `live`"
            % HEADROOM_MB
        )
    if free < HEADROOM_MB:
        return (
            "the VNC view needs %d MB of memory free for its X server and browser, and the service has "
            "%d; the live view is `live`" % (HEADROOM_MB, free)
        )
    return None


# -- the X server -------------------------------------------------------------------


# The display numbers this service's X servers hold.
displays: set[int] = set()


def free_display():
    """An X display number nothing holds."""
    n = DISPLAY_FIRST
    while n in displays or os.path.exists("/tmp/.X11-unix/X%d" % n) or os.path.exists("/tmp/.X%d-lock" % n):
        n += 1
    return n


def write_authority(path, number):
    """Write an X authority file at path, readable by the service's user alone, with a
    new MIT-MAGIC-COOKIE-1 for display number on any host: the file an X
    server reads with -auth and a client with XAUTHORITY."""

    def counted(data):
        return len(data).to_bytes(2, "big") + data

    # FamilyWild, 0xFFFF: the entry is for the display, whatever name the client knows the host by.
    entry = (0xFFFF).to_bytes(2, "big") + counted(b"") + counted(b"%d" % number)
    entry += counted(b"MIT-MAGIC-COOKIE-1") + counted(secrets.token_bytes(16))
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR), "wb") as f:
        f.write(entry)


class XServer:
    """One Xtigervnc: an X server whose screen is served as RFB on a unix socket.

    The socket is in a directory of its own that only the service's user can
    enter, so reaching it takes the service's uid, and the handoff port is the
    only way in from outside. -rfbport -1 and the two -nolisten leave it no TCP
    port and no abstract socket: -rfbunixpath alone still listens on TCP 5900
    plus the display number. It asks for no password (-SecurityTypes None),
    since the door has already checked the person, and sends no clipboard out.

    The X socket itself is in /tmp/.X11-unix, where X puts it, open to every
    user. So the server takes an X client only with its cookie (-auth), 16
    random bytes in a file in the same private directory, which the headed
    browser is pointed at (XAUTHORITY). Without -auth an X server takes any
    client on its own machine."""

    def __init__(self):
        self.number = 0
        self.dir: str | None = None
        self.proc: asyncio.subprocess.Process | None = None

    @property
    def display(self):
        return ":%d" % self.number

    @property
    def socket(self):
        return os.path.join(self.dir or "", "rfb.sock")

    @property
    def authority(self):
        """The file that holds the X server's cookie."""
        return os.path.join(self.dir or "", "Xauthority")

    def arguments(self):
        """What Xtigervnc is started with, after its name and the screen's depth."""
        return [
            self.display,
            "-geometry",
            "%dx%d" % SCREEN,
            "-rfbunixpath",
            self.socket,
            "-rfbport",
            "-1",
            "-nolisten",
            "tcp",
            "-nolisten",
            "local",
            "-SecurityTypes",
            "None",
            "-SendCutText=0",
            "-SendPrimary=0",
            "-AcceptSetDesktopSize=0",
            "-auth",
            self.authority,
        ]

    async def start(self):
        self.number = free_display()
        displays.add(self.number)
        # mkdtemp makes it with mode 0700, whatever the umask.
        self.dir = tempfile.mkdtemp(prefix="rynocrawl-vnc-")
        write_authority(self.authority, self.number)
        with open(os.path.join(self.dir, "x.log"), "wb") as out:
            self.proc = await asyncio.create_subprocess_exec(
                "Xtigervnc",
                "-depth",
                "24",
                *self.arguments(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=out,
            )
        want = (self.socket, "/tmp/.X11-unix/X%d" % self.number)
        until = time.monotonic() + X_START_S
        while not all(os.path.exists(p) for p in want):
            if self.proc.returncode is not None or time.monotonic() > until:
                raise RuntimeError("the X server did not start: %s" % self.said())
            await asyncio.sleep(0.1)

    def said(self):
        """The last of what the X server wrote, for the log."""
        try:
            with open(os.path.join(self.dir or "", "x.log"), encoding="utf-8", errors="replace") as f:
                return " ".join(f.read()[-600:].split()) or "nothing"
        except OSError:
            return "nothing"

    async def stop(self):
        """Stop it and remove what it left. Safe to call more than once."""
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), X_STOP_S)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        if self.dir is not None:
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir = None
        if self.number:
            # A killed X server leaves its socket and its lock.
            for path in ("/tmp/.X11-unix/X%d" % self.number, "/tmp/.X%d-lock" % self.number):
                with contextlib.suppress(OSError):
                    os.unlink(path)
            displays.discard(self.number)
            self.number = 0


# -- keys ---------------------------------------------------------------------------


SHIFTS = (0xFFE1, 0xFFE2)


CONTROLS = (0xFFE3, 0xFFE4)


# Alt, and the keys X also calls Meta, Super and Hyper: the Windows key and a Mac's Command.
ALTS = (0xFFE9, 0xFFEA)


METAS = (0xFFE7, 0xFFE8, 0xFFEB, 0xFFEC, 0xFFED, 0xFFEE)


# Keys that only change what the next key makes, which arrives as its own
# keysym: Caps Lock, Shift Lock, Num Lock, Scroll Lock, AltGr and Mode switch.
LOCKS = (0xFFE5, 0xFFE6, 0xFF7F, 0xFF14, 0xFE03, 0xFF7E)


# The keys with a name that reach the page, by keysym, as Playwright names
# them. 0xFE20 is the Tab a keyboard sends with Shift held.
NAMED = {
    0xFF0D: "Enter",
    0xFF8D: "Enter",  # the keypad's
    0xFF09: "Tab",
    0xFE20: "Tab",
    0xFF08: "Backspace",
    0xFFFF: "Delete",
    0xFF51: "ArrowLeft",
    0xFF52: "ArrowUp",
    0xFF53: "ArrowRight",
    0xFF54: "ArrowDown",
    0xFF50: "Home",
    0xFF57: "End",
    0xFF1B: "Escape",
}


# The keypad's printable keys.
KEYPAD = {0xFF80: " ", 0xFFBD: "=", **{0xFFAA + i: c for i, c in enumerate("*+,-./0123456789")}}


# Control with one of these reaches the page: select all, and undo.
CHORDS = "az"


# Insert, which types nothing and is a key only in the clipboard's chords.
INSERT = 0xFF63


def legacy_keysyms():
    """The keysyms X had for a character before it took Unicode's, each to its
    character. noVNC sends these for the characters in its table, which is read
    here from the copy the image serves, so the two agree. Empty without it."""
    found: dict[int, str] = {}
    try:
        with open(os.path.join(NOVNC_DIR, "core", "input", "keysymdef.js"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return found
    for point, keysym in re.findall(r"^\s*0x([0-9a-fA-F]{4,6}):\s*0x([0-9a-fA-F]{3,8}),", text, re.M):
        char = chr(int(point, 16))
        if char.isprintable():
            found.setdefault(int(keysym, 16), char)
    return found


LEGACY = legacy_keysyms()


def char_of(keysym):
    """The one printable character a keysym types, or None."""
    if 0x20 <= keysym <= 0x7E or 0xA0 <= keysym <= 0xFF:
        return chr(keysym)
    if keysym in KEYPAD:
        return KEYPAD[keysym]
    if 0x01000000 <= keysym <= 0x0110FFFF:
        point = keysym & 0xFFFFFF
        if 0xD800 <= point <= 0xDFFF:
            return None
        char = chr(point)
        return char if char.isprintable() else None
    return LEGACY.get(keysym)


def keyed(keysym, shift=False, control=False, alt=False, meta=False):
    """What a key pressed in the person's browser does: ("type", a character),
    ("press", a key as Playwright names it), ("clip", copy, cut or paste) for the
    session's own clipboard, or None for a key that is dropped. The allowlist,
    and the only way a key reaches the page.

    Meta is taken as Control, since the browser, on Linux, does nothing for Meta.
    On a Mac the page sends Command as Control itself (static/vnc.js), so Meta
    comes from another keyboard's Windows key."""
    if alt:
        return None
    main = control or meta
    name = "Insert" if keysym == INSERT else NAMED.get(keysym)
    char = char_of(keysym)
    if name is not None or char is not None:
        held = ("Control+" if main else "") + ("Shift+" if shift else "")
        op = clipboard.chord(held + (name or char or ""))
        if op is not None:
            return ("clip", op)
    if main:
        if char is not None and not shift and char.lower() in CHORDS:
            return ("press", "Control+" + char.lower())
        return None
    if name is not None and keysym != INSERT:
        return ("press", ("Shift+" if shift or keysym == 0xFE20 else "") + name)
    return ("type", char) if char is not None else None


# -- the pointer --------------------------------------------------------------------


# RFB's button mask: the left button, and the wheel up, down, left and right.
LEFT = 0x01


WHEEL = 0x08 | 0x10 | 0x20 | 0x40


def pointed(mask, x, y, held, top):
    """A pointer event as the X server is given it: (mask, x, y). held is the mask it
    was last given, and top the first row of the screen below the browser's
    toolbar.

    Only the left button and the wheel pass. Over the toolbar the pointer is
    held at the page's top edge and nothing is pressed or turned there, so no
    event lands on the toolbar. A button already down stays down until its
    release, wherever that comes: a drag that leaves the page still ends."""
    mask &= LEFT | WHEEL
    x = min(max(x, 0), SCREEN[0] - 1)
    y = min(y, SCREEN[1] - 1)
    if y < top:
        y = top
        mask &= held & LEFT
    return mask, x, y


# -- the RFB stream -----------------------------------------------------------------


class Malformed(Exception):
    """What the person's browser sent is not RFB this view carries."""


# The one version and the one security type the handshake may name.
VERSION = b"RFB 003.008\n"


SECURITY_NONE = 1


# The encodings the X server may be asked for: raw, copy, RRE, Hextile, Zlib,
# Tight and ZRLE, with LastRect and the ten compression levels. Left out: the
# JPEG quality levels, with which Tight sends JPEGs that noVNC draws from data:
# URLs, which the door's Content-Security-Policy refuses; the cursor, the same
# way; and each extension that would have the X server take a message this
# view does not read, such as its own key events, its clipboard and a change of
# screen size.
ENCODINGS = frozenset((0, 1, 2, 5, 6, 7, 16, -224, *range(-256, -246)))


class Stream:
    """The RFB a person's browser sends, read as it arrives. feed() takes bytes and
    gives what they held, in order:

      ("raw", bytes)              to pass to the X server as it is
      ("key", down, keysym)       a key, which is never passed as it is
      ("pointer", mask, x, y)     a pointer event, to be filtered
      ("cut", length)             cut text, dropped

    It raises Malformed for a handshake that is not VERSION with no security, a
    message of a kind it does not know, or cut text past CUT_MAX. After that
    the stream cannot be read on."""

    def __init__(self):
        self.buffer = bytearray()
        self.state = "version"
        self.skip = 0  # bytes of cut text still to drop

    def feed(self, data):
        self.buffer += data
        out: list[tuple] = []
        while self._step(out):
            pass
        return out

    def _take(self, n):
        if len(self.buffer) < n:
            return None
        taken = bytes(self.buffer[:n])
        del self.buffer[:n]
        return taken

    def _step(self, out):
        """Read one piece off the buffer into out. False when it holds less than one."""
        if self.skip:
            n = min(self.skip, len(self.buffer))
            del self.buffer[:n]
            self.skip -= n
            return bool(n) and not self.skip
        if self.state != "messages":
            return self._greeting(out)
        if not self.buffer:
            return False
        read = self.MESSAGES.get(self.buffer[0])
        if read is None:
            raise Malformed("a message of type %d" % self.buffer[0])
        return read(self, out)

    def _greeting(self, out):
        """The handshake's three pieces: the version, the security type, and the flag
        that says whether the screen is shared."""
        got = self._take(len(VERSION) if self.state == "version" else 1)
        if got is None:
            return False
        if self.state == "version":
            if got != VERSION:
                raise Malformed("the handshake names a version that is not RFB 3.8")
            self.state = "security"
        elif self.state == "security":
            if got[0] != SECURITY_NONE:
                raise Malformed("the handshake asks for security type %d" % got[0])
            self.state = "init"
        else:
            # Shared: a second socket, after a reload, takes the screen as the first leaves.
            got = b"\x01"
            self.state = "messages"
        out.append(("raw", got))
        return True

    def _passed(self, out, length):
        """A message of a fixed length that goes to the X server as it is."""
        got = self._take(length)
        if got is None:
            return False
        out.append(("raw", got))
        return True

    def _pixel_format(self, out):
        return self._passed(out, 20)

    def _update_request(self, out):
        return self._passed(out, 10)

    def _encodings(self, out):
        if len(self.buffer) < 4:
            return False
        (count,) = struct.unpack(">H", self.buffer[2:4])
        got = self._take(4 + 4 * count)
        if got is None:
            return False
        kept = [e for e in struct.unpack(">%di" % count, got[4:]) if e in ENCODINGS]
        out.append(("raw", struct.pack(">BxH%di" % len(kept), 2, len(kept), *kept)))
        return True

    def _key(self, out):
        got = self._take(8)
        if got is None:
            return False
        down, keysym = struct.unpack(">xBxxI", got)
        out.append(("key", bool(down), keysym))
        return True

    def _pointer(self, out):
        got = self._take(6)
        if got is None:
            return False
        out.append(("pointer", *struct.unpack(">xBHH", got)))
        return True

    def _cut(self, out):
        got = self._take(8)
        if got is None:
            return False
        # The extended clipboard writes its length as a negative number.
        length = abs(struct.unpack(">4xi", got)[0])
        if length > CUT_MAX:
            raise Malformed("cut text of %d bytes" % length)
        self.skip = length
        out.append(("cut", length))
        return True

    # The messages a viewer sends, by their first byte: SetPixelFormat,
    # SetEncodings, FramebufferUpdateRequest, KeyEvent, PointerEvent and
    # ClientCutText. There are others, each an extension, and none is read.
    MESSAGES = {0: _pixel_format, 2: _encodings, 3: _update_request, 4: _key, 5: _pointer, 6: _cut}


def pointer_event(mask, x, y):
    return struct.pack(">BBHH", 5, mask, x, y)


# -- the view -----------------------------------------------------------------------


# The views that hold an X server and a headed browser, from open() to the end of their teardown.
running: set["Vnc"] = set()


class Vnc(View):
    """The session in a headed browser of its own, on an X server of its own, which the
    person's page shows and drives as RFB."""

    name = "vnc"
    chrome = True

    # The page the door serves at /h/<id>, and the files it loads: its own from
    # STATIC_DIR at /static/<name>, and noVNC's library at /static/vnc/novnc/...
    html = "vnc.html"
    assets = ("vnc.js", "vnc.css") + handoff.PAGE_ASSETS
    static_dir = STATIC_DIR
    trees = {"novnc": NOVNC_DIR}

    # What noVNC sends is small: keys, pointer events and requests for the
    # screen, a few thousand bytes a message at most.
    msg_max = 64 * 1024

    def __init__(self, session, sweep):
        super().__init__(session, sweep)
        self.ended: str | None = None  # the end close() was given
        self.x: XServer | None = None
        self.headed: Any = None  # the headed browser, a browser.Headed
        self.loading: asyncio.Task | None = None  # the page's one load in the headed browser
        self.top = SCREEN[1] - 1  # the first row below the browser's toolbar, once open() has read it
        self.carrying: tuple[asyncio.Task, ...] = ()  # the tasks carrying the person's socket
        self.said = asyncio.Event()  # set when notes has something to send
        self.idle = asyncio.Event()  # set while no socket is served
        self.idle.set()
        self.closing: asyncio.Task | None = None  # the teardown, once close() has started it
        self.hidden = False  # a secret the agent typed came into view: nothing more goes out
        self.typed = handoff.Typed(session)  # what the person typed, masked for the agent
        self.focus: Any = None  # (frame, field) the last character went into (handoff.watch_focus)
        self.failing: set[asyncio.Task] = set()  # the end that began, held until it is done
        # The person's keyboard and pointer, as their browser last said.
        self.down: set[int] = set()  # the modifier keys held
        self.held = 0  # the button mask the X server was last given
        self.at = (0, 0)  # where its pointer is
        # Counts, for the closing log line.
        self.keys = self.pointers = self.dropped = 0

    # -- the View interface ----------------------------------------------------

    @classmethod
    def refusal(cls, replacing=None):
        # Every live VNC handoff counts, one whose link is not yet claimed
        # too: it will want its X server and browser when it is. The session's
        # own unclaimed one does not, since the new link ends it.
        live = [h for h in handoff.live_handoffs(cls.name) if h is not replacing]
        if len(live) >= handoff.HANDOFF_VNC_MAX:
            return (
                "the VNC view is in use: at most %d run at once (HANDOFF_VNC_MAX). Wait for it to "
                "end, or use the live view, `live`" % handoff.HANDOFF_VNC_MAX
            )
        return short_of_memory()

    async def open(self):
        s = self.session
        if s.closed or not s.alive():
            raise ApiError(410, "the session is closed; open another")
        s.page()  # a 409 when no tab is open
        # Asked again: the link may have waited minutes for its claim.
        short = short_of_memory()
        if short:
            raise ApiError(503, short)
        # And the cap, among the views that hold an X server, with no await
        # between the count and this view taking its place.
        if len(running) >= handoff.HANDOFF_VNC_MAX:
            raise ApiError(503, "the VNC view is in use: at most %d run at once" % handoff.HANDOFF_VNC_MAX)
        running.add(self)
        self.x = XServer()
        await self.x.start()
        self.headed = await launch_headed(self.x.display, s.guard.port, self.x.authority)
        url = await s.move(self.headed.browser, headed=True)
        self.top = await toolbar_height(s.page())
        if url:
            # The one load, of the page the session was on. A slow one goes on
            # while the person watches it.
            self.loading = asyncio.ensure_future(s.reload(url))
            self.loading.add_done_callback(taken)
            await asyncio.wait({self.loading}, timeout=LOAD_S)
        log.info("session %s: VNC view open on display %s", s.tag, self.x.display)

    async def serve(self, ws: web.WebSocketResponse) -> None:
        x = self.x
        if self.ended is not None or x is None or not self.idle.is_set():
            await hang_up(ws, "the handoff has ended" if self.ended else "the view is not open")
            return
        self.idle.clear()
        writer = None
        try:
            reader, writer = await asyncio.open_unix_connection(x.socket)
            out = asyncio.ensure_future(self.to_person(reader, ws))
            back = asyncio.ensure_future(self.from_person(ws, writer))
            notes = asyncio.ensure_future(self.tell_person(ws))
            self.carrying = (out, back, notes)
            try:
                if self.ended is None:
                    await asyncio.wait(self.carrying, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (out, back, notes):
                    task.cancel()
                tag = self.session.tag
                for result in await asyncio.gather(out, back, notes, return_exceptions=True):
                    if isinstance(result, Malformed):
                        log.warning("session %s: the VNC view's socket was closed: %s", tag, result)
                    elif isinstance(result, Exception) and not isinstance(result, ConnectionError):
                        log.info("session %s: the VNC view's socket ended: %s", tag, log_line(result))
        finally:
            self.carrying = ()
            self.typed.end()
            if writer is not None:
                await self.let_go(writer)
            await hang_up(ws, "the view closed")
            self.idle.set()

    async def close(self, end):
        if self.closing is None:
            self.ended = end
            self.closing = asyncio.ensure_future(self.teardown(end))
        # Shielded: the X server and the browser are stopped even when the
        # caller stops waiting for it.
        await asyncio.shield(self.closing)

    async def teardown(self, end):
        s = self.session
        # No key or click reaches the page from here on.
        for task in self.carrying:
            task.cancel()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.idle.wait(), LET_GO_S)
        # What was typed is masked by now whether or not serve() got to its end:
        # the agent reads the session from here on.
        self.typed.end()
        if self.loading is not None and not self.loading.done():
            self.loading.cancel()
            await asyncio.wait({self.loading}, timeout=LET_GO_S)
        try:
            if s.headed is not None and (not s.closed or s.account):
                # Back to the headless browser, with what the person left. A session
                # that is closing keeps its cookies only for a named account.
                try:
                    async with asyncio.timeout(MOVE_S):
                        await s.move(await holder.ensure(), headed=False)
                except Exception as exc:
                    # Its context goes with the headed browser, and the session with it.
                    log.warning("session %s: it could not be moved back: %s", s.tag, log_line(exc))
        finally:
            headed, self.headed = self.headed, None
            x, self.x = self.x, None
            try:
                if headed is not None:
                    await headed.close()
            finally:
                try:
                    if x is not None:
                        await x.stop()
                finally:
                    running.discard(self)
        log.info(
            "session %s: VNC view closed (%s): %d keys, %d pointer events, %d dropped",
            s.tag,
            end,
            self.keys,
            self.pointers,
            self.dropped,
        )

    def url(self):
        page = self.session.current
        if page is None or page.is_closed() or not page.url.startswith(("http://", "https://")):
            return None
        return page.url

    # -- the bridge ------------------------------------------------------------

    async def to_person(self, reader, ws):
        """What the X server sends, to the person's page as it is: the screen. Each piece
        waits for clear_to_show()."""
        while True:
            data = await reader.read(CHUNK)
            if not data or not await self.clear_to_show():
                return
            await ws.send_bytes(data)

    async def clear_to_show(self):
        """Whether what was read from the X server before now may go to the person: no
        tab shows a secret the agent typed, and, for a view claimed from the
        agent's own address, none shows what a person typed before the claim
        where the agent's own screenshot is refused for it (handoff.withheld).
        With no secret in the session, and nothing recorded at the claim, this asks
        the page nothing.

        The look begins after the piece was read, so after the screen it holds
        was drawn. One that finds a secret ends the handoff as failed, as the
        core's own watch does, and nothing more is sent. One that could not read
        a tab, mid-load, is taken again: the piece waits, since the stream
        cannot go on without it."""
        s = self.session
        while not self.hidden and self.ended is None:
            if await handoff.withheld(s, self.earlier, strict=True, chrome=self.chrome) is None:
                return True
            why = await handoff.withheld(s, self.earlier, strict=False, chrome=self.chrome)
            if why is not None:
                self.hidden = True
                log.warning("session %s: VNC view: a typed secret came into view; ending", s.tag)
                held = s.handoff()
                if held is not None:
                    held.error = why
                # A task of its own: the end closes this view, which waits for
                # the socket this piece is part of.
                task = asyncio.ensure_future(held.end("failed") if held is not None else self.close("failed"))
                self.failing.add(task)
                task.add_done_callback(self.failing.discard)
                return False
            await asyncio.sleep(RELOOK_S)
        return False

    def say(self, text):
        super().say(text)
        self.said.set()

    async def tell_person(self, ws):
        """Send the person's page what say() was given, as it comes, and first what an earlier
        socket left unsent."""
        while True:
            self.said.clear()
            while self.notes:
                await ws.send_str(json.dumps({"t": "note", "text": self.notes.popleft()}))
            await self.said.wait()

    async def from_person(self, ws, writer):
        """What the person's page sends, read and filtered, to the X server or the page."""
        stream = Stream()
        async for msg in ws:
            if msg.type != WSMsgType.BINARY:
                raise Malformed("a message that is not binary")
            for event in stream.feed(msg.data):
                if self.ended is not None:
                    return
                kind = event[0]
                if kind == "raw":
                    writer.write(event[1])
                elif kind == "key":
                    await self.key(event[1], event[2])
                elif kind == "pointer":
                    await self.pointer(writer, event[1], event[2], event[3])
                else:
                    self.dropped += 1
            await writer.drain()

    async def key(self, down, keysym):
        """One key from the person, none of which the X server is given. A modifier is
        kept for the key it is held with. Any other key that keyed() allows is
        typed into the session's tab, and the rest are dropped."""
        self.last_input = time.monotonic()
        if keysym in SHIFTS + CONTROLS + ALTS + METAS:
            if down:
                self.down.add(keysym)
            else:
                self.down.discard(keysym)
            return
        if keysym in LOCKS or not down:
            return
        held = self.down
        what = keyed(
            keysym,
            shift=any(k in held for k in SHIFTS),
            control=any(k in held for k in CONTROLS),
            alt=any(k in held for k in ALTS),
            meta=any(k in held for k in METAS),
        )
        page = self.session.current
        if what is None or page is None or page.is_closed():
            self.dropped += 1
            return
        how, key = what
        if how == "type" and not self.typed.room():
            self.dropped += 1  # no more typing can be masked, so none is passed on
            return
        try:
            async with asyncio.timeout(KEY_S + handoff.SWEEP_S):
                if await self.pressed(page, how, key):
                    self.keys += 1
        except Exception as exc:  # the tab closed, or went with a navigation
            self.dropped += 1
            log.info("session %s: a key did not reach the page: %s", self.session.tag, log_line(exc))

    async def pressed(self, page, how, key):
        """Send one allowed key to page, masked first as what the person typed. False when
        the sweep that guards it failed, and it was dropped."""
        if how == "type":
            # A space presses a focused button as a click does.
            if key == " " and not await self.swept("space"):
                return False
            await self.watch(page)
            self.typed.insert(key)
            await page.keyboard.type(key)
            return True
        shift = key.startswith("Shift+")
        self.typed.key(key.removeprefix("Shift+") if how == "press" else key, shift)
        if how == "clip":
            return await self.clip(page, key)
        # Enter sends a form.
        if key.endswith("Enter") and not await self.swept("Enter"):
            return False
        await page.keyboard.press(key)
        return True

    async def watch(self, page):
        """Have the field the next character goes into watched (handoff.watch_focus), as
        the live view does. A page may move the focus after any key, as a code's
        one-character boxes do, so this is asked before each character: one
        question to the page while the focus stays where it was. When the
        focus cannot be read the next character tries again, and the run is
        masked either way."""
        try:
            if not await handoff.still_focused(self.focus):
                self.focus = None
                self.focus = await asyncio.wait_for(handoff.watch_focus(self.session, page), KEY_S)
        except Exception as exc:
            log.debug("session %s: VNC view: the focus was not read: %s", self.session.tag, log_line(exc))

    async def clip(self, page, op):
        """Copy, cut or paste on the session's own clipboard. The sweep runs first, so a
        password the person typed is known before it could be copied or pasted to
        where the agent reads it. What was done shows on the screen."""
        if not await self.swept(op):
            return False
        pasting = self.session.clipboard if op == "paste" else ""
        if pasting:
            await self.watch(page)
        said = await clipboard.run(self.session, page, op, person=True)
        if pasting and said.startswith(clipboard.PASTED):
            # What the person pastes is masked as what they type is.
            self.typed.paste(pasting)
        return True

    async def pointer(self, writer, mask, x, y):
        """One pointer event from the person, to the X server as pointed() allows it."""
        self.last_input = time.monotonic()
        allowed, x, y = pointed(mask, x, y, self.held, self.top)
        if allowed != mask:
            self.dropped += 1
        if allowed & LEFT and not self.held & LEFT:
            # A click may move to another field, or the caret in this one.
            self.typed.end()
            if not await self.swept("click"):
                allowed &= ~LEFT
        writer.write(pointer_event(allowed, x, y))
        self.held, self.at = allowed, (x, y)
        self.pointers += 1

    async def swept(self, what):
        """Run the core's secret sweep before what: a click, Enter, space, copy, cut or paste.
        False, with the person told, when it failed, and what it guards is dropped: nothing
        is sent on unread."""
        try:
            await self.sweep()
        except Exception as exc:
            self.dropped += 1
            log.warning("session %s: an input was dropped, unswept: %s", self.session.tag, log_line(exc))
            self.say(UNCHECKED % what)
            return False
        return True

    async def let_go(self, writer):
        """Release the button the person's socket left held in the X server, and close its end."""
        with contextlib.suppress(Exception):
            if self.held & LEFT:
                writer.write(pointer_event(0, *self.at))
            await asyncio.wait_for(writer.drain(), X_STOP_S)
        self.held = 0
        self.down.clear()
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), X_STOP_S)


async def toolbar_height(page):
    """The height of the browser's toolbar above page, a blank tab, in screen pixels: the
    first row of the screen that is the page's. Read from the tab before it
    loads anything, so it is the browser's word and no page's."""
    top, left, width = await page.evaluate(
        "() => [window.mozInnerScreenY, window.screenX, window.outerWidth]"
    )
    if not (isinstance(top, (int, float)) and 0 < top < SCREEN[1] / 2 and left == 0):
        raise ApiError(502, "the headed browser's window is not where the view expects it")
    if width != SCREEN[0]:
        log.warning("the headed browser's window is %s wide, and the X screen %d", width, SCREEN[0])
    return math.ceil(top)


async def hang_up(ws, why):
    with contextlib.suppress(Exception):
        await asyncio.wait_for(ws.close(code=WSCloseCode.GOING_AWAY, message=why.encode()), X_STOP_S)
