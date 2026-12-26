"""The Pacer: how often the service may load a page from one site, and from all
of them.
"""

import asyncio
import collections
import contextlib
import random
import time
from typing import NamedTuple

from .base import log, whole
from .handoff_settings import HANDOFF_TTL_S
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


# How long a walled site is held for the session it walled when that session's
# token may open a handoff (HANDOFF_CALLERS): the time its agent has to ask a
# person to finish the page. Only that session loads the site meanwhile, and
# the site's rest starts when the grace ends. 0 turns the grace off, and such a
# wall starts the rest at once, as every other token's does.
GRACE_S = whole("HANDOFF_GRACE_S", 90, 0, 600)


# The longest a claimed load (Pacer.claim) may hold its site before it is judged, or
# GRACE_S when that is longer: a session's navigation, its challenge wait and its
# settle, with time to spare.
CLAIM_S = 120


# The longest a hold lasts from when hold_for() sets it, whatever its until
# says. A handoff ends before this. The bound keeps a hold whose handoff never
# ends, or an until on the wrong clock, from shutting a site away for good.
HOLD_MAX_S = max(3600, HANDOFF_TTL_S)


def site_gap():
    """Seconds to wait between two loads of a site. Random within the configured range,
    because a fixed interval identifies an automated client."""
    return random.uniform(SITE_GAP_MIN_MS, max(SITE_GAP_MIN_MS, SITE_GAP_MAX_MS)) / 1000


# The refusal kinds, each also the result word of its outcome line: the site's
# own gap, the global caps, a site lock or every page slot taken for the whole wait, and
# a block's cooldown.
KINDS = ("gap", "minute", "hour", "busy", "cooling")


def named(site):
    """site as a refusal names it to the caller: through safe_host, or "the site"."""
    return safe_host(site) or "the site"


class Refused(Exception):
    """Not loaded, to protect the shared address. A scrape reports it as a 429 in
    metadata.statusCode, a session as a note, and map and crawl as an HTTP 429 when
    their first load is refused.

    kind is one of KINDS, and is what the outcome log calls the refusal."""

    def __init__(self, message, kind="gap"):
        super().__init__(message)
        self.kind = kind


class Cooling(Refused):
    """Refused because the site blocked us within the last BLOCK_COOLDOWN_S, or is
    held for the session it blocked: the one refusal that is the site's doing."""

    def __init__(self, message):
        super().__init__(message, "cooling")


class Hold(NamedTuple):
    """A walled site kept for the session it walled, through its grace and any
    handoff after it.

    owner names the session: a session passes its id. until is the
    time.monotonic() at which the hold ends, and handoff says whether a
    handoff has extended it past the grace.

    claimed marks a grace taken on a site that was already cooling (claim()).
    spent says its one load has met the wall again: owner then loads nothing
    more of the site until it asks for a handoff."""

    owner: str
    until: float
    handoff: bool
    claimed: bool = False
    spent: bool = False


class Turn:
    """What one load took from the Pacer for its turn: the time it was counted in
    the minute and the hour, the gap it set for its site, and the cooldown's end
    when it claimed a cooling site."""

    def __init__(self, site):
        self.site = site
        self.counted: float | None = None
        self.gap: float | None = None
        self.cooled: float | None = None


class Pacer:
    """The rate limits. Single-threaded asyncio, so plain dicts are safe, and a check
    followed by its change with no await between them needs no lock.

    A site's entries (its lock, the end of its gap, its cooldown, its hold) are
    dropped once nothing uses the site and they have run out: see prune().

    A walled site may be held for the session it walled, which alone loads it
    while the hold lasts. grace() starts a hold, hold_for() extends it to a
    handoff's end and release() ends it. Every time is a time.monotonic() value,
    the clock asyncio's own loop keeps.

    A site has one grace in each window: from a grace's start to the end of the
    rest that was set to follow it. A page that clears within its grace frees
    the site with no rest, and without the window a session could meet the
    wall, load a clean page of the site and meet the wall again for as long as
    it liked, with a new grace each time and never a rest. The second wall in a
    window gets no grace, so it starts the rest, as any other token's wall does.

    A session that may ask for a handoff can take that one grace late, on a site
    already cooling from another load's wall: see claim(). It is the window's
    one grace all the same, so a site rests at most once more for it.
    """

    def __init__(self):
        self.site_locks = collections.defaultdict(asyncio.Lock)
        self.site_next = {}
        self.cooling = {}
        # site -> the session it is held for. A hold's site also has a cooling
        # entry, which runs on from the hold's end, so every other load is
        # refused through the hold and the rest after it.
        self.held: dict[str, Hold] = {}
        # site -> when it may next be given a grace: the end of the rest its last
        # hold was set to be followed by, whether or not that rest was served.
        self.graced: dict[str, float] = {}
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

    def check_cooling(self, site, owner=None, may_claim=False):
        """Raise Cooling while site is left alone: after a block, or while it is held
        for a session other than owner. The session it is held for passes until
        its hold ends, and is refused with the rest from then. may_claim lets a
        load through that claim() would take the cooling site for."""
        held = self.held.get(site)
        if held is not None and time.monotonic() < held.until:
            if owner is not None and owner == held.owner:
                if held.spent and not held.handoff:
                    raise Cooling(
                        "%s is cooling down, and this session has had its one load of it; ask for a "
                        "handoff within %ds, or leave it alone" % (named(site), held.until - time.monotonic())
                    )
                return
            # A cleared handoff frees the site sooner, so the time is the most it waits.
            raise Cooling(
                "%s blocked us recently and is held for the session it blocked; cooling down for up "
                "to %ds more" % (named(site), self.cooling_left(site))
            )
        left = self.cooling_left(site)
        if left and not (may_claim and self.claimable(site)):
            raise Cooling("%s blocked us recently; cooling down for %ds more" % (named(site), left))

    def block(self, site):
        """Leave site alone for BLOCK_COOLDOWN_S. A site held for a session rests from
        the end of its hold, so a wall that another load meets meanwhile leaves the
        hold as it was."""
        start = time.monotonic()
        held = self.held.get(site)
        if held is not None:
            start = max(start, held.until)
        self.cooling[site] = start + BLOCK_COOLDOWN_S
        log.warning(
            "%s still blocked after the challenge wait; leaving it alone for %ds", site, BLOCK_COOLDOWN_S
        )

    def grace(self, site, owner):
        """Hold site, which has just walled the session owner names, for that session
        alone for GRACE_S: the time its agent has to ask a person to finish the
        page. Every other load of site is refused as cooling meanwhile. The site's
        rest starts when the grace ends, unless hold_for() extends the hold to a
        handoff first.

        True when owner holds site: the grace began, or owner held the site
        already, and a second wall within its hold leaves the end where it was.
        The wall a claimed hold's load meets spends it. The time to ask starts
        there, and the site's rest is a whole one from the hold's end.
        False, holding nothing, when the grace is off, or site is held for
        another session, already cooling, or has had its grace for this window
        (graced). The caller then blocks the site, as for any wall.
        """
        if not GRACE_S:
            return False
        now = time.monotonic()
        held = self.held.get(site)
        if held is not None and now < held.until:
            if held.owner == owner and held.claimed and not held.spent:
                until = now + GRACE_S
                self.held[site] = held._replace(until=until, spent=True)
                self.cooling[site] = self.graced[site] = until + BLOCK_COOLDOWN_S
            return held.owner == owner
        if self.cooling_left(site) or now < self.graced.get(site, 0):
            return False
        until = now + GRACE_S
        self.held[site] = Hold(owner, until, False)
        self.cooling[site] = self.graced[site] = until + BLOCK_COOLDOWN_S
        log.warning(
            "%s still blocked after the challenge wait; held %ds for a handoff, then left alone for %ds",
            site,
            GRACE_S,
            BLOCK_COOLDOWN_S,
        )
        return True

    def claimable(self, site):
        """Whether claim() would take site, which is cooling and held for no one: the
        grace is on, and the site has had none in this window."""
        return bool(GRACE_S) and time.monotonic() >= self.graced.get(site, 0)

    def claim(self, site, owner, turn):
        """Take a cooling site's one grace for a load of owner's, a session that may ask
        for a handoff, whose turn has come. The load is let through so a person can
        be handed the wall it is expected to meet.

        The hold lasts until the load is judged, CLAIM_S or GRACE_S at most, whichever
        is longer, and the rest goes on under it: it ends when it was to end, or with the hold when that is
        later. A wall starts it again, after a grace (grace()). No wall frees the
        site (clear_grace()), and a load that ends any other way ends the claim
        (spend()). True when owner may load site: it claimed it, holds it
        already, or site is not cooling. False, changing nothing, when another
        took it while owner waited, owner's one load of it is spent, or its
        window's grace is gone.
        """
        now = time.monotonic()
        held = self.held.get(site)
        if held is not None and now < held.until:
            return held.owner == owner and (held.handoff or not held.spent)
        if not self.cooling_left(site):
            return True
        if not self.claimable(site):
            return False
        until = now + max(GRACE_S, CLAIM_S)
        turn.cooled = self.cooling[site]
        self.held[site] = Hold(owner, until, False, claimed=True)
        self.cooling[site] = max(turn.cooled, until)
        self.graced[site] = until + BLOCK_COOLDOWN_S
        log.info("%s is cooling; one load let through for a handoff", site)
        return True

    def spend(self, site, owner):
        """End a claim whose one load is over and met no wall and no clean page: it
        failed, or never came. There is nothing a person could finish, so the
        site is held for no one, and its rest goes on as it was. The window's
        grace is used. A claim whose load met the wall, and a hold owner did not
        claim, are left alone."""
        held = self.held.get(site)
        if held is not None and held.owner == owner and held.claimed and not held.spent:
            del self.held[site]

    def held_left(self, site, owner):
        """Seconds left of owner's hold on site, or 0 when owner holds no live hold there."""
        held = self.held.get(site)
        if held is None or held.owner != owner:
            return 0
        return max(0, held.until - time.monotonic())

    def hold_for(self, site, owner, until):
        """Extend owner's hold on site to until, a time.monotonic() value: the latest
        end of the handoff owner's session has asked for. Only owner's loads of
        site pass until then. The site's rest starts at until, unless release()
        comes first. A hold never shortens, and lasts at most HOLD_MAX_S from now.

        True when the hold was extended. False, changing nothing, when owner holds
        no live hold on site: the site never walled the session, or its grace ran
        out and its rest began. The handoff then holds nothing at the Pacer, and
        its loads of site are paced, or refused while the site cools, as any
        session's are. Called again for a later handoff, it extends the hold
        again.
        """
        now = time.monotonic()
        held = self.held.get(site)
        if held is None or held.owner != owner or now >= held.until:
            return False
        until = max(held.until, min(until, now + HOLD_MAX_S))
        self.held[site] = Hold(owner, until, True)
        self.cooling[site] = self.graced[site] = until + BLOCK_COOLDOWN_S
        log.info("%s held for a handoff for up to %ds", site, until - now)
        return True

    def handoff_can_hold(self, site, owner):
        """Whether a handoff of owner's session, asked for now on a walled page of site,
        would hold it: owner holds it already, or it is cooling and held for no one."""
        held = self.held.get(site)
        if held is not None and time.monotonic() < held.until:
            return held.owner == owner
        return self.cooling_left(site) > 0

    def hold_late(self, site, owner, until):
        """Hold a cooling site for a handoff of the walled page owner's session shows,
        when owner has no live hold there for hold_for() to extend: its grace ran
        out before its agent asked, or the site had none to give. Without it the
        person's own loads would be refused, the challenge's among them. Each
        such handoff is one of the session's few, and a person opens it.

        True when the site is held as hold_for() holds it. False, changing
        nothing, when it is held for another session, or is not cooling, where
        loads need no hold."""
        if self.held_left(site, owner) or not self.handoff_can_hold(site, owner):
            return False
        now = time.monotonic()
        until = min(until, now + HOLD_MAX_S)
        self.held[site] = Hold(owner, until, True)
        self.cooling[site] = self.graced[site] = until + BLOCK_COOLDOWN_S
        log.info("%s is cooling; held for a handoff for up to %ds", site, until - now)
        return True

    def release(self, site, owner, cleared):
        """End owner's hold on site when its handoff ends. cleared says the session's
        page of site no longer reads as walled: the site is freed with no rest.
        Otherwise, unsolved, abandoned or expired, site is blocked as block()
        blocks it, and its rest starts now.

        Safe to call at the end of every handoff, a hold or none. A cleared page
        frees only a hold of owner's own: a site owner does not hold keeps the
        rest another load's wall earned it. A page still walled blocks site
        either way. A hold whose end has passed still counts while the rest
        after it runs, so a release a moment late is not lost.

        Returns whether owner held site.
        """
        held = self.held.get(site)
        mine = held is not None and held.owner == owner
        if mine:
            del self.held[site]
        if not cleared:
            self.block(site)
        elif mine:
            self.cooling.pop(site, None)
            log.info("%s cleared in a handoff; released with no rest", site)
        return mine

    def clear_grace(self, site, owner):
        """Free site with no rest when owner, within its grace, has loaded it with no
        wall: the wall is gone, and the rest would only shut out the session that
        got past it. A hold a handoff has extended is left for release(). Returns
        whether site was freed.

        The site's window (graced) stays as the grace set it. A wall the site
        shows again before the rest it skipped would have ended gets no second
        grace, and starts that rest."""
        held = self.held.get(site)
        if held is None or held.owner != owner or held.handoff or time.monotonic() >= held.until:
            return False
        return self.release(site, owner, True)

    def prune(self):
        """Drop what has run out for every site nothing is using: a gap or a cooldown
        that has ended, a hold whose rest has ended too, and a lock nobody holds
        or waits for."""
        now = time.monotonic()
        for timed in (self.site_next, self.cooling, self.graced):
            for site in [s for s, until in timed.items() if until <= now and s not in self.users]:
                del timed[site]
        # A hold outlives its end while its rest runs: see release().
        for site in [s for s, held in self.held.items() if held.until <= now and s not in self.cooling]:
            del self.held[site]
        for site in [
            s
            for s, lock in self.site_locks.items()
            # _waiters covers a caller that took the lock from site_locks itself.
            if s not in self.users and not lock.locked() and not getattr(lock, "_waiters", None)
        ]:
            del self.site_locks[site]

    @contextlib.asynccontextmanager
    async def hold(self, site, deadline, owner=None, may_claim=False):
        """The site's turn, held for the body of the with block.

        Waits until deadline (a monotonic time) for the site's lock, its gap and
        a global slot, and raises Refused, with its kind, when one of them would
        take longer. Leaving the block frees the lock and prunes. The block is
        given the Turn, which refund() takes back when the load was never made.

        owner is the id of the session loading, or None for a load of no
        session's. While site is held for a session (grace(), hold_for()), that
        session's loads pass as owner and every other load is refused as
        cooling. A held site's loads still wait their gap and a global slot.
        may_claim says that session may ask for a handoff, so its load may
        claim() a cooling site.
        """
        self.check_cooling(site, owner, may_claim)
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
            await self.wait_turn(site, deadline, turn, owner, may_claim)
            if may_claim and not self.claim(site, owner, turn):
                # Another session took the site while this one waited for its slot.
                self.refund(turn)
                self.check_cooling(site, owner)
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

        The caller holds its site's lock while this sleeps, so another load of that
        site waits until its own deadline. Loads of other sites are not held up. The
        check and the append have no await between them, so two waiters cannot take
        the same slot.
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

    def uncount(self, counted):
        """Give back a global slot, counted being the time _global_slot() gave for it."""
        for slots in (self.recent, self.hour):
            with contextlib.suppress(ValueError):  # it has left the minute or the hour
                slots.remove(counted)

    def refund(self, turn):
        """Give back what a load that was never made took for its turn: its place in
        the minute and in the hour, the gap it set for its site, and its claim on a
        cooling site, which goes back to the rest it was in. Called
        holding the site's lock, as the block of hold() does.

        The gap goes only while it is still the one this turn set. The gap before
        it had run out, or the turn would not have come.
        """
        if turn.counted is not None:
            self.uncount(turn.counted)
            turn.counted = None
        if turn.gap is not None and self.site_next.get(turn.site) == turn.gap:
            del self.site_next[turn.site]
        turn.gap = None
        if turn.cooled is not None:
            self.held.pop(turn.site, None)
            self.graced.pop(turn.site, None)
            self.cooling[turn.site] = turn.cooled
            turn.cooled = None

    async def wait_turn(self, site, deadline, turn=None, owner=None, may_claim=False):
        """Called holding the site's lock: space loads out, then take a global slot.
        turn, when given, records what was taken. owner and may_claim are hold()'s.

        The gap is slept under the site's lock, which only another load of the
        same site wants, and that load waits for it no longer than its own deadline.

        A session lets go of the site's lock before its page loads. So while this
        load waits for its gap or its slot, that page can turn out to be a wall's,
        which rests or holds the site, and its end moves the gap on. Both are read
        again after each wait, and a slot taken for a load that may not go is given
        back.
        """
        while True:
            self.check_cooling(site, owner, may_claim)
            gap = self.site_next.get(site, 0) - time.monotonic()
            if gap > 0:
                if time.monotonic() + gap > deadline:
                    why = "%s is rate limited; next load allowed in %dms" % (named(site), gap * 1000)
                    raise Refused(why, "gap")
                await asyncio.sleep(gap)
                continue
            counted = await self._global_slot(deadline)
            try:
                self.check_cooling(site, owner, may_claim)
            except Refused:
                self.uncount(counted)
                raise
            if self.site_next.get(site, 0) <= time.monotonic():
                break
            self.uncount(counted)
        gap = self.site_next[site] = time.monotonic() + site_gap()
        if turn is not None:
            turn.counted, turn.gap = counted, gap


pacer = Pacer()
