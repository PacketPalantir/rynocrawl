"""The Pacer: how often the service may load a page from one site, and from all
of them.
"""

import asyncio
import collections
import contextlib
import random
import time

from .base import log, whole
from .injection import safe_host


SITE_GAP_MIN_MS = whole("SITE_GAP_MIN_MS", 3000, 0, 86_400_000)


SITE_GAP_MAX_MS = whole("SITE_GAP_MAX_MS", 9000, 0, 86_400_000)


# 0 turns it off, as for GLOBAL_PER_HOUR.
GLOBAL_PER_MINUTE = whole("GLOBAL_PER_MINUTE", 20, 0)


# The ceiling on a sustained run. GLOBAL_PER_MINUTE alone lets a caller in a
# loop load 1200 pages an hour from the shared address, one site after another.
# 0 turns it off.
GLOBAL_PER_HOUR = whole("GLOBAL_PER_HOUR", 120, 0)


# 0 turns it off.
BLOCK_COOLDOWN_S = whole("BLOCK_COOLDOWN_S", 900, 0, 30 * 86400)


MAX_QUEUE_MS = whole("MAX_QUEUE_MS", 60000, 0, 86_400_000)


def site_gap():
    """Seconds to leave a site alone after a load, random within the configured range."""
    return random.uniform(SITE_GAP_MIN_MS, max(SITE_GAP_MIN_MS, SITE_GAP_MAX_MS)) / 1000


# The refusal kinds, each also the result word of its outcome line: the site's
# own gap, the global caps, a site lock held past the wait, and a block's cooldown.
KINDS = ("gap", "minute", "hour", "busy", "cooling")


def named(site):
    """site as a refusal names it to the caller: through safe_host, or "the site"."""
    return safe_host(site) or "the site"


class Refused(Exception):
    """Not loaded, to protect the shared address. Answered 429 with the reason.

    kind is one of KINDS, and is what the outcome log calls the refusal."""

    def __init__(self, message, kind="gap"):
        super().__init__(message)
        self.kind = kind


class Cooling(Refused):
    """Refused because the site blocked us within the last BLOCK_COOLDOWN_S: the one
    refusal that is the site's doing."""

    def __init__(self, message):
        super().__init__(message, "cooling")


class Turn:
    """What one load took from the Pacer for its turn: the time it was counted in
    the minute and the hour, and the gap it set for its site."""

    def __init__(self, site):
        self.site = site
        self.counted: float | None = None
        self.gap: float | None = None


class Pacer:
    """The rate limits. Single-threaded asyncio, so plain dicts are safe, and a check
    followed by its change with no await between them needs no lock.

    A site's entries (its lock, the end of its gap, its cooldown) are dropped
    once nothing uses the site and they have run out: see prune().
    """

    def __init__(self):
        self.site_locks = collections.defaultdict(asyncio.Lock)
        self.site_next = {}
        self.cooling = {}
        self.users: dict[str, int] = {}  # site -> the loads holding or waiting for its lock
        self.recent: collections.deque[float] = collections.deque()  # loads in the last minute
        self.hour: collections.deque[float] = collections.deque()  # loads in the last hour

    def expire(self, now):
        """Forget the loads that have left the minute and the hour."""
        while self.recent and now - self.recent[0] >= 60:
            self.recent.popleft()
        while self.hour and now - self.hour[0] >= 3600:
            self.hour.popleft()

    def snapshot(self):
        """What GET / reports of the Pacer's state: the loads counted against each
        global cap beside the cap (perHour 0 is no cap), and each cooling site with
        its seconds left."""
        now = time.monotonic()
        self.expire(now)
        return {
            "minute": len(self.recent),
            "perMinute": GLOBAL_PER_MINUTE,
            "hour": len(self.hour),
            "perHour": GLOBAL_PER_HOUR,
            "cooling": {site: int(until - now) + 1 for site, until in self.cooling.items() if until > now},
        }

    def cooling_left(self, site):
        until = self.cooling.get(site, 0)
        return max(0, until - time.monotonic())

    def check_cooling(self, site):
        """Raise Cooling while site is left alone after a block."""
        left = self.cooling_left(site)
        if left:
            raise Cooling("%s blocked us recently; cooling down for %ds more" % (named(site), left))

    def block(self, site):
        self.cooling[site] = time.monotonic() + BLOCK_COOLDOWN_S
        log.warning(
            "%s still blocked after the challenge wait; leaving it alone for %ds", site, BLOCK_COOLDOWN_S
        )

    def prune(self):
        """Drop what has run out for every site nothing is using: a gap or a cooldown
        that has ended, and a lock nobody holds or waits for."""
        now = time.monotonic()
        for timed in (self.site_next, self.cooling):
            for site in [s for s, until in timed.items() if until <= now and s not in self.users]:
                del timed[site]
        for site in [
            s
            for s, lock in self.site_locks.items()
            # _waiters covers a caller that took the lock from site_locks itself.
            if s not in self.users and not lock.locked() and not getattr(lock, "_waiters", None)
        ]:
            del self.site_locks[site]

    @contextlib.asynccontextmanager
    async def hold(self, site, deadline):
        """The site's turn, held for the body of the with block.

        Waits until deadline (a monotonic time) for the site's lock, its gap and
        a global slot, and raises Refused, with its kind, when one of them would
        take longer. Leaving the block frees the lock and prunes. The block is
        given the Turn, which refund() takes back when the load was never made.
        """
        self.check_cooling(site)
        self.users[site] = self.users.get(site, 0) + 1
        lock = self.site_locks[site]
        held = False
        try:
            # The refusal names the wait this caller had, which a session sets shorter.
            waited = max(0.1, deadline - time.monotonic())
            try:
                await asyncio.wait_for(lock.acquire(), waited)
            except TimeoutError:
                raise Refused(
                    "%s is busy with another load for longer than %ds" % (named(site), round(waited)),
                    "busy",
                ) from None
            held = True
            turn = Turn(site)
            await self.wait_turn(site, deadline, turn)
            yield turn
        finally:
            if held:
                lock.release()
            self.users[site] -= 1
            if not self.users[site]:
                del self.users[site]
            self.prune()

    async def _global_slot(self, deadline):
        """Take one load from the global caps, waiting for it until deadline. Returns
        the time the load is counted at.

        No lock is held across the sleep, so a waiter with time to spare never
        keeps one without it from its refusal. The check and the append have no
        await between them, so two waiters cannot take the same slot.
        """
        while True:
            now = time.monotonic()
            self.expire(now)
            waits: list[tuple[float, str, str]] = []
            if GLOBAL_PER_MINUTE and len(self.recent) >= GLOBAL_PER_MINUTE:
                waits.append(
                    (
                        60 - (now - self.recent[0]),
                        "minute",
                        "global page-load limit reached (%d per minute)" % GLOBAL_PER_MINUTE,
                    )
                )
            if GLOBAL_PER_HOUR and len(self.hour) >= GLOBAL_PER_HOUR:
                free = 3600 - (now - self.hour[0])
                waits.append(
                    (
                        free,
                        "hour",
                        "hourly page-load limit reached (%d an hour); the next load frees in %ds"
                        % (GLOBAL_PER_HOUR, free),
                    )
                )
            if not waits:
                self.recent.append(now)
                self.hour.append(now)
                return now
            wait, kind, why = max(waits)
            if now + wait > deadline:
                raise Refused(why, kind)
            await asyncio.sleep(wait)

    def refund(self, turn):
        """Give back what a load that was never made took for its turn: its place in
        the minute and in the hour, and the gap it set for its site. Called
        holding the site's lock, as the block of hold() does.

        The gap goes only while it is still the one this turn set. The gap before
        it had run out, or the turn would not have come.
        """
        if turn.counted is not None:
            for counted in (self.recent, self.hour):
                with contextlib.suppress(ValueError):  # it has left the minute or the hour
                    counted.remove(turn.counted)
            turn.counted = None
        if turn.gap is not None and self.site_next.get(turn.site) == turn.gap:
            del self.site_next[turn.site]
        turn.gap = None

    async def wait_turn(self, site, deadline, turn=None):
        """Called holding the site's lock: space loads out, then take a global slot.
        turn, when given, records what was taken.

        The gap is slept under the site's lock, which only another load of the
        same site wants, and that load waits for it no longer than its own deadline.
        """
        self.check_cooling(site)
        gap = self.site_next.get(site, 0) - time.monotonic()
        if gap > 0:
            if time.monotonic() + gap > deadline:
                why = "%s is rate limited; next load allowed in %dms" % (named(site), gap * 1000)
                raise Refused(why, "gap")
            await asyncio.sleep(gap)
        counted = await self._global_slot(deadline)
        gap = self.site_next[site] = time.monotonic() + site_gap()
        if turn is not None:
            turn.counted, turn.gap = counted, gap


pacer = Pacer()
