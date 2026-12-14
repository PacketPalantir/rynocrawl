"""The Pacer: how often the service may load a page from one site, and from all
of them.
"""

import asyncio
import collections
import os
import random
import time

from .base import log


SITE_GAP_MIN_MS = int(os.environ.get("SITE_GAP_MIN_MS", "3000"))


SITE_GAP_MAX_MS = int(os.environ.get("SITE_GAP_MAX_MS", "9000"))


GLOBAL_PER_MINUTE = int(os.environ.get("GLOBAL_PER_MINUTE", "20"))


# The ceiling on a sustained run. GLOBAL_PER_MINUTE alone lets a caller in a
# loop load 1200 pages an hour from the shared address, one site after another.
# 0 turns it off.
GLOBAL_PER_HOUR = int(os.environ.get("GLOBAL_PER_HOUR", "120"))


BLOCK_COOLDOWN_S = int(os.environ.get("BLOCK_COOLDOWN_S", "900"))


MAX_QUEUE_MS = int(os.environ.get("MAX_QUEUE_MS", "60000"))


def site_gap():
    """Seconds to leave a site alone after a load, random within the configured range."""
    return random.uniform(SITE_GAP_MIN_MS, max(SITE_GAP_MIN_MS, SITE_GAP_MAX_MS)) / 1000


class Refused(Exception):
    """Not loaded, to protect the shared address. Answered 429 with the reason."""


class Cooling(Refused):
    """Refused because the site blocked us within the last BLOCK_COOLDOWN_S. The one
    refusal that is the site's doing, so the outcome log counts it."""


class Pacer:
    """The rate limits. Single-threaded asyncio, so plain dicts are safe."""

    def __init__(self):
        self.site_locks = collections.defaultdict(asyncio.Lock)
        self.site_next = {}
        self.cooling = {}
        self.recent: collections.deque[float] = collections.deque()  # loads in the last minute
        self.hour: collections.deque[float] = collections.deque()  # loads in the last hour
        self.global_lock = asyncio.Lock()

    def snapshot(self):
        """What GET / reports of the Pacer's state: nothing yet."""
        return {}

    def cooling_left(self, site):
        until = self.cooling.get(site, 0)
        return max(0, until - time.monotonic())

    def check_cooling(self, site):
        """Raise Cooling while site is left alone after a block."""
        left = self.cooling_left(site)
        if left:
            raise Cooling("%s blocked us recently; cooling down for %ds more" % (site, left))

    def block(self, site):
        self.cooling[site] = time.monotonic() + BLOCK_COOLDOWN_S
        log.warning(
            "%s still blocked after the challenge wait; leaving it alone for %ds", site, BLOCK_COOLDOWN_S
        )

    async def _global_slot(self, deadline):
        async with self.global_lock:
            while True:
                now = time.monotonic()
                while self.recent and now - self.recent[0] >= 60:
                    self.recent.popleft()
                while self.hour and now - self.hour[0] >= 3600:
                    self.hour.popleft()
                waits: list[tuple[float, str]] = []
                if len(self.recent) >= GLOBAL_PER_MINUTE:
                    waits.append(
                        (
                            60 - (now - self.recent[0]),
                            "global page-load limit reached (%d per minute)" % GLOBAL_PER_MINUTE,
                        )
                    )
                if GLOBAL_PER_HOUR and len(self.hour) >= GLOBAL_PER_HOUR:
                    free = 3600 - (now - self.hour[0])
                    waits.append(
                        (
                            free,
                            "hourly page-load limit reached (%d an hour); the next load frees in %ds"
                            % (GLOBAL_PER_HOUR, free),
                        )
                    )
                if not waits:
                    self.recent.append(now)
                    self.hour.append(now)
                    return
                wait, why = max(waits)
                if now + wait > deadline:
                    raise Refused(why)
                await asyncio.sleep(wait)

    async def wait_turn(self, site, deadline):
        """Called holding the site's lock: space loads out, then take a global slot."""
        self.check_cooling(site)
        gap = self.site_next.get(site, 0) - time.monotonic()
        if gap > 0:
            if time.monotonic() + gap > deadline:
                raise Refused("%s is rate limited; next load allowed in %dms" % (site, gap * 1000))
            await asyncio.sleep(gap)
        await self._global_slot(deadline)
        self.site_next[site] = time.monotonic() + site_gap()


pacer = Pacer()
