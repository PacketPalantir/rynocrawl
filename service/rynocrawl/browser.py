"""The browser and the identity it presents: one Camoufox, a fingerprint kept
across restarts, and a cookie jar per site.
"""

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
from typing import TYPE_CHECKING

from camoufox.async_api import AsyncCamoufox
from camoufox.fingerprints import get_random_preset
from camoufox.multiversion import get_active_path
from camoufox.pkgman import INSTALL_DIR
from camoufox.utils import resolve_verstr

from .base import DATA_DIR, flag, log, log_line, whole, write_json

if TYPE_CHECKING:
    from .session import Session


MAX_PAGES = whole("MAX_CONCURRENT_PAGES", 3, 1, 100)


# Loads before the browser is relaunched; 0 never relaunches an aged one.
RECYCLE_AFTER = whole("RECYCLE_AFTER", 200, 0)


# Seconds the browser has to launch. A launch still going then is killed, and
# the load that asked for it fails.
LAUNCH_S = whole("LAUNCH_S", 60, 5, 3600)


# Seconds to close a page with its context, or the browser, before it is given
# up on. A browser that will not close is killed.
CLOSE_S = 10


# Seconds a killed browser's launch or close is given to notice.
KILLED_S = 2


IDENTITY = os.environ.get("CAMOUFOX_IDENTITY", "").strip() or "preset:linux"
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
        **UNASKED,
    },
}


def _ff_major():
    try:
        return resolve_verstr(None).split(".", 1)[0]
    except Exception:  # None lets camoufox choose the preset file
        return None


def identity():
    """The launch options that make this browser the same machine every time."""
    kind, _, osname = IDENTITY.partition(":")
    if kind == "synthetic":
        return {"os": osname or "linux"}
    path = os.path.join(DATA_DIR, "identity-%s.json" % osname)
    try:
        with open(path, encoding="utf-8") as f:
            preset = json.load(f)
    except FileNotFoundError:
        preset = get_random_preset(os=osname, ff_version=_ff_major())
        if not preset:
            raise RuntimeError("camoufox has no %s presets" % osname) from None
        write_json(path, preset)
        log.info("new %s identity: %s", osname, preset.get("navigator", {}).get("userAgent", "?"))
    return {"fingerprint_preset": preset}


def launch_options():
    return {**LAUNCH, **identity()}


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


def processes(manager):
    """The processes of the browser a manager launched, children before parents:
    Playwright's driver, the browser under it, and the browser's own.

    Neither camoufox nor Playwright's API names them. The driver is the
    transport's subprocess, which is not part of Playwright's API, so a release
    may move it. The rest are found under it in /proc. Empty when the manager
    has no driver yet, or its place has moved."""
    try:
        driver = manager._connection._transport._proc.pid
    except AttributeError:
        return []
    parents = {}
    try:
        names = os.listdir("/proc")
    except OSError:  # no /proc to read: the driver alone
        names = []
    for name in names:
        if name.isdigit():
            try:
                # The parent is the second field after the name, which ends at the last ")".
                with open("/proc/%s/stat" % name, encoding="ascii", errors="replace") as f:
                    parents[int(name)] = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):  # it ended meanwhile
                continue
    found = [driver]
    generation = [driver]
    while generation:
        generation = [child for child, parent in parents.items() if parent in generation]
        found += generation
    return found[::-1]


def kill(manager):
    """Kill the browser a manager launched, and its driver. Returns how many processes."""
    pids = processes(manager)
    with contextlib.suppress(AttributeError):
        # The driver's end is an error on a future of Playwright's that nothing waits for.
        manager._connection._transport.on_error_future.add_done_callback(taken)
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
    after a relaunch. Only a synthetic identity is drawn again.

    The age check runs when a load starts (begin), when one ends (end) and when
    a session closes (session_closed), and relaunches only while no load and no
    session has a page open.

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
        self.spoiled = False  # a page would not close: relaunch at the first chance
        self.recycling: asyncio.Task | None = None
        self.starting: asyncio.Task | None = None  # the relaunch under way
        self.lock = asyncio.Lock()

    def stale(self):
        """Whether the browser is due a relaunch and nothing has a page open in it."""
        aged = RECYCLE_AFTER > 0 and self.served >= RECYCLE_AFTER
        return (self.spoiled or aged) and self.active == 0 and not sessions

    async def _ready(self):
        """Called holding the lock: the browser, launched or relaunched if need be.

        A caller cancelled here gives up the lock with the relaunch still under
        way, and the next caller waits for the same one."""
        if self.starting is None:
            if self.browser is not None and self.browser.is_connected() and not self.stale():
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
        manager = AsyncCamoufox(**launch_options())
        try:
            browser = await bounded(manager.__aenter__(), manager, LAUNCH_S, "launch")
        except TimeoutError:
            raise RuntimeError("the browser took longer than %d s to launch" % LAUNCH_S) from None
        self.manager, self.browser = manager, browser
        self.served = 0
        self.spoiled = False
        log.info("browser launched (identity=%s version=%s sha256=%s)", IDENTITY, *browser_build())
        return browser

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

    def session_closed(self):
        """A session has closed. Relaunches an aged browser, in the background, if no
        other session is open and no load is."""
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
        if self.recycling is not None:
            self.recycling.cancel()
        async with self.lock:
            if self.starting is not None:
                # A relaunch nobody waited out. It ends within its own bounds.
                await asyncio.wait({self.starting})
            await self._close()


holder = BrowserHolder()


pages = asyncio.Semaphore(MAX_PAGES)


sessions: dict[str, "Session"] = {}  # session id -> the open Session; a caller may hold several
