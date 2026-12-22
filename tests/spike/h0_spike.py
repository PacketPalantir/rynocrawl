"""The handoff spike (H0): what the handoff's design assumed, measured
in the image with no network. tests/spike/h0.sh runs each step:

  memory        a headed browser under Xtigervnc beside the headless one: RSS,
                PSS, processes and threads, and the cgroup's own counts
  xserver       Xtigervnc's version and sockets: RFB on a unix socket, no TCP
  keys          browser shortcuts through Juggler's keyboard (the live view)
                and through the X server (the VNC view), on a local page
  typing        typing, clicks and moves through VNC, with no window manager
  fingerprint   what a local page reads, headless and under each X server
  policies      the browser policies, each tried where it should hold

Every page is served on 127.0.0.1 inside the container. Each step prints its
findings and writes them, with any screenshots, under OUT. DATA_DIR is under
OUT too, so every step, in either image, presents the same identity.
"""

import asyncio
import contextlib
import json
import os
import struct
import sys
import tempfile
import time
import zlib
from typing import Any

OUT = os.environ.get("OUT", "/tmp/h0-out")
os.environ.setdefault("DATA_DIR", os.path.join(OUT, "data"))
os.makedirs(os.path.join(os.environ["DATA_DIR"], "sites"), exist_ok=True)
SERVICE_DIR = os.path.dirname(os.path.abspath(os.environ.get("SERVICE_FILE", "/app/service.py")))
sys.path.insert(0, SERVICE_DIR)

from aiohttp import web
from camoufox.async_api import AsyncNewBrowser
from camoufox.pkgman import camoufox_path
from playwright.async_api import async_playwright

from rynocrawl import browser as rbrowser
from rynocrawl import handoff_settings

# The image: the default, the -vnc variant, or either with Xvfb added for the
# spike alone (see h0.sh).
VARIANT = ("vnc" if os.path.exists("/usr/bin/Xtigervnc") else "default") + (
    "-xvfb" if os.path.exists("/usr/bin/Xvfb") else ""
)
DISPLAY_NUM = 99
RFB_SOCK = "/tmp/h0-vnc/rfb.sock"
SECRET = os.path.join(tempfile.gettempdir(), "h0-secret.txt")
SECRET_TEXT = "h0-secret-marker"


# What keys.html and type.html show, read in page.evaluate's isolated world.
KEYS_STATE = """() => ({...JSON.parse(document.documentElement.dataset.log || '{}'), url: location.href,
  focused: document.hasFocus(), active: document.activeElement ? document.activeElement.id : null,
  vis: document.visibilityState, dpr: devicePixelRatio, iw: innerWidth, fs: !!document.fullscreenElement})"""
TYPE_STATE = """() => ({...JSON.parse(document.documentElement.dataset.log || '{}'),
  value: document.getElementById('t').value, focused: document.hasFocus(),
  inner: [window.mozInnerScreenX, window.mozInnerScreenY]})"""


async def reading(page):
    """fp.html's reading, once its script has written it."""
    await page.wait_for_selector("#out", state="attached", timeout=30000)
    return json.loads(await page.text_content("#out") or "{}")


def say(*parts):
    print(*parts, flush=True)


def write(name, data):
    with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)


# -- the fixture pages ---------------------------------------------------------


PAGES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pages")


def fixture_app():
    """The pages in pages/, each at /<name>."""
    app = web.Application()
    pages = {}
    for name in os.listdir(PAGES):
        with open(os.path.join(PAGES, name), encoding="utf-8") as f:
            pages["/" + name.removesuffix(".html")] = f.read()

    async def page(request):
        return web.Response(text=pages[request.path], content_type="text/html")

    for path in pages:
        app.router.add_get(path, page)
    return app


async def serve():
    runner = web.AppRunner(fixture_app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, "http://127.0.0.1:%d" % runner.addresses[0][1]


# -- browsers and X servers -----------------------------------------------------


# What headless Firefox gives a page and a headed one on GTK does not: no WebGL,
# and Firefox's own system colours. A headed browser launched with WebGL off
# and these colours reads as the headless one does (the fingerprint step's
# "matched" reading).
MATCH_COLOURS = {
    "ui.accentcolor": "#0060df",
    "ui.highlight": "#3399ff",
    "ui.selecteditem": "#3399ff",
    "ui.-moz-dialog": "#f0f0f0",
    "ui.-moz-dialogtext": "#000000",
}


def options(display=None, matched=False):
    """The service's own launch options, headless, or headed on display."""
    opts = rbrowser.launch_options()
    if display:
        opts = {**opts, "headless": False, "virtual_display": display}
    if matched:
        prefs = {**opts["firefox_user_prefs"], **MATCH_COLOURS}
        opts = {**opts, "firefox_user_prefs": prefs, "block_webgl": True, "i_know_what_im_doing": True}
    return opts


async def launch(pw, display=None, matched=False):
    return await AsyncNewBrowser(pw, **options(display, matched))


async def new_page(browser, url):
    """A context as a session makes one, less the Guard, and a page on url."""
    context = await browser.new_context(service_workers="block", accept_downloads=False)
    page = await context.new_page()
    await page.goto(url)
    return context, page


class XServer:
    """An X server the spike started: Xtigervnc with RFB on a unix socket, or Xvfb."""

    def __init__(self, kind, geometry, display=DISPLAY_NUM):
        self.kind, self.geometry, self.display = kind, geometry, ":%d" % display
        self.proc: asyncio.subprocess.Process | None = None
        self.log = os.path.join(OUT, "x.log")

    async def start(self):
        with open(self.log, "a", encoding="utf-8") as log:
            if self.kind == "xvnc":
                os.makedirs(os.path.dirname(RFB_SOCK), mode=0o700, exist_ok=True)
                proc = await asyncio.create_subprocess_exec(
                    "Xtigervnc",
                    "-geometry",
                    self.geometry,
                    "-depth",
                    "24",
                    "-rfbunixpath",
                    RFB_SOCK,
                    # -rfbunixpath alone leaves RFB on TCP 5900 plus the display
                    # number too, and the X server on an abstract socket that any
                    # process in the network namespace can reach.
                    "-rfbport",
                    "-1",
                    "-nolisten",
                    "local",
                    "-SecurityTypes",
                    "None",
                    "-nolisten",
                    "tcp",
                    "-SendCutText=0",
                    "-SendPrimary=0",
                    "-AcceptSetDesktopSize=0",
                    "-AlwaysShared",
                    self.display,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=log,
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    "Xvfb",
                    "-screen",
                    "0",
                    self.geometry + "x24",
                    "-nolisten",
                    "tcp",
                    self.display,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=log,
                )
        self.proc = proc
        want = ["/tmp/.X11-unix/X%s" % self.display[1:]] + ([RFB_SOCK] if self.kind == "xvnc" else [])
        until = time.monotonic() + 30
        while not all(os.path.exists(p) for p in want):
            if time.monotonic() > until or proc.returncode is not None:
                with open(self.log, encoding="utf-8") as f:
                    raise RuntimeError("%s did not start: %s" % (self.kind, f.read()[-800:]))
            await asyncio.sleep(0.2)
        return self

    @property
    def pid(self):
        return self.proc.pid if self.proc else 0

    async def stop(self):
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.proc.wait(), 10)
            if self.proc.returncode is None:
                self.proc.kill()
                await self.proc.wait()


# -- an RFB client, enough to look and to type ----------------------------------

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
    "Delete": 0xFFFF,
    "Backspace": 0xFF08,
    "Tab": 0xFF09,
    "Enter": 0xFF0D,
    "Escape": 0xFF1B,
    "ContextMenu": 0xFF67,
    "Equal": 0x3D,
    "Minus": 0x2D,
    **{"F%d" % n: 0xFFBE + n - 1 for n in range(1, 13)},
}


def keysyms(combo):
    """The keysyms of a Playwright key combination such as Control+Shift+KeyJ, modifiers first."""
    parts = combo.split("+")
    shifted = "Shift" in parts[:-1]
    out = [KEYSYMS[p] for p in parts[:-1]]
    last = parts[-1]
    if last.startswith("Key") and len(last) == 4:
        out.append(ord(last[3].upper() if shifted else last[3].lower()))
    elif last.startswith("Digit"):
        out.append(ord(last[5]))
    else:
        out.append(KEYSYMS[last])
    return out


class Rfb:
    """A VNC viewer over the unix socket: security None, raw pixels, 32 bits."""

    async def connect(self, path=RFB_SOCK):
        self.r, self.w = await asyncio.open_unix_connection(path)
        version = await self.r.readexactly(12)
        self.w.write(b"RFB 003.008\n")
        count = (await self.r.readexactly(1))[0]
        types = list(await self.r.readexactly(count))
        if 1 not in types:
            raise RuntimeError("the server offers security types %s and not None" % types)
        self.w.write(b"\x01")
        (result,) = struct.unpack(">I", await self.r.readexactly(4))
        if result:
            raise RuntimeError("security None refused")
        self.w.write(b"\x01")  # shared
        self.width, self.height = struct.unpack(">HH", await self.r.readexactly(4))
        await self.r.readexactly(16)
        (n,) = struct.unpack(">I", await self.r.readexactly(4))
        self.name = (await self.r.readexactly(n)).decode("latin-1")
        # 32 bits, depth 24, little-endian, true colour, R<<16 G<<8 B.
        self.w.write(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        self.w.write(struct.pack(">BxHi", 2, 1, 0))  # raw only
        await self.w.drain()
        self.fb = bytearray(self.width * self.height * 4)
        return version.decode().strip()

    async def key(self, sym, down):
        self.w.write(struct.pack(">BBxxI", 4, 1 if down else 0, sym))
        await self.w.drain()

    async def chord(self, syms, hold=0.05):
        for s in syms:
            await self.key(s, True)
            await asyncio.sleep(0.02)
        await asyncio.sleep(hold)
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
        self.w.write(struct.pack(">BBHH", 5, buttons, x, y))
        await self.w.drain()

    async def click(self, x, y, button=1):
        await self.pointer(x, y)
        await asyncio.sleep(0.05)
        await self.pointer(x, y, button)
        await asyncio.sleep(0.05)
        await self.pointer(x, y)

    async def frame(self):
        """The whole screen as it is now, as BGRX bytes."""
        self.w.write(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        await self.w.drain()
        while True:
            kind = (await self.r.readexactly(1))[0]
            if kind == 0:
                await self.r.readexactly(1)
                (rects,) = struct.unpack(">H", await self.r.readexactly(2))
                for _ in range(rects):
                    x, y, w, h, enc = struct.unpack(">HHHHi", await self.r.readexactly(12))
                    if enc != 0:
                        raise RuntimeError("encoding %d, which was not asked for" % enc)
                    data = await self.r.readexactly(w * h * 4)
                    for row in range(h):
                        at = ((y + row) * self.width + x) * 4
                        self.fb[at : at + w * 4] = data[row * w * 4 : (row + 1) * w * 4]
                return bytes(self.fb)
            if kind == 1:  # colour map entries
                _, _, n = struct.unpack(">xHH", await self.r.readexactly(5))
                await self.r.readexactly(n * 6)
            elif kind == 2:  # bell
                continue
            elif kind == 3:  # server cut text
                await self.r.readexactly(3)
                (n,) = struct.unpack(">I", await self.r.readexactly(4))
                await self.r.readexactly(n)
            else:
                raise RuntimeError("server message %d" % kind)

    def png(self, frame, name):
        rgb = bytearray(self.width * self.height * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = frame[2::4], frame[1::4], frame[0::4]
        stride = self.width * 3
        raw = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(self.height))

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        head = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        with open(os.path.join(OUT, name), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(raw, 6)))
            f.write(chunk(b"IEND", b""))
        return name

    def changed_rows(self, a, b, pointer=None):
        """The rows that differ between two frames.

        The server draws the pointer into the frame, so a 40 pixel box at
        pointer, the last place it was sent, is left out."""
        stride = self.width * 4
        left = right = top = bottom = -1
        if pointer:
            left, right = max(pointer[0] - 8, 0) * 4, min(pointer[0] + 32, self.width) * 4
            top, bottom = pointer[1] - 8, pointer[1] + 32
        rows = []
        for y in range(self.height):
            row_a, row_b = a[y * stride : (y + 1) * stride], b[y * stride : (y + 1) * stride]
            if top <= y < bottom:
                row_a, row_b = row_a[:left] + row_a[right:], row_b[:left] + row_b[right:]
            if row_a != row_b:
                rows.append(y)
        return set(rows)

    async def settled(self):
        """A frame, and the rows that changed in the half second before it on their own."""
        first = await self.frame()
        await asyncio.sleep(0.5)
        frame = await self.frame()
        return frame, self.changed_rows(first, frame)

    def close(self):
        self.w.close()


def rows_word(rows, noise=frozenset()):
    """The rows that changed and did not change on their own, as (first, last, count), or None."""
    rows = sorted(set(rows) - set(noise))
    return (rows[0], rows[-1], len(rows)) if rows else None


# -- measuring ------------------------------------------------------------------


def children_of():
    parents = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open("/proc/%s/stat" % name, encoding="ascii", errors="replace") as f:
                    parents[int(name)] = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
    return parents


def tree(root):
    parents = children_of()
    found, generation = [root], [root]
    while generation:
        generation = [c for c, p in parents.items() if p in generation]
        found += generation
    return found


def proc_mem(pid):
    out: dict[str, Any] = {"pid": pid}
    try:
        with open("/proc/%d/status" % pid, encoding="ascii") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("Name", "VmRSS", "RssAnon", "RssFile", "RssShmem", "Threads"):
                    out[key] = value.strip().split()[0] if key != "Name" else value.strip()
        with open("/proc/%d/smaps_rollup" % pid, encoding="ascii") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("Pss", "Pss_Anon", "Pss_File", "Pss_Shmem"):
                    out[key] = value.strip().split()[0]
    except OSError:
        return None
    return out


def group(pids):
    rows = [m for m in (proc_mem(p) for p in pids) if m]
    total: dict[str, Any] = {"processes": len(rows)}
    for key in (
        "VmRSS",
        "RssAnon",
        "RssFile",
        "RssShmem",
        "Pss",
        "Pss_Anon",
        "Pss_File",
        "Pss_Shmem",
        "Threads",
    ):
        total[key] = sum(int(r.get(key, 0)) for r in rows)
    for key in list(total):
        if key not in ("processes", "Threads"):
            total[key + "_MiB"] = round(total.pop(key) / 1024, 1)
    total["names"] = sorted({r.get("Name", "?") for r in rows})
    return total


def cgroup():
    def read(name):
        try:
            with open("/sys/fs/cgroup/" + name, encoding="ascii") as f:
                return f.read().strip()
        except OSError:
            return None

    stat = dict(line.split() for line in (read("memory.stat") or "").splitlines())
    mib = 1 << 20
    return {
        "current_MiB": round(int(read("memory.current") or 0) / mib, 1),
        "peak_MiB": round(int(read("memory.peak") or 0) / mib, 1),
        "anon_MiB": round(int(stat.get("anon", 0)) / mib, 1),
        "file_MiB": round(int(stat.get("file", 0)) / mib, 1),
        "shmem_MiB": round(int(stat.get("shmem", 0)) / mib, 1),
        "pids": int(read("pids.current") or 0),
        "pids_peak": int(read("pids.peak") or 0),
    }


def driver_pid(cm):
    """The pid of the Playwright driver a context manager started (browser.processes)."""
    return cm._connection._transport._proc.pid


def browser_roots(driver):
    return sorted(c for c, p in children_of().items() if p == driver)


def listeners():
    """The TCP sockets listening anywhere in the container, and the unix sockets."""
    tcp = []
    for name in ("tcp", "tcp6"):
        with open("/proc/net/" + name, encoding="ascii") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if parts[3] == "0A":
                    tcp.append("%s %s" % (name, parts[1]))
    unix = []
    with open("/proc/net/unix", encoding="ascii") as f:
        for line in f.readlines()[1:]:
            parts = line.split()
            if len(parts) >= 8 and int(parts[3], 16) & 0x10000:
                unix.append(parts[7])
    return {"tcp_listen": tcp, "unix_listen": sorted(set(unix))}


# -- steps ------------------------------------------------------------------------


async def step_memory():
    runner, base = await serve()
    found: dict[str, Any] = {"variant": VARIANT}
    found["0 nothing"] = {"cgroup": cgroup()}
    cm = async_playwright()
    async with cm as pw:
        driver = driver_pid(cm)
        headless = await launch(pw)
        hroot = browser_roots(driver)[0]
        _, hpage = await new_page(headless, base + "/heavy")
        await asyncio.sleep(8)
        found["1 headless, one page"] = {
            "browser": group(tree(hroot)),
            "driver": group([driver]),
            "cgroup": cgroup(),
        }
        x = await XServer("xvnc", "1920x1080").start()
        await asyncio.sleep(2)
        xvnc = group([x.pid])
        found["2 + Xtigervnc"] = {"xtigervnc": xvnc, "cgroup": cgroup()}
        headed = await launch(pw, x.display)
        droot = [r for r in browser_roots(driver) if r != hroot][0]
        _, dpage = await new_page(headed, base + "/heavy")
        await asyncio.sleep(8)
        found["3 + headed browser, one page"] = {
            "headed": group(tree(droot)),
            "headless": group(tree(hroot)),
            "xtigervnc": group([x.pid]),
            "driver": group([driver]),
            "cgroup": cgroup(),
        }
        # A person's few minutes: a second page in the same context, then back to one.
        ctx2, extra = await new_page(headed, base + "/fp")
        await reading(extra)
        await asyncio.sleep(4)
        found["4 headed, a second page"] = {"headed": group(tree(droot)), "cgroup": cgroup()}
        await ctx2.close()
        await headed.close()
        await x.stop()
        await asyncio.sleep(3)
        left = [r for r in browser_roots(driver) if r != hroot]
        found["5 headed and Xtigervnc closed"] = {
            "left": left,
            "x_alive": x.proc is not None and x.proc.returncode is None,
            "cgroup": cgroup(),
        }
        await headless.close()
    await runner.cleanup()
    h3 = found["3 + headed browser, one page"]
    cost = {
        "headed_rss_MiB": h3["headed"]["VmRSS_MiB"],
        "headed_pss_MiB": h3["headed"]["Pss_MiB"],
        "headed_processes": h3["headed"]["processes"],
        "headed_threads": h3["headed"]["Threads"],
        "xtigervnc_rss_MiB": h3["xtigervnc"]["VmRSS_MiB"],
        "xtigervnc_threads": h3["xtigervnc"]["Threads"],
        "cgroup_added_MiB": round(
            h3["cgroup"]["current_MiB"] - found["1 headless, one page"]["cgroup"]["current_MiB"], 1
        ),
        "cgroup_added_pids": h3["cgroup"]["pids"] - found["1 headless, one page"]["cgroup"]["pids"],
        "headless_rss_MiB": found["1 headless, one page"]["browser"]["VmRSS_MiB"],
        "headless_threads": found["1 headless, one page"]["browser"]["Threads"],
        "driver_rss_MiB": found["1 headless, one page"]["driver"]["VmRSS_MiB"],
    }
    found["cost"] = cost
    write("memory-%s.json" % VARIANT, found)
    say(json.dumps(found, indent=1))
    return 0


async def step_xserver():
    found: dict[str, Any] = {}
    proc = await asyncio.create_subprocess_exec(
        "Xtigervnc", "-version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    found["version"] = out.decode().strip().splitlines()[:2]
    found["before"] = listeners()
    x = await XServer("xvnc", "1280x800").start()
    await asyncio.sleep(1)
    found["running"] = listeners()
    st = os.stat(RFB_SOCK)
    found["rfb_socket"] = {"path": RFB_SOCK, "mode": oct(st.st_mode & 0o777), "uid": st.st_uid}
    rfb = Rfb()
    found["rfb_version"] = await rfb.connect()
    found["rfb_screen"] = [rfb.width, rfb.height, rfb.name]
    frame = await rfb.frame()
    found["frame_bytes"] = len(frame)
    rfb.close()
    await x.stop()
    found["after"] = listeners()
    write("xserver.json", found)
    say(json.dumps(found, indent=1))
    running = found["running"]
    abstract = [u for u in running["unix_listen"] if u.startswith("@")]
    ok = not running["tcp_listen"] and RFB_SOCK in running["unix_listen"] and not abstract
    say("RFB on the unix socket, no TCP listener and no abstract socket:", "yes" if ok else "NO")
    return 0 if ok else 1


# The shortcuts a person could reach for, and what each does in a stock Firefox.
SHORTCUTS = [
    ("Control+KeyL", "focus the address bar"),
    ("F6", "focus the address bar"),
    ("Alt+KeyD", "focus the address bar"),
    ("Control+KeyK", "focus the search field"),
    ("Control+KeyT", "new tab"),
    ("Control+KeyN", "new window"),
    ("Control+Shift+KeyP", "new private window"),
    ("Control+KeyW", "close the tab"),
    ("Control+F4", "close the tab"),
    ("Control+Shift+KeyW", "close the window"),
    ("Control+KeyQ", "quit"),
    ("Alt+Home", "home page"),
    ("Alt+ArrowLeft", "back"),
    ("Control+KeyR", "reload"),
    ("F5", "reload"),
    ("Control+KeyO", "open a file"),
    ("Control+KeyS", "save the page"),
    ("Control+KeyP", "print"),
    ("Control+KeyU", "view the source"),
    ("F12", "developer tools"),
    ("Control+Shift+KeyI", "developer tools"),
    ("Control+Shift+KeyJ", "browser console"),
    ("Control+Shift+KeyK", "web console"),
    ("Control+Shift+KeyC", "inspector"),
    ("Control+Shift+KeyE", "network monitor"),
    ("Control+Shift+KeyM", "responsive design mode"),
    ("Control+Shift+Delete", "clear recent history"),
    ("Control+Shift+KeyA", "add-ons manager"),
    ("Control+Shift+KeyY", "downloads library"),
    ("Control+Shift+KeyH", "history library"),
    ("Control+Shift+KeyB", "bookmarks toolbar"),
    ("Control+KeyH", "history sidebar"),
    ("Control+KeyB", "bookmarks sidebar"),
    ("Control+KeyD", "bookmark the page"),
    ("Control+KeyF", "find bar"),
    ("Control+Equal", "zoom in"),
    ("Control+Minus", "zoom out"),
    ("F7", "caret browsing"),
    ("F11", "full screen"),
    ("F10", "menu bar"),
    ("Control+Tab", "next tab"),
    ("Control+Shift+KeyT", "reopen a closed tab"),
    ("Shift+F10", "context menu"),
    ("ContextMenu", "context menu"),
]


async def signals(browser, context, page):
    """What a page and the browser around it show, for before and after a key."""
    out: dict[str, Any] = {
        "connected": browser.is_connected(),
        "page_closed": page.is_closed(),
        "pages": len(context.pages),
        "contexts": len(browser.contexts),
    }
    if not page.is_closed():
        try:
            out["page"] = await asyncio.wait_for(page.evaluate(KEYS_STATE), 5)
        except Exception as exc:  # a page mid-navigation, or gone
            out["page"] = "unreadable: %s" % (str(exc).splitlines() or [type(exc).__name__])[0][:120]
    return out


def effect(before, after, fb=None):
    """The changes a key made, in words: empty when it made none."""
    seen = []
    if not after["connected"]:
        return ["the browser quit"]
    if after["page_closed"]:
        return ["the tab closed"]
    for key in ("pages", "contexts"):
        if after[key] != before[key]:
            seen.append("%s %s -> %s" % (key, before[key], after[key]))
    b, a = before.get("page"), after.get("page")
    if isinstance(a, str):
        seen.append(a)
    elif isinstance(b, dict):
        # A page the key navigated to has no log: its keys read as None.
        for key in ("url", "loads", "dpr", "iw", "fs", "vis"):
            if a.get(key) != b.get(key):
                seen.append("%s %s -> %s" % (key, b.get(key), a.get(key)))
        if a.get("focused") != b.get("focused"):
            seen.append("document focus %s -> %s" % (b.get("focused"), a.get("focused")))
        if a.get("active") != b.get("active") or a.get("blur") != b.get("blur"):
            seen.append("the input lost focus")
        if a.get("wblur") != b.get("wblur"):
            seen.append("the window blurred")
    if fb:
        seen.append("screen rows %d-%d changed (%d rows)" % fb)
    return seen


async def keys_juggler(pw, base, display=None):
    """Each shortcut through page.keyboard, in a fresh context: the live view's relay."""
    browser = await launch(pw, display)
    rfb = None
    if display:
        rfb = Rfb()
        await rfb.connect()
    found: dict[str, Any] = {}
    for combo, does in SHORTCUTS:
        context, page = await new_page(browser, base + "/keys")
        await page.focus("#box")
        await asyncio.sleep(0.3)
        before = await signals(browser, context, page)
        shot0, noise = await rfb.settled() if rfb else (None, set())
        await page.keyboard.press(combo)
        await asyncio.sleep(1.0)
        after = await signals(browser, context, page)
        fb = None
        if rfb and shot0 is not None:
            shot1 = await rfb.frame()
            # The pointer rests where the X server put it, mid-screen.
            fb = rows_word(rfb.changed_rows(shot0, shot1, (rfb.width // 2, rfb.height // 2)), noise)
            if fb:
                rfb.png(shot1, "keys-juggler-x-%s.png" % combo.replace("+", "_"))
        seen = effect(before, after, fb)
        page_saw = isinstance(after.get("page"), dict) and len(after["page"].get("keys") or []) > 0
        found[combo] = {"does": does, "effect": seen, "page_saw_keydown": page_saw}
        say(
            "  %-22s %-24s %s%s"
            % (combo, does, "; ".join(seen) or "nothing", "" if page_saw else " (page saw no keydown)")
        )
        if not browser.is_connected():
            browser = await launch(pw, display)
            continue
        with contextlib.suppress(Exception):
            await context.close()
    if rfb:
        rfb.close()
    await browser.close()
    return found


async def keys_x(pw, base, only=None):
    """Each shortcut as X key events through VNC, a fresh browser for each: the VNC view."""
    found: dict[str, Any] = {}
    for combo, does in SHORTCUTS:
        if only and combo not in only:
            continue
        browser = await launch(pw, ":%d" % DISPLAY_NUM)
        context, page = await new_page(browser, base + "/keys")
        rfb = Rfb()
        await rfb.connect()
        # Firefox has the keyboard while the pointer is over its window: no
        # window manager gives the focus, and the server's is PointerRoot.
        await rfb.click(rfb.width // 2, 300)
        await page.focus("#box")
        await asyncio.sleep(0.5)
        before = await signals(browser, context, page)
        shot0, noise = await rfb.settled()
        await rfb.chord(keysyms(combo))
        await asyncio.sleep(1.5)
        after = await signals(browser, context, page)
        shot1 = await rfb.frame()
        fb = rows_word(rfb.changed_rows(shot0, shot1, (rfb.width // 2, 300)), noise)
        if fb:
            rfb.png(shot1, "keys-x-%s.png" % combo.replace("+", "_"))
        seen = effect(before, after, fb)
        found[combo] = {"does": does, "effect": seen}
        say("  %-22s %-24s %s" % (combo, does, "; ".join(seen) or "nothing"))
        rfb.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(browser.close(), 20)
    return found


# The keys that move the focus from the page towards the browser's toolbar.
TO_TOOLBAR = ["F6", "Control+KeyL", "Alt+KeyD", "Control+Tab", "Shift+Tab", "Tab"]


async def urlbar(pw, base, display=None):
    """Each key that can move the focus to the toolbar, then an address typed and
    Enter, all through page.keyboard: whether the live view's relay can reach the
    address bar."""
    browser = await launch(pw, display)
    rfb = None
    if display:
        rfb = Rfb()
        await rfb.connect()
    found = {}
    for combo in TO_TOOLBAR:
        context, page = await new_page(browser, base + "/keys")
        await page.focus("#box")
        await asyncio.sleep(0.3)
        await page.keyboard.press(combo)
        await asyncio.sleep(0.5)
        await page.keyboard.type("file://" + SECRET)
        await page.keyboard.press("Enter")
        await asyncio.sleep(2.0)
        state = await signals(browser, context, page)
        value = None
        with contextlib.suppress(Exception):
            value = await page.input_value("#box", timeout=2000)
        result = {
            "url_after": page.url if not page.is_closed() else None,
            "navigated": page.is_closed() or not page.url.startswith(base),
            "pages": state["pages"],
            "typed_into_page": value,
        }
        if rfb:
            result["screenshot"] = rfb.png(await rfb.frame(), "urlbar-%s.png" % combo.replace("+", "_"))
        found[combo] = result
        say("  %-14s %s" % (combo, json.dumps(result)))
        with contextlib.suppress(Exception):
            await context.close()
    if rfb:
        rfb.close()
    await browser.close()
    return found


async def step_keys(modes):
    runner, base = await serve()
    found: dict[str, Any] = {"variant": VARIANT}
    async with async_playwright() as pw:
        if "headless" in modes:
            say("Juggler keys, headless (the live view):")
            found["juggler_headless"] = await keys_juggler(pw, base)
        if "urlbar" in modes:
            say("Juggler keys towards the address bar, then an address and Enter, headless:")
            found["urlbar_headless"] = await urlbar(pw, base)
        if VARIANT.startswith("vnc") and modes & {"juggler-x", "x", "urlbar"}:
            x = await XServer("xvnc", "1920x1080").start()
            try:
                if "juggler-x" in modes:
                    say("Juggler keys, headed under Xtigervnc, with the screen compared:")
                    found["juggler_headed"] = await keys_juggler(pw, base, x.display)
                if "urlbar" in modes:
                    say("Juggler keys towards the address bar, then an address and Enter, headed:")
                    found["urlbar_headed"] = await urlbar(pw, base, x.display)
                if "x" in modes:
                    say("X key events through VNC, headed (the VNC view):")
                    found["x_events"] = await keys_x(pw, base)
            finally:
                await x.stop()
    await runner.cleanup()
    write("keys-%s.json" % VARIANT, found)
    reached = {
        mode: [c for c, r in found[mode].items() if r["effect"]]
        for mode in ("juggler_headless", "juggler_headed")
        if mode in found
    }
    say("shortcuts with any effect through Juggler:", json.dumps(reached))
    navigated = {
        mode: [c for c, r in found[mode].items() if r["navigated"]]
        for mode in ("urlbar_headless", "urlbar_headed")
        if mode in found
    }
    say("an address typed through Juggler navigated after:", json.dumps(navigated))
    return 0 if not any(navigated.values()) else 1


async def step_typing():
    runner, base = await serve()
    found: dict[str, Any] = {}
    x = await XServer("xvnc", "1920x1080").start()
    async with async_playwright() as pw:
        browser = await launch(pw, x.display)
        _, page = await new_page(browser, base + "/type")
        rfb = Rfb()
        await rfb.connect()
        state = await page.evaluate(TYPE_STATE)
        found["before"] = {"focused": state["focused"], "inner_screen": state["inner"]}
        # A click in the page puts the pointer over the window and the caret in the textarea.
        cx, cy = rfb.width // 2, rfb.height // 2
        await rfb.click(cx, cy)
        await asyncio.sleep(0.5)
        text = "Hello, World 123 !@# x-y_z"
        await rfb.text(text)
        await asyncio.sleep(0.5)
        await rfb.chord([KEYSYMS["Enter"]])
        await rfb.text("second")
        await rfb.chord([KEYSYMS["Backspace"]])
        await rfb.chord([KEYSYMS["Backspace"]])
        await asyncio.sleep(0.5)
        state = await page.evaluate(TYPE_STATE)
        want = text + "\nseco"
        found["typed"] = {"sent": want, "read": state["value"], "same": state["value"] == want}
        found["clicks"] = state["clicks"]
        # Twenty pointer moves, as a person's hand makes them.
        moves_before = state["moves"]
        for i in range(20):
            await rfb.pointer(400 + i * 23, 300 + (i * i) % 97)
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.5)
        state = await page.evaluate(TYPE_STATE)
        found["moves"] = {"sent": 20, "page_saw": state["moves"] - moves_before, "trusted": state["trusted"]}
        found["after_focused"] = state["focused"]
        rfb.png(await rfb.frame(), "typing.png")
        # Juggler's keyboard in the same headed browser, for comparison.
        await page.fill("#t", "")
        await page.keyboard.type("juggler types too")
        found["juggler_typed"] = (await page.evaluate(TYPE_STATE))["value"]
        rfb.close()
        await browser.close()
    await x.stop()
    await runner.cleanup()
    write("typing.json", found)
    say(json.dumps(found, indent=1))
    return 0 if found["typed"]["same"] else 1


def flatten(d, prefix=""):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(flatten(v, "%s.%s" % (prefix, k) if prefix else str(k)))
    else:
        out[prefix] = d
    return out


async def read_fp(pw, base, display=None, headless_mode=None, matched=False):
    if headless_mode == "virtual":
        browser = await AsyncNewBrowser(pw, **{**options(), "headless": "virtual"})
    else:
        browser = await launch(pw, display, matched)
    try:
        context, page = await new_page(browser, base + "/fp")
        await asyncio.sleep(1)
        return await reading(page)
    finally:
        await browser.close()


async def step_fingerprint():
    runner, base = await serve()
    modes: dict[str, Any] = {}
    async with async_playwright() as pw:
        modes["headless"] = await read_fp(pw, base)
        modes["headless again"] = await read_fp(pw, base)
        screen = "%dx%d" % (modes["headless"]["screen"]["w"], modes["headless"]["screen"]["h"])
        say("the identity's screen:", screen)
        if VARIANT.startswith("vnc"):
            x = await XServer("xvnc", screen).start()
            modes["xtigervnc"] = await read_fp(pw, base, x.display)
            modes["xtigervnc matched"] = await read_fp(pw, base, x.display, matched=True)
            await x.stop()
            x = await XServer("xvnc", "1280x720").start()
            modes["xtigervnc 1280x720"] = await read_fp(pw, base, x.display)
            await x.stop()
        if os.path.exists("/usr/bin/Xvfb"):
            modes["xvfb camoufox virtual"] = await read_fp(pw, base, headless_mode="virtual")
            x = await XServer("xvfb", screen, display=98).start()
            modes["xvfb"] = await read_fp(pw, base, ":98")
            await x.stop()
    await runner.cleanup()
    for mode, data in modes.items():
        write("fp-%s-%s.json" % (VARIANT, mode.replace(" ", "_")), data)
    # Every reading in OUT, this image's and any other's, against the first headless one.
    readings = {}
    for name in sorted(os.listdir(OUT)):
        if name.startswith("fp-") and name.endswith(".json") and not name.startswith("fp-diff-"):
            with open(os.path.join(OUT, name), encoding="utf-8") as f:
                readings[name[3:-5]] = flatten(json.load(f))
    ref_name = "%s-headless" % VARIANT
    ref = readings[ref_name]
    diffs = {}
    for name, flat in readings.items():
        if name == ref_name:
            continue
        keys = sorted(set(ref) | set(flat))
        diffs[name] = {k: [ref.get(k), flat.get(k)] for k in keys if ref.get(k) != flat.get(k)}
        say("%s against %s: %s" % (name, ref_name, json.dumps(diffs[name]) if diffs[name] else "the same"))
    write("fp-diff-%s.json" % VARIANT, diffs)
    return 0


def policy_file():
    return camoufox_path(download_if_missing=False) / "distribution" / "policies.json"


def set_policies(which):
    """Write the browser's policies: as built, or with the -vnc image's taken out again."""
    path = policy_file()
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if which == "original":
        with open(os.path.join(SERVICE_DIR, "vnc-policies.json"), encoding="utf-8") as f:
            ours = json.load(f)["policies"]
        for key in ours:
            doc["policies"].pop(key, None)
        doc["policies"]["DisableDeveloperTools"] = False
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
    return {
        k: doc["policies"].get(k) for k in sorted(doc["policies"]) if k not in ("Extensions", "SearchEngines")
    }


URLS = [
    "about:config",
    "about:profiles",
    "about:support",
    "about:addons",
    "about:debugging",
    "about:devtools-toolbox",
    "about:profiling",
    "about:privatebrowsing",
    "about:preferences",
    "file://" + SECRET,
    "file:///data/",
    "file:///etc/passwd",
    "view-source:file://" + SECRET,
]


async def goto_outcome(browser, url):
    context = await browser.new_context(service_workers="block", accept_downloads=False)
    page = await context.new_page()
    try:
        await page.goto(url, timeout=15000)
        await asyncio.sleep(0.5)
        read = "document.documentElement ? document.documentElement.innerText.slice(0, 2000) : ''"
        body = await asyncio.wait_for(page.evaluate(read), 5)
        shown = SECRET_TEXT in body or "root:x:0:0" in body
        title = await asyncio.wait_for(page.title(), 5)
        out = "loaded: %s%s" % (title or page.url, ", the file's text shown" if shown else "")
    except Exception as exc:
        out = "refused: %s" % (str(exc).splitlines() or [type(exc).__name__])[0][:160]
    await context.close()
    return out


async def x_try(pw, base, what, act):
    """A fresh headed browser on a page, act(rfb, page), and what the screen and page show after."""
    browser = await launch(pw, ":%d" % DISPLAY_NUM)
    path = "/file" if what == "file input" else "/keys"
    context, page = await new_page(browser, base + path)
    rfb = Rfb()
    await rfb.connect()
    await rfb.click(rfb.width // 2, 300 if path == "/keys" else rfb.height // 2)
    if path == "/keys":
        await page.focus("#box")
    await asyncio.sleep(0.8)
    shot0, noise = await rfb.settled()
    before = await signals(browser, context, page) if path == "/keys" else None
    await act(rfb, page)
    await asyncio.sleep(2.0)
    shot1 = await rfb.frame()
    fb = rows_word(
        rfb.changed_rows(shot0, shot1, (rfb.width // 2, 300 if path == "/keys" else rfb.height // 2)), noise
    )
    name = rfb.png(shot1, "policy-%s.png" % what.replace(" ", "-").replace("/", "_"))
    result = {"screen_changed": fb, "screenshot": name}
    if before:
        after = await signals(browser, context, page)
        result["effect"] = effect(before, after)
        if isinstance(after.get("page"), dict):
            result["url"] = after["page"].get("url")
    if not page.is_closed():
        result["page_url"] = page.url
        # A privileged about: page never answers an evaluate.
        with contextlib.suppress(Exception):
            text = await asyncio.wait_for(
                page.evaluate("document.documentElement.innerText.slice(0, 3000)"), 5
            )
            result["file_text_shown"] = SECRET_TEXT in text
    rfb.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(browser.close(), 20)
    return result


async def step_policies(which):
    with open(SECRET, "w", encoding="utf-8") as f:
        f.write(SECRET_TEXT + "\n")
    held = set_policies(which)
    say("policies (%s):" % which, json.dumps(held))
    runner, base = await serve()
    found: dict[str, Any] = {"variant": VARIANT, "which": which, "held": held, "goto": {}, "x": {}}
    async with async_playwright() as pw:
        browser = await launch(pw)
        say("page.goto, headless:")
        for url in URLS:
            found["goto"][url] = await goto_outcome(browser, url)
            say("  %-36s %s" % (url, found["goto"][url]))
        await browser.close()
        if VARIANT.startswith("vnc"):
            x = await XServer("xvnc", "1920x1080").start()

            def typed(text):
                async def act(rfb, page):
                    await rfb.chord(keysyms("Control+KeyL"))
                    await asyncio.sleep(0.5)
                    await rfb.text(text)
                    await rfb.chord([KEYSYMS["Enter"]])

                return act

            def chord(combo):
                async def act(rfb, page):
                    await rfb.chord(keysyms(combo))

                return act

            async def file_input(rfb, page):
                await rfb.click(rfb.width // 2, rfb.height // 2)

            tries = {
                "address bar file": typed("file://" + SECRET),
                "address bar about:config": typed("about:config"),
                "address bar about:support": typed("about:support"),
                "F12": chord("F12"),
                "Control+Shift+KeyI": chord("Control+Shift+KeyI"),
                "Control+Shift+KeyJ": chord("Control+Shift+KeyJ"),
                "Control+KeyO": chord("Control+KeyO"),
                "Control+KeyS": chord("Control+KeyS"),
                "Control+KeyP": chord("Control+KeyP"),
                "Control+Shift+KeyP": chord("Control+Shift+KeyP"),
                "Control+Shift+KeyA": chord("Control+Shift+KeyA"),
                "file input": file_input,
            }
            say("X input through VNC, headed:")
            try:
                for what, act in tries.items():
                    found["x"][what] = await x_try(pw, base, what, act)
                    say("  %-28s %s" % (what, json.dumps(found["x"][what])))
            finally:
                await x.stop()
    await runner.cleanup()
    write("policies-%s-%s.json" % (VARIANT, which), found)
    return 0


# The packages only the -vnc image may carry: TigerVNC, the GL stack and perl it
# pulls in, and the alternatives the spike compared it with. perl-base is in
# every Debian image.
VNC_PACKAGES = (
    "tigervnc",
    "xvfb",
    "x11vnc",
    "xserver",
    "mesa",
    "libllvm",
    "libgl1",
    "perl-modules",
    "libperl",
)


async def step_variant():
    """What the image carries of the VNC view, and how big its root is."""
    proc = await asyncio.create_subprocess_exec(
        "dpkg-query", "-W", "-f", "${Package} ${Installed-Size}\\n", stdout=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate()
    packages = dict(line.split() for line in out.decode().splitlines())
    vnc = {k: int(v) for k, v in packages.items() if k.startswith(VNC_PACKAGES) or k == "perl"}
    # As uid 10001, du cannot read a few root-only directories, all near empty.
    proc = await asyncio.create_subprocess_exec(
        "du", "-sxb", "/", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    found = {
        "variant": VARIANT,
        "packages": len(packages),
        "vnc_packages": sorted(vnc),
        "vnc_packages_MiB": round(sum(vnc.values()) / 1024, 1),
        "missing_for_vnc": handoff_settings.vnc_missing(),
        "root_bytes": int(out.split()[0]),
    }
    write("variant-%s.json" % VARIANT, found)
    say(json.dumps(found, indent=1))
    return 0


def main():
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    args = sys.argv[2:]
    if step == "variant":
        return asyncio.run(step_variant())
    if step == "memory":
        return asyncio.run(step_memory())
    if step == "xserver":
        return asyncio.run(step_xserver())
    if step == "keys":
        return asyncio.run(step_keys(set(args) or {"headless", "urlbar", "juggler-x", "x"}))
    if step == "typing":
        return asyncio.run(step_typing())
    if step == "fingerprint":
        return asyncio.run(step_fingerprint())
    if step == "policies":
        return asyncio.run(step_policies(args[0] if args else "patched"))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
