"""The browser and the identity it presents: one Camoufox, a fingerprint kept
across restarts, and a cookie jar per site.
"""

import asyncio
import contextlib
import json
import os
import re
from typing import TYPE_CHECKING

from camoufox.async_api import AsyncCamoufox
from camoufox.fingerprints import get_random_preset
from camoufox.utils import resolve_verstr

from .base import DATA_DIR, log, write_json

if TYPE_CHECKING:
    from .session import Session


MAX_PAGES = int(os.environ.get("MAX_CONCURRENT_PAGES", "3"))


RECYCLE_AFTER = int(os.environ.get("RECYCLE_AFTER", "200"))


IDENTITY = os.environ.get("CAMOUFOX_IDENTITY", "preset:linux")


LAUNCH = {
    "headless": True,
    "humanize": True,
    "locale": os.environ.get("CAMOUFOX_LOCALE", "en-US"),
    "config": {"timezone": os.environ.get("CAMOUFOX_TIMEZONE", "America/New_York")},
    "block_images": os.environ.get("BLOCK_IMAGES", "false") == "true",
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


class BrowserHolder:
    """One browser, a fresh context per scrape, relaunched when it dies or ages out.

    Every context in one browser shares its fingerprint, so a relaunch after
    RECYCLE_AFTER pages also rotates the identity sites see.
    """

    def __init__(self):
        self.manager = None
        self.browser = None
        self.served = 0
        self.active = 0
        self.lock = asyncio.Lock()

    async def ensure(self):
        async with self.lock:
            stale = self.served >= RECYCLE_AFTER and self.active == 0 and not sessions
            if self.browser is not None and self.browser.is_connected() and not stale:
                return self.browser
            await self._close()
            self.manager = AsyncCamoufox(**launch_options())
            self.browser = await self.manager.__aenter__()
            self.served = 0
            log.info("browser launched (identity=%s)", IDENTITY)
            return self.browser

    async def _close(self):
        if self.manager is not None:
            # A dead browser cannot close cleanly.
            with contextlib.suppress(Exception):
                await self.manager.__aexit__(None, None, None)
        self.manager = None
        self.browser = None

    async def close(self):
        async with self.lock:
            await self._close()


holder = BrowserHolder()


pages = asyncio.Semaphore(MAX_PAGES)


sessions: dict[str, "Session"] = {}  # caller -> its open Session
