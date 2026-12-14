"""The browser and the identity it presents: one Camoufox, a fingerprint kept
across restarts, and a cookie jar per site.
"""

import asyncio
import contextlib
import json
import os
import re
import sys
from typing import TYPE_CHECKING

from camoufox.async_api import AsyncCamoufox
from camoufox.fingerprints import get_random_preset
from camoufox.multiversion import get_active_path
from camoufox.pkgman import INSTALL_DIR
from camoufox.utils import resolve_verstr

from .base import DATA_DIR, first_line, flag, log, whole, write_json

if TYPE_CHECKING:
    from .session import Session


MAX_PAGES = whole("MAX_CONCURRENT_PAGES", 3, 1, 100)


# Loads before the browser is relaunched; 0 never relaunches an aged one.
RECYCLE_AFTER = whole("RECYCLE_AFTER", 200, 0)


IDENTITY = os.environ.get("CAMOUFOX_IDENTITY", "").strip() or "preset:linux"
if not re.fullmatch(r"(?:preset|synthetic):(?:linux|macos|windows)", IDENTITY):
    sys.exit(
        "CAMOUFOX_IDENTITY is %r: it takes preset:<os> or synthetic:<os>, where <os> is linux, "
        "macos or windows." % IDENTITY
    )


LAUNCH = {
    "headless": True,
    "humanize": True,
    "locale": os.environ.get("CAMOUFOX_LOCALE", "").strip() or "en-US",
    "config": {"timezone": os.environ.get("CAMOUFOX_TIMEZONE", "").strip() or "America/New_York"},
    "block_images": flag("BLOCK_IMAGES", False),
    # Both act only on a context behind a proxy. Every context that loads a site
    # has one, since each session and each API load goes through its own Guard.
    # Without them Firefox sends localhost and WebRTC around the Guard.
    "firefox_user_prefs": {
        "network.proxy.allow_hijacking_localhost": True,
        "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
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


class BrowserHolder:
    """One browser, a fresh context per scrape, relaunched when it dies or ages out.

    The browser is relaunched after RECYCLE_AFTER pages, which returns what the
    process has gathered. A preset identity (CAMOUFOX_IDENTITY=preset:<os>) is
    read back from its file at every launch, so sites see the same machine
    after a relaunch. Only a synthetic identity is drawn again.

    The age check runs when a load starts (begin) and when one ends (end), and
    relaunches only while no load and no session has a page open.
    """

    def __init__(self):
        self.manager = None
        self.browser = None
        self.served = 0
        self.active = 0
        self.spoiled = False  # a page would not close: relaunch at the first chance
        self.recycling: asyncio.Task | None = None
        self.lock = asyncio.Lock()

    def stale(self):
        """Whether the browser is due a relaunch and nothing has a page open in it."""
        aged = RECYCLE_AFTER > 0 and self.served >= RECYCLE_AFTER
        return (self.spoiled or aged) and self.active == 0 and not sessions

    async def _ready(self):
        """Called holding the lock: the browser, launched or relaunched if need be."""
        if self.browser is not None and self.browser.is_connected() and not self.stale():
            return self.browser
        await self._close()
        self.manager = AsyncCamoufox(**launch_options())
        self.browser = await self.manager.__aenter__()
        self.served = 0
        self.spoiled = False
        log.info("browser launched (identity=%s version=%s sha256=%s)", IDENTITY, *browser_build())
        return self.browser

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
        if self.stale() and (self.recycling is None or self.recycling.done()):
            self.recycling = asyncio.create_task(self._recycle())

    async def _recycle(self):
        try:
            await self.ensure()
        except Exception as exc:  # the next load launches it, and reports why it cannot
            log.warning("browser relaunch failed: %s", first_line(exc))

    async def _close(self):
        if self.manager is not None:
            # A dead browser cannot close cleanly.
            with contextlib.suppress(Exception):
                await self.manager.__aexit__(None, None, None)
        self.manager = None
        self.browser = None

    async def close(self):
        if self.recycling is not None:
            self.recycling.cancel()
        async with self.lock:
            await self._close()


holder = BrowserHolder()


pages = asyncio.Semaphore(MAX_PAGES)


sessions: dict[str, "Session"] = {}  # session id -> the open Session; a caller may hold several
