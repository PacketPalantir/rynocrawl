"""The browser and the identity it presents: one Camoufox, a fingerprint kept
across restarts, and a cookie jar per site.
"""

import asyncio
import contextlib
import json
import os
import platform
import random
import re
import signal
import sys
from typing import TYPE_CHECKING

from camoufox.async_api import AsyncCamoufox, AsyncNewBrowser
from camoufox.fingerprints import generate_fingerprint, load_presets
from camoufox.multiversion import get_active_path
from camoufox.pkgman import INSTALL_DIR
from camoufox.utils import resolve_verstr

from . import probe
from .base import DATA_DIR, flag, log, log_line, whole, write_json
from .playwright_private import driver_end, driver_pid, playwright_of, report_closed

if TYPE_CHECKING:
    from .session import Session


MAX_PAGES = whole("MAX_CONCURRENT_PAGES", 3, 1, 100)


# Loads before the browser is relaunched; 0 never relaunches an aged one.
RECYCLE_AFTER = whole("RECYCLE_AFTER", 200, 0)


# Whether a browser that runs and loads nothing is relaunched. The sign of one is
# loads that time out on STUCK_SITES different sites with none that ended any
# other way between them. One site that never answers is not enough, however
# often it is loaded. An exit that is down looks the same, so the browser is
# then asked for a page of the service's own (probe.loads), and only one that
# fails that within PROBE_S is relaunched.
RELAUNCH_STUCK = flag("RELAUNCH_STUCK", False)
STUCK_SITES = 3
PROBE_S = 10


# Seconds a load must have had for its timeout to count toward that. A caller's
# short timeout says nothing of the browser.
STUCK_LOAD_S = 10


# Seconds the browser has to launch. A launch still going then is killed, and
# the load that asked for it fails.
LAUNCH_S = whole("LAUNCH_S", 60, 5, 3600)


# Seconds to close a page with its context, or the browser, before it is given
# up on. A browser that will not close is killed.
CLOSE_S = 10


# Seconds a killed browser's launch or close is given to notice.
KILLED_S = 2


# A Mac's Docker VM connects out through macOS: a site sees the Mac's own TCP
# handshake, which a Linux identity contradicts. Two signs mark one.
# OrbStack's kernel release reads 7.2.12-orbstack-00394-gbecdd6130068, on an
# Intel Mac or Apple Silicon. On Apple Silicon a VM's CPU reads as Apple's:
# "CPU implementer : 0x61" in an arm64 container, and "vendor_id :
# VirtualApple" in an amd64 one under Rosetta. Both signs were read under
# OrbStack. Docker Desktop and Colima on Apple Silicon should show the same CPU,
# and that is not checked here. Asahi Linux runs on Apple hardware with no VM
# and makes its own Linux handshake, so its kernel is left out by name. A Linux
# VM whose network forwards packets, as UTM's shared network does, also makes
# a Linux handshake on an Apple CPU. It needs CAMOUFOX_IDENTITY=preset:linux.
APPLE_CPU = re.compile(r"^(?:CPU implementer\s*:\s*0x61|vendor_id\s*:\s*VirtualApple)\s*$", re.M)


def mac_vm(release, cpuinfo):
    """What marks this kernel and CPU as a Mac's Docker VM, or None for any other."""
    if "-orbstack" in release:
        return "the kernel is OrbStack's"
    if APPLE_CPU.search(cpuinfo) and "asahi" not in release.lower():
        return "the CPU is Apple's, in a VM"
    return None


def chosen_identity(setting, release, cpuinfo):
    """The identity the browser presents, and why: the CAMOUFOX_IDENTITY setting,
    or with none, preset:macos on a Mac's Docker VM and preset:linux anywhere else.
    release is the kernel's, as os.uname() gives it, and cpuinfo is the text of
    /proc/cpuinfo. A setting of only spaces is none, as Compose writes an unset
    variable."""
    setting = (setting or "").strip()
    if setting:
        return setting, "CAMOUFOX_IDENTITY sets it"
    vm = mac_vm(release, cpuinfo)
    if vm:
        return "preset:macos", "CAMOUFOX_IDENTITY is unset, and %s, whose connections leave from macOS" % vm
    return "preset:linux", "CAMOUFOX_IDENTITY is unset, and nothing marks a Mac's Docker VM"


def _cpuinfo():
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


IDENTITY, IDENTITY_WHY = chosen_identity(os.environ.get("CAMOUFOX_IDENTITY"), os.uname().release, _cpuinfo())
if not re.fullmatch(r"(?:preset|synthetic):(?:linux|macos|windows)", IDENTITY):
    sys.exit(
        "CAMOUFOX_IDENTITY is %r: it takes preset:<os> or synthetic:<os>, where <os> is linux, "
        "macos or windows." % IDENTITY
    )


# The loads and lookups Firefox starts that no page asked for, each turned off:
# a name looked up because a page links to it, and a connection opened to where
# the browser guesses its user goes next, from what it has seen or from what is
# typed in its address bar. No page can tell that they are off, and Camoufox
# 0.5.9's browser leaves every one at Firefox's default, which is on.
#
# Two more stay as Camoufox leaves them, at Firefox's defaults, and they are
# loads a page asks for: <link rel=prefetch> (network.prefetch-next) and <link
# rel=preconnect> (network.http.speculative-parallel-limit). Camoufox keeps
# them on because a page can see that they are off, in its own resource
# timings, which tells it from a stock Firefox. A prefetch goes through the
# session's or the load's Guard and its route like a page's image does, and
# like an image it takes no turn at the Pacer.
UNASKED = {
    "network.dns.disablePrefetch": True,
    "network.dns.disablePrefetchFromHTTPS": True,
    "network.predictor.enabled": False,
    "network.predictor.enable-prefetch": False,
    "browser.urlbar.speculativeConnect.enabled": False,
    "browser.places.speculativeConnect.enabled": False,
}


LAUNCH = {
    "headless": True,
    # No WebGL, for any identity. Headless Firefox has none on Linux, and a
    # headed one would get Mesa's, which compiles a page's shaders in the
    # browser's parent process. Set here, a page reads one refusal, "WebGL is
    # currently disabled.", from the headless browser and a headed one alike.
    # Camoufox logs a LeakWarning for it at each launch: few real desktops
    # have WebGL off.
    "block_webgl": True,
    "humanize": True,
    "locale": os.environ.get("CAMOUFOX_LOCALE", "").strip() or "en-US",
    "config": {"timezone": os.environ.get("CAMOUFOX_TIMEZONE", "").strip() or "America/New_York"},
    "block_images": flag("BLOCK_IMAGES", False),
    "firefox_user_prefs": {
        # Both act only on a context behind a proxy. Every context that loads a site
        # has one, since each session and each API load goes through its own Guard.
        # Without them Firefox sends localhost and WebRTC around the Guard.
        "network.proxy.allow_hijacking_localhost": True,
        "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
        # No pretty-printed tree for an XML document without a stylesheet. Firefox
        # builds a div and spans for every element, four to ten times the memory
        # of the document itself. A sitemap at the protocol's limit of 50,000 URLs
        # took 1.65 GB of a tab with the tree and 365 MB without it. A document of
        # 630,000 small elements, 6 MB, crashed a tab in a 3 GB container. The
        # API reads an XML body from the response, so its output is the same. A
        # session's snapshot reads the tree. A page can see the pref is off, by framing an
        # XML document of its own and reading its height, as it can see WebGL is.
        "layout.xml.prettyprint": False,
        # By default Firefox fails a navigation whose response is an error status with an
        # empty body (NS_ERROR_NET_EMPTY_RESPONSE), and the status is lost: an empty 429
        # would be reported as a 502 and start no cooldown. With this pref it loads blank.
        "browser.http.blank_page_with_error_response.enabled": True,
        # Before a form on an https page is sent to an http address, Firefox asks the user in
        # a dialog that Playwright does not report. Until it is answered the page answers
        # nothing: an agent's actions time out, and the sweep before a person's click fails,
        # which drops the click that would answer it. Session.on_route refuses such a
        # form instead.
        "security.warn_submit_secure_to_insecure": False,
        **UNASKED,
    },
}


def _ff_major():
    try:
        return resolve_verstr(None).split(".", 1)[0]
    except Exception:  # None lets camoufox choose the preset file
        return None


def rendering(osname):
    """The launch options for what a canvas hands back to a page that reads it.

    Camoufox replaces every canvas readback with random data when the identity
    names a GPU, as a preset does. Two reads of one canvas then differ, which no
    stock Firefox does. A Linux identity on this Linux machine has nothing for
    the noise to cover: the 2D canvas is drawn on the CPU, by the same code and
    fonts as any Linux Firefox, and with WebGL off (LAUNCH) no page can read
    which GPU the identity names. So a Linux identity reads back the pixels it
    drew.

    Any other identity keeps Camoufox's choice, which is the noise: its canvas
    would show this machine's Linux rendering under another system's name.
    """
    if osname == "linux" and sys.platform.startswith("linux"):
        return {"canvas_noise": False}
    return {}


# The window a page reads from the headless browser, as outerWidth and outerHeight.
# A headed browser's is a pixel shorter (HEADED_COLOURS), and tests/vnc_test.py
# holds both.
WINDOW = (1280, 806)


def holds_window(preset):
    """Whether a preset's screen, less its taskbar, holds the browser's WINDOW.

    A window larger than its screen is a pair no desktop shows. With Camoufox's
    Linux preset of a 1088x612 screen, a VNC handoff's headed window also came out
    13 pixels shorter than the headless one, which a page could read as the
    handoff opened."""
    screen = preset.get("screen") or {}
    return (screen.get("availWidth") or 0) >= WINDOW[0] and (screen.get("availHeight") or 0) >= WINDOW[1]


def gpu_fits(preset):
    """Whether a macOS preset's GPU fits this machine's CPU: Apple's GPU on arm64, and an
    Intel or AMD one on x86_64.

    Firefox offers WebGPU on a Mac with Apple Silicon alone. Camoufox turns it on
    for a preset that names Apple's GPU. A page also reads the CPU from the NaN a
    float holds. An Intel Mac's preset on an ARM CPU, or an Apple one on an x86
    CPU, presents a pair that no Firefox on a Mac shows."""
    apple = (preset.get("webgl") or {}).get("unmaskedVendor") == "Apple"
    return apple == (platform.machine() == "aarch64")


def fits(preset, osname):
    """Whether a preset of osname fits this machine: its screen holds the window, and a
    macOS one's GPU fits the CPU."""
    return holds_window(preset) and (osname != "macos" or gpu_fits(preset))


def renderer(preset):
    """The GPU a preset names, for a log line."""
    return (preset.get("webgl") or {}).get("unmaskedRenderer") or "none named"


def misfit(preset, osname):
    """Why a preset of osname does not fit this machine, for a log line."""
    if not holds_window(preset):
        screen = preset.get("screen") or {}
        return "its screen, %sx%s less its taskbar, does not hold the %dx%d window" % (
            screen.get("availWidth"),
            screen.get("availHeight"),
            *WINDOW,
        )
    return "it names a GPU (%s) that does not fit this %s CPU" % (renderer(preset), platform.machine())


def drawn_preset(osname, stored):
    """The preset to present for osname: stored, the one kept in DATA_DIR, when it fits
    this machine, or else one drawn from the presets that fit. None when there is no
    stored one and camoufox has no presets for osname."""
    presets = ((load_presets(_ff_major()) or {}).get("presets") or {}).get(osname) or []
    fitting = [p for p in presets if fits(p, osname)]
    if stored is not None and (fits(stored, osname) or not fitting):
        return stored
    if stored is not None:
        why = misfit(stored, osname)
        log.warning("the stored %s identity does not fit: %s; drawing another", osname, why)
    if not fitting:
        log.warning(
            "camoufox has no %s preset that fits this %s CPU and a %dx%d window; drawing from all %d",
            osname,
            platform.machine(),
            *WINDOW,
            len(presets),
        )
        fitting = presets
    return random.choice(fitting) if fitting else None


def identity():
    """The launch options that make this browser the same machine every time."""
    kind, _, osname = IDENTITY.partition(":")
    osname = osname or "linux"
    if kind == "synthetic":
        # Drawn here, where Camoufox would draw it at launch, so the options of one
        # launch carry the machine it presents (BrowserHolder.options).
        return {"os": osname, "fingerprint": generate_fingerprint(os=osname), **rendering(osname)}
    path = os.path.join(DATA_DIR, "identity-%s.json" % osname)
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
    except FileNotFoundError:
        stored = None
    preset = drawn_preset(osname, stored)
    if preset is None:
        raise RuntimeError("camoufox has no %s presets" % osname)
    if preset is not stored:
        write_json(path, preset)
        log.info(
            "new %s identity: %s (GPU %s)",
            osname,
            preset.get("navigator", {}).get("userAgent", "?"),
            renderer(preset),
        )
    return {"fingerprint_preset": preset, **rendering(osname)}


def launch_options():
    return {**LAUNCH, **identity()}


# What a headed Firefox shows a page that the headless one does not, with WebGL
# off in both (LAUNCH): five system colours, which a headed one takes from GTK.
# These are the headless browser's, so a site reads one machine before, during
# and after a VNC handoff (tests/vnc_test.py holds them equal). What is left is one pixel of outerHeight,
# and what HEADED_WINDOWS and HEADED_ISOLATION below change.
HEADED_COLOURS = {
    "ui.accentcolor": "#0060df",
    "ui.highlight": "#3399ff",
    "ui.selecteditem": "#3399ff",
    "ui.-moz-dialog": "#f0f0f0",
    "ui.-moz-dialogtext": "#000000",
}


# Where a headed browser puts a window a page opens. The VNC view passes the
# person's pointer to the page and never to the browser's own toolbar, which it
# knows as the top of the screen. A page that opens a window with a size or a
# place of its own (window.open's features), or moves one, would put a toolbar
# where the view takes the page to be. So every window a page opens is a whole
# one at the screen's corner, no script moves or sizes one, and a blocked
# popup shows no bar with a button to the browser's settings. A page that
# opens a sized popup can read that it is whole: the one thing a page can tell
# apart here, and only by opening one.
HEADED_WINDOWS = {
    "browser.link.open_newwindow.restriction": 0,
    "dom.disable_window_move_resize": True,
    "privacy.popups.showBrowserMessage": False,
}


# A link to an address another program would open, such as mailto:, has a
# headed Firefox draw a dialog that asks which program, over the page, where
# the person's pointer reaches it. There is no such program in the container.
# With these the browser hands no address to another program and asks nothing.
HEADED_PROTOCOLS = {
    "network.protocol-handler.external-default": False,
    "network.protocol-handler.external.mailto": False,
}


# A page that asks to be isolated (Cross-Origin-Opener-Policy with
# Cross-Origin-Embedder-Policy) has Firefox put another site's frame in a
# process of its own, where this Camoufox's Playwright cannot follow it. A bot
# wall's challenge asks for that, and its checkbox is in such a frame. The
# secret sweep cannot read the frame, so it fails, and every click it guards
# is dropped: a person could not click anything on the page. With this pref off
# the frame stays where the sweep reads it.
#
# A page that asks can tell: crossOriginIsolated is false, and it has no
# SharedArrayBuffer. So it is off here alone, where a person needs to click,
# and the headless browser isolates as a stock Firefox does.
HEADED_ISOLATION = {"browser.tabs.remote.useCrossOriginOpenerPolicy": False}


def headed_options(display, guard_port, xauthority=None):
    """The launch options of a VNC handoff's headed browser, on the X display display:
    the ones the headless browser was last launched with, so a page reads the
    same machine. A synthetic identity's fingerprint is among them, drawn once
    for that launch. Every load of the whole browser is sent through the Guard
    on guard_port. xauthority is the file that holds the X server's cookie,
    which the browser needs to connect to it.

    A session's context has its own proxy setting, and that covers its tabs
    alone. A window the browser opens for itself is in no context, and would
    load straight from the container. The browser-wide proxy is what covers it."""
    opts = holder.options or launch_options()
    prefs = {
        **opts["firefox_user_prefs"],
        **HEADED_COLOURS,
        **HEADED_WINDOWS,
        **HEADED_PROTOCOLS,
        **HEADED_ISOLATION,
    }
    headed = {
        **opts,
        "headless": False,
        "virtual_display": display,
        "proxy": {"server": "socks5://127.0.0.1:%d" % guard_port},
        "firefox_user_prefs": prefs,
    }
    if xauthority:
        # The service's own environment, as a launch with none named takes it, and the cookie's file.
        headed["env"] = {**os.environ, "XAUTHORITY": xauthority}
    return headed


def jar_path(site):
    safe = re.sub(r"[^a-z0-9.-]", "_", site.lower())
    return os.path.join(DATA_DIR, "sites", safe + ".json")


def browser_build():
    """The installed browser, for the launch line: its version and build, and the
    first 8 hex digits of the sha256 camoufox recorded for its archive when it
    fetched it. Both come from the version.json beside the browser, and each is
    "unknown" when that file does not say."""
    try:
        with open(os.path.join(get_active_path() or INSTALL_DIR, "version.json"), encoding="utf-8") as f:
            meta = json.load(f)
        build = meta.get("build") or meta.get("release") or meta.get("tag")
        version = "-".join(str(part) for part in (meta.get("version"), build) if part)
        return version or "unknown", str(meta.get("sha256") or "")[:8] or "unknown"
    except Exception:  # the launch line is a record, and never the reason a launch fails
        return "unknown", "unknown"


def parents():
    """Each process's parent, by pid, read from /proc. Empty where there is none to read."""
    found = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        names = []
    for name in names:
        if name.isdigit():
            try:
                # The parent is the second field after the name, which ends at the last ")".
                with open("/proc/%s/stat" % name, encoding="ascii", errors="replace") as f:
                    found[int(name)] = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):  # it ended meanwhile
                continue
    return found


def family(roots):
    """roots and every process under them, children before parents."""
    above = parents()
    found = list(roots)
    generation = list(roots)
    while generation:
        generation = [child for child, parent in above.items() if parent in generation]
        found += generation
    return found[::-1]


def driver_ended(manager):
    """Whether Playwright's driver under manager ended without being asked to."""
    end = driver_end(manager)
    return end is not None and end.done()


def processes(manager):
    """The processes of the browser a manager launched, children before parents:
    Playwright's driver, the browser under it, and the browser's own. A headed
    browser launched on the same driver is among them.

    Empty when the manager has no driver yet."""
    driver = driver_pid(manager)
    return family([driver]) if driver is not None else []


def kill(manager):
    """Kill the browser a manager launched, and its driver. Returns how many processes."""
    pids = processes(manager)
    ended = driver_end(manager)
    if ended is not None:  # its error is one that nothing waits for
        ended.add_done_callback(taken)
    for pid in pids:
        with contextlib.suppress(OSError):  # it ended meanwhile
            os.kill(pid, signal.SIGKILL)
    return len(pids)


def taken(task):
    """A task nobody may be left waiting for is done: take its error."""
    if not task.cancelled():
        task.exception()


async def bounded(work, manager, seconds, what):
    """What work, the manager's launch or close, returns within seconds. Past that
    the browser's processes are killed and it is TimeoutError."""
    task = asyncio.ensure_future(work)
    task.add_done_callback(taken)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
    except asyncio.CancelledError:
        # The service is stopping. Nothing waits for this browser now.
        kill(manager)
        task.cancel()
        raise
    if done:
        return task.result()
    killed = kill(manager)
    task.cancel()
    await asyncio.wait({task}, timeout=KILLED_S)
    log.warning(
        "the browser would not %s within %ds, and %d of its processes were killed", what, seconds, killed
    )
    raise TimeoutError


class BrowserHolder:
    """One browser, a fresh context per scrape, relaunched when it dies or ages out.

    The browser is relaunched after RECYCLE_AFTER pages, which returns what the
    process has gathered. A page a session loads counts as one, like a scrape's.
    A preset identity (CAMOUFOX_IDENTITY=preset:<os>) is
    read back from its file at every launch, so sites see the same machine
    after a relaunch. Only a synthetic identity is drawn again. options holds
    the last launch's options, for a VNC handoff's headed browser.

    The age check runs when a load starts (begin) or ends (end), when a session
    closes (session_closed), and when the browser is asked for (ensure), as GET /
    does. It relaunches only while no load and no session has a page open. With
    RELAUNCH_STUCK on, a browser whose loads all time out is checked
    (load_timed_out), and relaunched the same way if it is the browser that does
    not load.

    A relaunch is a task of its own, so a caller that stops waiting for it,
    its request out of time or its client gone, leaves it running for the next
    one. The launch has LAUNCH_S and the close of the browser before it
    CLOSE_S. One that outlasts its bound has its processes killed.
    """

    def __init__(self):
        self.manager = None
        self.browser = None
        self.served = 0
        self.active = 0
        self.spoiled = False  # a page would not close, or none loads: relaunch at the first chance
        self.timed_out: set[str] = set()  # the sites whose loads timed out since one last ended otherwise
        self.checking: asyncio.Task | None = None  # the check of a browser that may be stuck
        self.recycling: asyncio.Task | None = None
        self.starting: asyncio.Task | None = None  # the relaunch under way
        self.lock = asyncio.Lock()
        self.options: dict | None = None  # the last launch's: see headed_options()
        # Sessions removed from `sessions` whose contexts are still open. A relaunch would
        # destroy the context while its account is saved or its VNC view is moved back.
        self.leaving: set[str] = set()

    def stale(self):
        """Whether the browser is due a relaunch and nothing has a page open in it."""
        aged = RECYCLE_AFTER > 0 and self.served >= RECYCLE_AFTER
        return (self.spoiled or aged) and self.active == 0 and not sessions and not self.leaving

    def load_timed_out(self, site, seconds):
        """A load of site ran out of time after that many seconds. The one that makes
        STUCK_SITES of them in a row starts a check of the browser."""
        if not RELAUNCH_STUCK or seconds < STUCK_LOAD_S:
            return
        self.timed_out.add(site)
        if len(self.timed_out) >= STUCK_SITES and (self.checking is None or self.checking.done()):
            self.timed_out.clear()
            self.checking = asyncio.create_task(self._check(self.browser))

    async def _check(self, browser):
        """Have browser relaunched if it does not load a page of the service's own. One
        that does is left alone, and the next check needs STUCK_SITES more."""
        works = browser is not None and await probe.loads(browser, PROBE_S)
        if self.browser is not browser:
            return  # relaunched meanwhile, for another reason
        if works:
            log.warning(
                "loads of %d sites in a row timed out, and the browser works: "
                "the sites are slow, or the exit is down",
                STUCK_SITES,
            )
            return
        log.warning(
            "loads of %d sites in a row timed out, and the browser loads nothing; "
            "it is relaunched once no load and no session is using it",
            STUCK_SITES,
        )
        self.spoiled = True
        self._retire()

    def load_answered(self):
        """A load ended any other way, a failure the browser named included: the browser
        is not stuck."""
        self.timed_out.clear()

    async def _ready(self):
        """Called holding the lock: the browser, launched or relaunched if need be.

        A caller cancelled here gives up the lock with the relaunch still under
        way, and the next caller waits for the same one."""
        if self.starting is None:
            # The driver's end is read before _watch's callback runs, so it is
            # checked here as well: a load in between would get the dead browser.
            if (
                self.browser is not None
                and self.browser.is_connected()
                and not driver_ended(self.manager)
                and not self.stale()
            ):
                return self.browser
            self.starting = asyncio.ensure_future(self._relaunch())
            self.starting.add_done_callback(self._started)
        return await asyncio.shield(self.starting)

    def _started(self, task):
        if self.starting is task:
            self.starting = None
        taken(task)

    async def _relaunch(self):
        """Close the browser there is, and launch one."""
        await self._close()
        options = launch_options()
        manager = AsyncCamoufox(**options)
        try:
            browser = await bounded(manager.__aenter__(), manager, LAUNCH_S, "launch")
        except TimeoutError:
            raise RuntimeError("the browser took longer than %d s to launch" % LAUNCH_S) from None
        self._watch(manager, browser)
        self.manager, self.browser, self.options = manager, browser, options
        self.served = 0
        self.spoiled = False
        self.timed_out.clear()
        log.info("browser launched (identity=%s version=%s sha256=%s)", IDENTITY, *browser_build())
        return browser

    def _watch(self, manager, browser):
        """Have the holder's browser report itself disconnected once the Playwright
        driver under it ends, so the next load or session relaunches both, as it
        does after the browser's own end.

        Playwright marks a browser disconnected when its driver says the browser
        has closed. A driver that is killed, by the OOM killer say, says nothing,
        and the browser goes on reporting itself connected while every call to
        it fails at once."""

        def ended(future):
            taken(future)
            if self.manager is manager and browser.is_connected():
                log.warning(
                    "Playwright's driver ended, and the browser with it; the next load relaunches both"
                )
                report_closed(browser)

        end = driver_end(manager)
        if end is not None:
            end.add_done_callback(ended)

    async def ensure(self):
        async with self.lock:
            return await self._ready()

    async def begin(self):
        """The browser for one load, with the load counted as open; end() closes the count.

        The count is raised under the lock, with no await after the age check,
        so a second load can neither pass the check while this one relaunches
        nor relaunch the browser this one is about to use.
        """
        async with self.lock:
            browser = await self._ready()
            self.active += 1
            self.served += 1
            return browser

    def end(self):
        """A load begun with begin() is over. Relaunches an aged browser, in the
        background, if that was the last page open."""
        self.active -= 1
        self._retire()

    def session_loaded(self):
        """A session loaded a page, which ages the browser as a scrape's load does. The
        session is not counted as an open load: stale() reads the list of sessions."""
        self.served += 1

    def session_leaving(self, sid):
        """Session sid is off the list, and uses the browser until session_closed(sid)."""
        self.leaving.add(sid)

    def session_closed(self, sid):
        """Session sid has closed. Relaunches an aged browser, in the background, if no
        other session is open and no load is."""
        self.leaving.discard(sid)
        self._retire()

    def _retire(self):
        if self.stale() and (self.recycling is None or self.recycling.done()):
            self.recycling = asyncio.create_task(self._recycle())

    async def _recycle(self):
        try:
            await self.ensure()
        except Exception as exc:  # the next load launches it, and reports why it cannot
            log.warning("browser relaunch failed: %s", log_line(exc))

    async def _close(self):
        manager, self.manager, self.browser = self.manager, None, None
        if manager is not None:
            # A dead browser cannot close cleanly, and one that will not close was killed.
            with contextlib.suppress(Exception):
                await bounded(manager.__aexit__(None, None, None), manager, CLOSE_S, "close")

    async def close(self):
        for task in (self.recycling, self.checking):
            if task is not None:
                task.cancel()
        async with self.lock:
            if self.starting is not None:
                # A relaunch nobody waited out. It ends within its own bounds.
                await asyncio.wait({self.starting})
            await self._close()


holder = BrowserHolder()


pages = asyncio.Semaphore(MAX_PAGES)


sessions: dict[str, "Session"] = {}  # session id -> the open Session; a caller may hold several


# -- contexts -----------------------------------------------------------------------------


# Seconds a context has to close.
DISCARD_S = 10


# Contexts being closed that nobody holds, each a task of its own, held until done.
discarding: set[asyncio.Task] = set()


async def discard(context):
    """Close a context nobody holds. One whose browser died is already gone."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(context.close(), DISCARD_S)


def dropped(context):
    """Close a context nobody holds, in a task of its own: the caller may be stopped, or
    may not wait on a browser that does not answer."""
    task = asyncio.ensure_future(discard(context))
    discarding.add(task)
    task.add_done_callback(discarding.discard)


def unwanted(making):
    """Done callback for new_context(): close the context its cancelled caller never received."""
    if making.cancelled() or making.exception() is not None:
        return
    dropped(making.result())


async def make_context(browser, **options):
    """browser.new_context(). Cancelling the caller does not cancel the browser's work, so a
    cancelled caller's context is closed when it arrives. Otherwise it would stay open, with
    its cookies, until the browser is relaunched."""
    making = asyncio.ensure_future(browser.new_context(**options))
    try:
        return await asyncio.shield(making)
    except asyncio.CancelledError:
        making.add_done_callback(unwanted)
        raise


def kept_state(path):
    """The storage state in the file at path, or None if there is no file. A blocked load
    deletes its site's jar, so a path that existed a moment ago can fail in Playwright.

    Any other error fails the session's open. An account opened without its cookies would
    overwrite them when it closes. Blocks on disk I/O."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


# -- the headed browser of a VNC handoff ----------------------------------------------


# Seconds a headed browser has to launch. A VNC handoff's view opens within
# handoff.VIEW_OPEN_S, and this is its share.
HEADED_LAUNCH_S = min(LAUNCH_S, 20)


# Seconds a headed browser has to close before its processes are killed. Less
# than the shared browser's CLOSE_S: a VNC view's whole teardown has to fit in
# the time a handoff's end gives it (vnc.TEARDOWN_S).
HEADED_CLOSE_S = 5


# One headed launch at a time: a launch finds its browser's processes as the
# driver's children that were not there before it.
headed_launching = asyncio.Lock()


class Headed:
    """One headed browser, a VNC handoff's own, launched on the holder's Playwright
    driver beside the headless one. A context can only be moved between two
    browsers one driver holds, since its pages and its handlers are that
    driver's objects.

    It lives while the holder's driver does: a relaunch of the headless browser
    stops the driver and this browser with it. The holder relaunches an aged
    browser only while no session is open or closing, and a VNC handoff's session
    is one of the two."""

    def __init__(self, browser, roots):
        self.browser = browser
        self.roots = roots  # its own processes directly under the driver

    def running(self):
        """Its processes that are still there."""
        return [pid for pid in family(self.roots) if os.path.exists("/proc/%d" % pid)]

    async def close(self):
        """Close it, and kill what is left of it. Returns how many processes were killed."""
        with contextlib.suppress(Exception):  # a dead browser cannot close cleanly
            await asyncio.wait_for(self.browser.close(), HEADED_CLOSE_S)
        until = asyncio.get_running_loop().time() + KILLED_S
        while self.running() and asyncio.get_running_loop().time() < until:
            await asyncio.sleep(0.1)
        left = self.running()
        for pid in left:
            with contextlib.suppress(OSError):  # it ended meanwhile
                os.kill(pid, signal.SIGKILL)
        if left:
            log.warning("a headed browser would not close, and %d of its processes were killed", len(left))
        return len(left)


async def launch_headed(display, guard_port, xauthority=None):
    """Launch a headed browser on the X display display, every load of it sent through
    the Guard on guard_port, with the X server's cookie in the file xauthority.
    Returns its Headed. A launch that fails or is stopped leaves no process behind."""
    async with headed_launching:
        headless = await holder.ensure()
        driver = driver_pid(holder.manager)
        if driver is None:
            raise RuntimeError("Playwright's driver was not found, so a headed browser's processes cannot be")
        before = {pid for pid, parent in parents().items() if parent == driver}

        def started():
            return [pid for pid, parent in parents().items() if parent == driver and pid not in before]

        try:
            browser = await asyncio.wait_for(
                AsyncNewBrowser(playwright_of(headless), **headed_options(display, guard_port, xauthority)),
                HEADED_LAUNCH_S,
            )
        except BaseException:
            for pid in family(started()):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            raise
        return Headed(browser, started())
