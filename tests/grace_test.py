"""The Pacer's holds for a handoff and the handoff's log lines: pacing.py's grace(),
hold_for(), release() and the owner hold() lets through, session.py's
after_load(), and outcomes.py's outcome and handoff lines. Run inside the image
against servers on 127.0.0.1:

    tests/run.sh . tests/grace_test.py

Never against a real site: tests/harness.py says how the tests are kept off
them. The Pacer's own cases run on a Pacer of their own with a clock the test
moves, so no case depends on how fast the machine runs.
"""

import asyncio
import contextlib
import logging
import os
import re
import sys
import time
import types
from typing import Any
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fail, Fixture, Outcomes, act, call, expect, expect_outcomes, opened, sha, site


# agent's token may open a handoff, and other's may not. Both act.
harness.load_service(
    {
        "DATA_DIR": "/tmp/grace-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s other:act:%s" % (sha("agent-token"), sha("other-token")),
        "SESSION_SOURCES": "127.0.0.1/32",
        "HANDOFF_CALLERS": "agent",
        "SITE_GAP_MIN_MS": "300",
        "SITE_GAP_MAX_MS": "400",
        "GLOBAL_PER_MINUTE": "100",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "300",
    }
)

from rynocrawl import (
    browser,
    document,
    fetch,
    handoff,
    loading,
    outcomes,
    pacing,
    session,
    session_port,
)

from aiohttp import web

COOLDOWN = pacing.BLOCK_COOLDOWN_S


# A Loki dashboard's pattern for the outcome line in docs/configuration.md, and
# the line filter in front of it. The service's lines must keep matching them.
DASHBOARD = (
    "<_> outcome site=<site> result=<result> wall=<wall> status=<status> via=<via> caller=<caller> ms=<ms>"
)
DASHBOARD_FILTER = "outcome site="


# The service's log line as the journal holds it (main.py's basicConfig).
SERVICE_FORMAT = "%(asctime)s %(levelname)s %(message)s"


def loki_pattern(pattern):
    """A regex that reads a line as Loki's pattern parser does: each capture runs to the
    next literal, the last to the end of the line, and <_> captures nothing."""
    parts = re.split(r"<(\w+)>", pattern)
    regex = ""
    for i, part in enumerate(parts):
        if i % 2 == 0:
            regex += re.escape(part)
        elif i == len(parts) - 2 and parts[-1] == "":
            regex += "(.*)" if part == "_" else "(?P<%s>.*)" % part
        else:
            regex += "(.*?)" if part == "_" else "(?P<%s>.*?)" % part
    return re.compile("^%s$" % regex)


class Lines(harness.Outcomes):
    """The service's outcome and handoff lines while a with block runs, each as the
    journal holds it."""

    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter(SERVICE_FORMAT))
        self.lines = []

    def emit(self, record):
        if record.getMessage().startswith(("outcome ", "handoff ")):
            self.lines.append(self.format(record))


held_open = types.SimpleNamespace(state="open")  # a handoff a person has open


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@contextlib.contextmanager
def moved_by_hand():
    """A Pacer of its own on a Clock, the service's Pacer left as it was."""
    clock, real = Clock(), pacing.time
    pacing.time = clock  # type: ignore[assignment]
    try:
        yield pacing.Pacer(), clock
    finally:
        pacing.time = real


def refused(pacer, where, owner):
    """pacer refuses a load of where for owner as cooling, as hold() and a scrape check it."""
    try:
        pacer.check_cooling(where, owner)
    except pacing.Cooling as exc:
        expect(exc.kind == "cooling", "a held site's refusal is %r" % exc.kind)
        return str(exc)
    raise Fail("%s was let through to %s" % (owner, where))


# -- the Pacer, on a clock the test moves ----------------------------------------


async def t_grace(http, fx):
    """A grace holds the site for its session alone, and the rest starts when it ends."""
    with moved_by_hand() as (pacer, clock):
        expect(pacer.grace("w.test", "A"), "the grace did not hold a free site")
        held = pacer.held["w.test"]
        expect(held == pacing.Hold("A", clock.now + pacing.GRACE_S, False), "the grace's hold: %s" % (held,))
        expect(pacing.GRACE_S == 90, "HANDOFF_GRACE_S's default is %s" % pacing.GRACE_S)
        expect(pacer.cooling["w.test"] == held.until + COOLDOWN, "the rest does not run from the grace's end")
        # The session it is held for passes. Any other load, a scrape's included, is refused.
        pacer.check_cooling("w.test", "A")
        why = refused(pacer, "w.test", "B")
        expect("held for the session it blocked" in why, "the refusal: %s" % why)
        refused(pacer, "w.test", None)
        async with pacer.hold("w.test", clock.now + 5, "A") as turn:
            expect(turn.counted == clock.now, "the owner's turn was not counted: %s" % turn.counted)
        for owner in ("B", None):
            try:
                async with pacer.hold("w.test", clock.now + 5, owner):
                    raise Fail("hold() let %s through to a held site" % owner)
            except pacing.Cooling as exc:
                expect(exc.kind == "cooling", "hold()'s refusal is %r" % exc.kind)
        expect(len(pacer.recent) == 1, "a refused load took a slot: %d" % len(pacer.recent))
        # A second wall within the grace leaves its end, and no other session takes it.
        clock.now += 30
        expect(pacer.grace("w.test", "A") and pacer.held["w.test"] == held, "a second wall moved the grace")
        expect(not pacer.grace("w.test", "B"), "another session took a held site's grace")
        expect(pacer.held_left("w.test", "A") == pacing.GRACE_S - 30, "held_left for the owner")
        expect(pacer.held_left("w.test", "B") == 0, "held_left for another session")
        # At the grace's end its session is refused too, for the whole rest.
        clock.now = held.until
        refused(pacer, "w.test", "A")
        expect(pacer.cooling_left("w.test") == COOLDOWN, "the rest left at the grace's end")
        expect(pacer.held_left("w.test", "A") == 0, "a grace that ended is still held")
        clock.now = held.until + COOLDOWN
        pacer.check_cooling("w.test", "B")
        pacer.prune()
        expect("w.test" not in pacer.held and "w.test" not in pacer.cooling, "the hold outlived its rest")


async def t_grace_refused(http, fx):
    """No grace when it is off, or on a site already cooling."""
    with moved_by_hand() as (pacer, clock):
        was = pacing.GRACE_S
        pacing.GRACE_S = 0
        try:
            expect(not pacer.grace("off.test", "A"), "a grace of 0 held the site")
        finally:
            pacing.GRACE_S = was
        expect(not pacer.held and not pacer.cooling, "a refused grace left %s" % pacer.held)
        pacer.block("c.test")
        expect(not pacer.grace("c.test", "A"), "a cooling site was given a grace")
        expect(pacer.cooling["c.test"] == clock.now + COOLDOWN, "a refused grace moved the rest")


async def t_block_held(http, fx):
    """Another load's wall on a held site starts its rest at the hold's end, and leaves the hold."""
    with moved_by_hand() as (pacer, clock):
        pacer.grace("b.test", "A")
        held = pacer.held["b.test"]
        clock.now += 10
        pacer.block("b.test")
        expect(pacer.held["b.test"] == held, "a block moved the hold")
        expect(pacer.cooling["b.test"] == held.until + COOLDOWN, "a block cut the hold's rest short")
        pacer.check_cooling("b.test", "A")
        # Unheld, a block is as it was.
        pacer.block("n.test")
        expect(pacer.cooling["n.test"] == clock.now + COOLDOWN, "a block of an unheld site")


async def t_hold_for(http, fx):
    """A handoff extends its session's hold to its end, and only that session passes."""
    with moved_by_hand() as (pacer, clock):
        pacer.grace("h.test", "A")
        grace_end = pacer.held["h.test"].until
        clock.now += 10
        end = clock.now + 600
        expect(not pacer.hold_for("h.test", "B", end), "another session extended the hold")
        expect(not pacer.hold_for("n.test", "A", end), "a site that never walled was held")
        expect(pacer.held["h.test"].until == grace_end and "n.test" not in pacer.held, "a refused hold_for")
        expect(pacer.hold_for("h.test", "A", end), "the owner's hold_for was refused")
        expect(pacer.held["h.test"] == pacing.Hold("A", end, True), "the handoff's hold: %s" % (pacer.held,))
        expect(pacer.cooling["h.test"] == end + COOLDOWN, "the rest does not run from the handoff's end")
        clock.now = grace_end + 1
        pacer.check_cooling("h.test", "A")
        refused(pacer, "h.test", "B")
        refused(pacer, "h.test", None)
        # Never shorter, and never past HOLD_MAX_S.
        expect(
            pacer.hold_for("h.test", "A", clock.now + 5) and pacer.held["h.test"].until == end, "shortened"
        )
        expect(pacer.hold_for("h.test", "A", clock.now + 10**9), "a long hold_for was refused")
        expect(pacer.held["h.test"].until == clock.now + pacing.HOLD_MAX_S, "a hold past HOLD_MAX_S")
        # A grace that ran out is not taken back.
        pacer.grace("x.test", "A")
        clock.now += pacing.GRACE_S
        rest = pacer.cooling["x.test"]
        expect(not pacer.hold_for("x.test", "A", clock.now + 600), "a grace that ran out was extended")
        expect(pacer.cooling["x.test"] == rest and not pacer.held["x.test"].handoff, "a refused hold_for")


async def t_release(http, fx):
    """Cleared frees the site with no rest; anything else blocks it from the handoff's end."""
    with moved_by_hand() as (pacer, clock):
        for where in ("r.test", "u.test"):
            pacer.grace(where, "A")
            pacer.hold_for(where, "A", clock.now + 600)
        clock.now += 100
        expect(pacer.release("r.test", "A", True), "the owner's release found no hold")
        expect("r.test" not in pacer.held and "r.test" not in pacer.cooling, "a cleared release left a rest")
        pacer.check_cooling("r.test", "B")
        expect(pacer.release("u.test", "A", False), "the owner's release found no hold")
        expect("u.test" not in pacer.held, "an unsolved release left the hold")
        expect(pacer.cooling["u.test"] == clock.now + COOLDOWN, "an unsolved release's rest starts then")
        refused(pacer, "u.test", "A")
        # Another session's release frees nothing; a wall it still shows blocks from the hold's end.
        pacer.grace("o.test", "A")
        held = pacer.held["o.test"]
        expect(not pacer.release("o.test", "B", True), "another session released the hold")
        expect(pacer.held["o.test"] == held and pacer.cooling["o.test"] == held.until + COOLDOWN, "changed")
        expect(not pacer.release("o.test", "B", False), "another session released the hold")
        expect(pacer.held["o.test"] == held and pacer.cooling["o.test"] == held.until + COOLDOWN, "moved")
        # With no hold, a cleared page changes nothing and a walled one blocks.
        expect(not pacer.release("free.test", "A", True) and "free.test" not in pacer.cooling, "no hold")
        expect(not pacer.release("wall.test", "A", False), "a release with no hold found one")
        expect(
            pacer.cooling["wall.test"] == clock.now + COOLDOWN, "a walled page with no hold was not blocked"
        )
        # A release a moment after the hold's end still counts.
        pacer.grace("l.test", "A")
        clock.now = pacer.held["l.test"].until + 1
        refused(pacer, "l.test", "A")
        expect(pacer.release("l.test", "A", True), "a late release found no hold")
        expect("l.test" not in pacer.cooling, "a late cleared release left the rest")


async def t_clear_grace(http, fx):
    """A load with no wall within the grace frees the site; a handoff's hold is left for release()."""
    with moved_by_hand() as (pacer, clock):
        pacer.grace("g.test", "A")
        expect(not pacer.clear_grace("g.test", "B"), "another session freed the grace")
        expect(pacer.clear_grace("g.test", "A"), "the owner's clean load did not free the grace")
        expect("g.test" not in pacer.held and "g.test" not in pacer.cooling, "a cleared grace left a rest")
        pacer.grace("k.test", "A")
        pacer.hold_for("k.test", "A", clock.now + 600)
        expect(not pacer.clear_grace("k.test", "A"), "a clean load freed a handoff's hold")
        expect(pacer.held["k.test"].handoff, "a clean load changed a handoff's hold")
        pacer.grace("e.test", "A")
        clock.now += pacing.GRACE_S
        expect(not pacer.clear_grace("e.test", "A"), "a grace that ran out was freed")


async def t_grace_once(http, fx):
    """A site has one grace in a window, so a clean load in each grace cannot put the
    rest off for ever: the second wall starts it."""
    with moved_by_hand() as (pacer, clock):
        began = clock.now
        expect(pacer.grace("l.test", "A"), "the first wall got no grace")
        clock.now += 10
        expect(pacer.clear_grace("l.test", "A"), "the clean load did not free the site")
        pacer.check_cooling("l.test", "B")
        # The wall again: no grace, for its session or another's, so the caller blocks.
        clock.now += 10
        for owner in ("A", "B"):
            expect(not pacer.grace("l.test", owner), "%s got a second grace in the window" % owner)
        expect("l.test" not in pacer.held and "l.test" not in pacer.cooling, "a refused grace held the site")
        pacer.block("l.test")
        refused(pacer, "l.test", "A")
        expect(pacer.cooling["l.test"] == clock.now + COOLDOWN, "the second wall's rest")
        # However often it is tried, there is no grace before the window ends.
        window = began + pacing.GRACE_S + COOLDOWN
        expect(pacer.graced["l.test"] == window, "the window ends at %s" % pacer.graced["l.test"])
        clock.now = window - 1
        pacer.check_cooling("l.test", "A")
        expect(not pacer.grace("l.test", "A"), "a grace a second before the window's end")
        clock.now = window
        pacer.prune()
        expect("l.test" not in pacer.graced, "the window outlived its end")
        expect(pacer.grace("l.test", "A"), "no grace once the window has ended")
        # A handoff moves the window to the end of the rest its hold would set,
        # and a cleared handoff leaves it there.
        end = clock.now + 600
        pacer.hold_for("l.test", "A", end)
        expect(pacer.graced["l.test"] == end + COOLDOWN, "a handoff's window: %s" % pacer.graced["l.test"])
        clock.now += 300
        pacer.release("l.test", "A", True)
        pacer.check_cooling("l.test", "B")
        expect(not pacer.grace("l.test", "A"), "a grace straight after a cleared handoff")
        clock.now = end + COOLDOWN
        expect(pacer.grace("l.test", "A"), "no grace after the handoff's window")
        # With the cooldown off there is no rest to skip, and the window is the grace.
        was = pacing.BLOCK_COOLDOWN_S
        pacing.BLOCK_COOLDOWN_S = 0
        try:
            expect(pacer.grace("z.test", "A") and pacer.clear_grace("z.test", "A"), "a grace with no rest")
            expect(not pacer.grace("z.test", "A"), "a second grace inside the first's time")
            clock.now += pacing.GRACE_S
            expect(pacer.grace("z.test", "A"), "no grace once the first's time is over")
        finally:
            pacing.BLOCK_COOLDOWN_S = was


async def t_session_loop(http, fx):
    """A session cannot skip the rest by loading a clean page between two walls."""
    a = await opened(http, {"url": site("/wall", "other.test")})
    sid = a["id"]
    expect(any("A handoff can let" in n for n in a["notes"]), "the first wall's note: %s" % a["notes"])
    r = await act(http, "navigate", sid, url=site("/", "other.test"))
    expect(any("no longer holds it" in n for n in r["notes"]), "the clean load's note: %s" % r["notes"])
    walls = len(fx.hits("/wall", "other.test"))
    r = await act(http, "navigate", sid, url=site("/wall", "other.test"))
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "the second wall was not loaded")
    want = "other.test still reads as blocked (status 403); the service leaves it alone for 15 minutes"
    expect(want in r["notes"], "the second wall's note: %s" % r["notes"])
    expect(not any("A handoff can let" in n for n in r["notes"]), "a second grace: %s" % r["notes"])
    left = pacing.pacer.cooling_left("other.test")
    expect(
        "other.test" not in pacing.pacer.held and left > COOLDOWN - 60, "the site is not resting: %s" % left
    )
    for path in ("/", "/wall"):
        r = await act(http, "navigate", sid, url=site(path, "other.test"))
        expect(any("cooling down" in n for n in r["notes"]), "its own load of %s: %s" % (path, r["notes"]))
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "a resting site was loaded")


async def t_claim(http, fx):
    """A cooling site's one grace, taken late: the rest goes on under the claim, a wall
    spends it and starts the rest again, and the window gives no second one."""
    with moved_by_hand() as (pacer, clock):
        pacer.block("k.test")
        rest = pacer.cooling["k.test"]
        clock.now += 60
        refused(pacer, "k.test", "A")
        pacer.check_cooling("k.test", "A", may_claim=True)
        turn = pacing.Turn("k.test")
        expect(pacer.claim("k.test", "A", turn), "a cooling site was not claimed")
        until = clock.now + pacing.CLAIM_S
        held = pacer.held["k.test"]
        expect(held == pacing.Hold("A", until, False, claimed=True), "the claim's hold: %s" % (held,))
        expect(pacer.cooling["k.test"] == rest, "the claim moved the rest")
        # Another session waiting for the same site is too late, may_claim or not.
        expect(not pacer.claim("k.test", "B", pacing.Turn("k.test")), "a second session claimed it")
        expect("held for the session" in refused(pacer, "k.test", "B"), "the second session's refusal")
        # The load met the wall, after a slow one: the time to ask is whole from there, and
        # the session loads nothing more until a handoff, which then lets it load.
        clock.now += 100
        expect(pacer.grace("k.test", "A"), "the wall was not the claim's")
        until = clock.now + pacing.GRACE_S
        expect(pacer.held["k.test"].until == until, "the time to ask does not run from the wall")
        expect(pacer.cooling["k.test"] == until + COOLDOWN, "the second wall's rest")
        expect("ask for a handoff within 90s" in refused(pacer, "k.test", "A"), "a spent claim's refusal")
        late = pacing.Turn("k.test")
        expect(not pacer.claim("k.test", "A", late), "a load waiting behind the spent one was let through")
        expect(pacer.hold_for("k.test", "A", clock.now + 600), "a spent claim took no handoff")
        pacer.check_cooling("k.test", "A")
        pacer.release("k.test", "A", False)
        refused(pacer, "k.test", "A")
        expect(not pacer.claimable("k.test"), "a second claim in the window")


async def t_blocked_while_waiting(http, fx):
    """The Pacer checks a site's cooldown and gap again after each wait. A load whose site was
    blocked or reserved meanwhile is refused and counts against no limit. One whose site
    got a new gap waits for that."""

    def block(pacer, clock):
        pacer.block("k.test")

    def reserve(pacer, clock):
        expect(pacer.grace("k.test", "another session"), "the site was not reserved")

    def new_gap(pacer, clock):
        pacer.site_next["k.test"] = clock.now + 5

    async def load(for_what, change):
        """Load k.test after one wait, for its gap or for a slot, during which change runs once.
        Returns the Pacer and when the load went out, or None when it was refused."""
        with moved_by_hand() as (pacer, clock):
            if for_what == "gap":
                pacer.site_next["k.test"] = clock.now + 3
            else:
                pacer.recent.extend([clock.now - 57] * pacing.GLOBAL_PER_MINUTE)
            changes = [change]

            async def waited(seconds):
                clock.now += seconds
                if changes:
                    changes.pop()(pacer, clock)

            with mock.patch.object(pacing.asyncio, "sleep", waited):
                try:
                    async with pacer.hold("k.test", clock.now + 60):
                        went = clock.now
                except pacing.Cooling:
                    went = None
            expect(not changes, "%s: the load did not wait" % for_what)
            return pacer, went

    for for_what in ("gap", "slot"):
        for change in (block, reserve):
            pacer, went = await load(for_what, change)
            what = "%s, %s" % (for_what, change.__name__)
            expect(went is None, "%s: the load went out" % what)
            expect(not pacer.recent and not pacer.hour, "%s: the refused load is counted" % what)
        pacer, went = await load(for_what, new_gap)
        expect(
            went is not None and went >= 1003 + 5, "%s: it went out at %s, in the new gap" % (for_what, went)
        )
        expect(
            len(pacer.recent) == len(pacer.hour) == 1, "%s: counted %d times" % (for_what, len(pacer.recent))
        )


async def t_claim_unused(http, fx):
    """A claim whose load failed or was never sent, and a site that has none to give."""
    with moved_by_hand() as (pacer, clock):
        # A claim nothing came of leaves the first wall's rest, and no other claim in it.
        pacer.block("n.test")
        rest = pacer.cooling["n.test"]
        expect(pacer.claim("n.test", "A", pacing.Turn("n.test")), "the claim")
        pacer.spend("n.test", "B")
        expect("n.test" in pacer.held, "another session ended the claim")
        pacer.spend("n.test", "A")
        expect("n.test" not in pacer.held, "a claim whose load failed still holds the site")
        expect(pacer.cooling["n.test"] == rest, "an unused claim moved the rest")
        expect("handoff" not in refused(pacer, "n.test", "A"), "a failed load's refusal offers a handoff")
        for may_claim in (False, True):
            try:
                pacer.check_cooling("n.test", "A", may_claim)
                raise Fail("the site was loaded after the claim ended")
            except pacing.Cooling:
                pass

        # A load never sent gives the claim back.
        pacer.block("r.test")
        rest, turn = pacer.cooling["r.test"], pacing.Turn("r.test")
        pacer.claim("r.test", "A", turn)
        pacer.refund(turn)
        expect("r.test" not in pacer.held and pacer.cooling["r.test"] == rest, "the refund kept the hold")
        expect(pacer.claimable("r.test"), "the refund kept the window")

        # The grace's own rest, and a grace that is off, give no claim.
        pacer.grace("g.test", "A")
        clock.now += pacing.GRACE_S
        expect(not pacer.claimable("g.test"), "a site that had its grace could be claimed")
        was, pacing.GRACE_S = pacing.GRACE_S, 0
        try:
            expect(not pacer.claimable("r.test"), "a claim with the grace off")
        finally:
            pacing.GRACE_S = was


async def t_hold_late(http, fx):
    """A handoff asked for after the grace ran out holds the cooling site all the same,
    but takes no site held for another session and none that is not cooling."""
    with moved_by_hand() as (pacer, clock):
        pacer.grace("l.test", "A")
        clock.now += pacing.GRACE_S + 5
        end = clock.now + 600
        expect(not pacer.hold_for("l.test", "A", end), "a grace that ran out was extended")
        expect(pacer.hold_late("l.test", "A", end), "the late handoff did not hold the site")
        held = pacer.held["l.test"]
        expect(held == pacing.Hold("A", end, True), "its hold: %s" % (held,))
        expect(pacer.cooling["l.test"] == end + COOLDOWN, "the rest after it")
        pacer.check_cooling("l.test", "A")
        expect("held for the session" in refused(pacer, "l.test", None), "a scrape's refusal")
        expect(not pacer.hold_late("l.test", "B", end), "a second session took a held site")
        expect(
            pacer.release("l.test", "A", True) and not pacer.cooling_left("l.test"), "cleared, and resting"
        )
        expect(not pacer.hold_late("l.test", "A", end), "a site that is not cooling was held")


async def scraped_wall(fx):
    """Scrape other.test's wall, which starts its rest."""
    result = await fetch.guarded(site("/wall", "other.test"), loading.Load(), caller="scraper")
    expect(result["blocked"] and pacing.pacer.cooling_left("other.test"), "the scrape met no wall")
    return len(fx.hits("/wall", "other.test"))


async def t_session_claim(http, fx):
    """On a site a scrape's wall left cooling, a HANDOFF_CALLERS session gets one load.
    It is refused another until it asks for a handoff, and another token gets none."""
    walls = await scraped_wall(fx)
    b = await opened(http, {"url": site("/wall", "other.test")}, token="other-token")
    expect(any("cooling down" in n for n in b["notes"]), "another token's load: %s" % b["notes"])
    expect(len(fx.hits("/wall", "other.test")) == walls, "another token's session loaded a cooling site")
    a = await opened(http, {"url": site("/wall", "other.test")})
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "the claimed load did not reach the site")
    expect(any("A handoff can let" in n for n in a["notes"]), "the claimed wall's note: %s" % a["notes"])
    r = await act(http, "navigate", a["id"], url=site("/wall", "other.test"))
    expect(any("ask for a handoff within" in n for n in r["notes"]), "the second load: %s" % r["notes"])
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "a spent claim loaded the site")
    # A second session of the same token is refused too.
    c = await opened(http, {"url": site("/wall", "other.test")})
    expect(any("held for the session" in n for n in c["notes"]), "a second session: %s" % c["notes"])
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "a second session loaded the site")


async def t_session_claim_clean(http, fx):
    """A claimed load that meets no wall frees the site, as a clean load in a grace does."""
    await scraped_wall(fx)
    a = await opened(http, {"url": site("/", "other.test")})
    expect(a["title"] == "Home", "the claimed load: %s" % a)
    expect(any("no longer holds it" in n for n in a["notes"]), "the clean load's note: %s" % a["notes"])
    expect(not pacing.pacer.cooling_left("other.test"), "the site still rests")


async def t_session_claim_failed(http, fx):
    """A claimed load that fails was the one load: the site is not asked again, its rest
    is still the first wall's, and no handoff is offered for a page that never came."""
    await scraped_wall(fx)
    rest = pacing.pacer.cooling["other.test"]
    a = await opened(http, {"url": site("/drop", "other.test")})
    expect(any("navigation failed" in n for n in a["notes"]), "the claimed load: %s" % a["notes"])
    drops = len(fx.hits("/drop", "other.test"))
    expect(drops, "the claimed load did not reach the site")
    r = await act(http, "navigate", a["id"], url=site("/drop", "other.test"))
    expect(any("cooling down for" in n for n in r["notes"]), "the second load: %s" % r["notes"])
    expect(not any("handoff" in n for n in r["notes"]), "a handoff is offered: %s" % r["notes"])
    expect(len(fx.hits("/drop", "other.test")) == drops, "the site was asked again")
    expect(pacing.pacer.cooling["other.test"] == rest, "a failed load moved the rest")


async def t_session_claim_click(http, fx):
    """A claimed load a click starts is the one load too, when it fails."""
    await scraped_wall(fx)
    a = await opened(http, {"url": site("/to-drop")})
    ref = re.search(r'link "Go" \[ref=(\w+)\]', a["snapshot"])
    if ref is None:
        raise Fail("no link in %s" % a["snapshot"])
    await act(http, "click", a["id"], ref=ref.group(1))
    drops = len(fx.hits("/drop", "other.test"))
    expect(drops, "the click did not reach the site")
    b = await act(http, "snapshot", a["id"])
    ref = re.search(r'link "Go" \[ref=(\w+)\]', b["snapshot"])
    if ref is None:
        # The browser shows its own error page: the link is loaded again to be clicked.
        b = await act(http, "navigate", a["id"], url=site("/to-drop"))
        ref = re.search(r'link "Go" \[ref=(\w+)\]', b["snapshot"])
    if ref is None:
        raise Fail("no link to click again in %s" % b["snapshot"])
    r = await act(http, "click", a["id"], ref=ref.group(1))
    expect(any("cooling down for" in n for n in r["notes"]), "the second click: %s" % r["notes"])
    expect(len(fx.hits("/drop", "other.test")) == drops, "a second click asked the site again")


async def t_session_claim_redirect(http, fx):
    """A cooling site that sends its claimed load on to another, with no wall, is freed."""
    await scraped_wall(fx)
    a = await opened(http, {"url": site("/away", "other.test")})
    expect(a["title"] == "Home" and "site.test" in a["url"], "the redirect landed on %s" % a["url"])
    expect(
        any("other.test loaded with no wall" in n for n in a["notes"]),
        "the redirect's notes: %s" % a["notes"],
    )
    expect(not pacing.pacer.cooling_left("other.test"), "the site still rests")


async def t_session_claim_left(http, fx):
    """A load the page makes by itself, after its action was answered, can claim a cooling
    site. No later clean load of another site frees that one, and the claim ends
    with the next action."""
    await scraped_wall(fx)
    walls = len(fx.hits("/wall", "other.test"))
    a = await opened(http, {"url": site("/later")})
    expect(a["title"] == "Later", "the page: %s" % a)
    s: Any = browser.sessions[a["id"]]
    until = time.monotonic() + 15
    while "other.test" not in s.current.url and time.monotonic() < until:
        await asyncio.sleep(0.1)
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "the page's own load did not reach the wall")
    r = await act(http, "navigate", a["id"], url=site("/next"))
    expect(r["title"] == "Next", "the clean load: %s" % r)
    expect(not any("other.test" in n and "no wall" in n for n in r["notes"]), "its notes: %s" % r["notes"])
    expect(pacing.pacer.cooling_left("other.test") > COOLDOWN - 60, "the wall's rest is gone")
    r = await act(http, "navigate", a["id"], url=site("/wall", "other.test"))
    expect(any("cooling down for" in n for n in r["notes"]), "a second load: %s" % r["notes"])
    expect(len(fx.hits("/wall", "other.test")) == walls + 1, "the site was loaded twice")


async def t_session_claim_two_tabs(http, fx):
    """A claim belongs to its tab: a clean load in another frees nothing."""
    a = await opened(http, {})
    s: Any = browser.sessions[a["id"]]
    here, there = object(), object()
    s.claims = {"x.test": (here, 5), "y.test": (there, 5), "z.test": (None, 5), "w.test": (here, 3)}
    try:
        expect(s.claimed_by(here, 4) == {"x.test", "z.test"}, "the claims: %s" % s.claimed_by(here, 4))
    finally:
        s.claims.clear()


async def t_session_not_finishable(http, fx):
    """A rate limit or a site that is down starts the rest, holds nothing, and offers no
    handoff, where a challenge with the same status does."""
    for path, offered in (
        ("/slow-down", False),
        ("/down", False),
        ("/mitigated", True),
        ("/forbidden", True),
    ):
        a = await opened(http, {"url": site(path, "other.test")})
        s: Any = browser.sessions[a["id"]]
        said = " ".join(a["notes"])
        expect("still reads as blocked" in said, "%s: %s" % (path, said))
        expect(("A handoff can let" in said) == offered, "%s: %s" % (path, said))
        expect(bool(pacing.pacer.held_left("other.test", s.id)) == offered, "%s: the hold" % path)
        expect(pacing.pacer.cooling_left("other.test") > COOLDOWN - 60, "%s: no rest" % path)
        way = session_port.way_on(s)
        expect(("ask for a handoff" in way) == offered, "%s: %s" % (path, way))
        # A handoff asked for all the same finds no wall, so it holds nothing for one.
        where = await handoff.walled_site(s)
        expect(where == ("other.test", "other.test" if offered else None), "%s: %s" % (path, where))
        await session_port.close_session(s, "the test's next case")
        for entries in (pacing.pacer.held, pacing.pacer.cooling, pacing.pacer.site_next, pacing.pacer.graced):
            entries.pop("other.test", None)


async def t_notes_name_no_instruction(http, fx):
    """The notes on a blocked and a cleared page name the site as a refusal does, so a site whose
    name reads as an instruction is "the site"."""
    with mock.patch.object(session, "named", lambda where: "the site"):
        for path in ("/slow-down", "/forbidden"):
            a = await opened(http, {"url": site(path, "other.test")})
            said = [n for n in a["notes"] if "still reads as blocked" in n]
            expect(said and said[0].startswith("the site still reads"), "%s: %s" % (path, a["notes"]))
            if path == "/forbidden":
                b = await act(http, "navigate", a["id"], url=site("/", "other.test"))
                freed = [n for n in b["notes"] if "loaded with no wall" in n]
                expect(freed and freed[0].startswith("the site loaded"), "cleared: %s" % b["notes"])
            await call(http, "/session/close", {"id": a["id"]})
            for entries in (
                pacing.pacer.held,
                pacing.pacer.cooling,
                pacing.pacer.site_next,
                pacing.pacer.graced,
            ):
                entries.pop("other.test", None)


async def t_bare_status(http, fx):
    """A 429 with no body is a rate limit like any other, to a scrape and to a session: its
    status is told, and the site gets its rest."""

    def forget():
        for entries in (pacing.pacer.held, pacing.pacer.cooling, pacing.pacer.site_next, pacing.pacer.graced):
            entries.pop("other.test", None)

    url = site("/bare-429", "other.test")
    doc = await fetch.scrape_doc(url, loading.Load(), document.Shape(formats=("markdown",)), "scraper")
    expect(doc["metadata"]["statusCode"] == 429, "the scrape: %s" % doc["metadata"])
    expect("still reads as blocked (status 429)" in (doc.get("warning") or ""), "the scrape: %s" % doc)
    expect(pacing.pacer.cooling_left("other.test") > COOLDOWN - 60, "the scrape started no rest")
    forget()
    a = await opened(http, {"url": url})
    try:
        expect(a["status"] == 429, "the session: %s" % a)
        expect(any("still reads as blocked (status 429)" in n for n in a["notes"]), a["notes"])
        expect(pacing.pacer.cooling_left("other.test") > COOLDOWN - 60, "the session started no rest")
    finally:
        await call(http, "/session/close", {"id": a["id"]})
        forget()


async def t_session_claim_not_taken(http, fx):
    """Neither a person's own load during a handoff nor a session that closed while it
    waited takes a cooling site's one grace."""
    await scraped_wall(fx)
    a = await opened(http, {})
    s: Any = browser.sessions[a["id"]]
    real = s.handoff
    s.handoff = lambda: held_open
    try:
        await s.turn(site("/", "other.test"))
        raise Fail("a person's load of a cooling site was let through")
    except pacing.Cooling:
        pass
    finally:
        s.handoff = real
    s.closed = True
    try:
        await s.turn(site("/", "other.test"))
        raise Fail("a closed session's load was let through")
    except session.Halted:
        pass
    finally:
        s.closed = False
    expect("other.test" not in pacing.pacer.held, "the site is held: %s" % pacing.pacer.held)
    expect(pacing.pacer.claimable("other.test"), "the site's one grace is gone")


async def t_session_last_handoff(http, fx):
    """In a session's last handoff, a wall's note still says the handoff can clear it."""
    a = await opened(http, {"url": site("/wall", "other.test")})
    sid = a["id"]
    expect(pacing.pacer.hold_for("other.test", sid, time.monotonic() + 600), "the handoff's hold")
    past: Any = types.SimpleNamespace(live=False, claimed=None)
    handoff.history[sid] = [past] * handoff.HANDOFFS_PER_SESSION
    s: Any = browser.sessions[sid]
    s.notes, s.handoff = [], lambda: held_open  # as the VNC view loads the page for the person
    try:
        await s.goto(s.current, site("/wall", "other.test"))
    finally:
        del handoff.history[sid], s.handoff
    expect(any("unless the handoff clears it" in n for n in s.notes), "the note: %s" % s.notes)


async def t_session_no_handoffs_left(http, fx):
    """A session that has had its handoffs claims nothing."""
    walls = await scraped_wall(fx)
    a = await opened(http, {})
    past: Any = types.SimpleNamespace(live=False, claimed=None)
    handoff.history[a["id"]] = [past] * handoff.HANDOFFS_PER_SESSION
    try:
        r = await act(http, "navigate", a["id"], url=site("/wall", "other.test"))
    finally:
        del handoff.history[a["id"]]
    expect(any("cooling down" in n for n in r["notes"]), "its load: %s" % r["notes"])
    expect(len(fx.hits("/wall", "other.test")) == walls, "it loaded a cooling site")


async def t_scrape_note(http, fx):
    """A walled scrape's document says so, with the site's rest, and names the session
    that may still load it only on a service that can give a handoff."""
    was = fetch.HANDOFF_PORT
    for port in (0, 1):
        fetch.HANDOFF_PORT = port
        try:
            shape = document.Shape(formats=("markdown",))
            doc = await fetch.scrape_doc(site("/wall", "other.test"), loading.Load(), shape, "scraper")
        finally:
            fetch.HANDOFF_PORT = was
        said = doc["warning"]
        expect(said.startswith("the page is still a bot wall"), "the warning: %s" % said)
        expect("leaves other.test alone for 15 minutes" in said, "the rest: %s" % said)
        expect(("can load it once in that time" in said) == bool(port), "port %s: %s" % (port, said))
        expect(doc["metadata"]["statusCode"] == 403, "the metadata: %s" % doc["metadata"])
        for entries in (pacing.pacer.cooling, pacing.pacer.site_next):
            entries.pop("other.test", None)


async def t_wall_note_time(http, fx):
    """The warning gives the rest that is left in minutes, up to the whole minute, and in
    seconds near its end."""
    with moved_by_hand() as (pacer, clock):
        was, fetch.pacer = fetch.pacer, pacer
        try:
            for left, want in (
                (900, "15 minutes"),
                (898.6, "15 minutes"),
                (121, "3 minutes"),
                (45.2, "46 seconds"),
            ):
                pacer.cooling["m.test"] = clock.now + left
                said = fetch.wall_note("m.test", 403, True, True)
                expect("leaves m.test alone for %s" % want in said, "%s s left: %s" % (left, said))
            del pacer.cooling["m.test"]
            expect(
                "alone" not in fetch.wall_note("m.test", 403, True, True),
                "a site with no rest: %s" % fetch.wall_note("m.test", 403, True, True),
            )
        finally:
            fetch.pacer = was


async def t_wall_note_words(http, fx):
    """The warning names a bot wall only for a page that is one, and offers no person for a
    rate limit or a site that is down, a vendor in front of it or not."""
    was, fetch.HANDOFF_PORT = fetch.HANDOFF_PORT, 1
    shape = document.Shape(formats=("markdown",))
    try:
        for path, wall, person in (
            ("/wall", True, True),
            ("/mitigated", True, True),
            ("/forbidden", False, True),
            ("/slow-down", False, False),
            ("/down", False, False),
        ):
            for entries in (pacing.pacer.cooling, pacing.pacer.site_next):
                entries.pop("other.test", None)
            doc = await fetch.scrape_doc(site(path, "other.test"), loading.Load(), shape, "scraper")
            said = doc["warning"]
            expect(("the page is still a bot wall" in said) == wall, "%s: %s" % (path, said))
            status = "status %s" % doc["metadata"]["statusCode"]
            expect((status in said) == (not wall), "%s: %s" % (path, said))
            expect(("for a person to finish" in said) == person, "%s: %s" % (path, said))
    finally:
        fetch.HANDOFF_PORT = was


# -- the lines --------------------------------------------------------------------


WALLED = {"blocked": True, "challenged": True, "status": 403, "wall": "cloudflare"}


async def t_lines(http, fx):
    """The handoff's closing outcome line and its handoff line, word for word, and the
    dashboard's pattern still reading every outcome line."""
    words = [
        outcomes.handoff_result(opened=True, walled=False),
        outcomes.handoff_result(opened=True, walled=True),
        outcomes.handoff_result(opened=False, walled=True),
        outcomes.handoff_result(opened=False, walled=False),
    ]
    expect(words == ["handed", "unsolved", "unanswered", "unanswered"], "handoff_result: %s" % words)
    expect(
        outcomes.HANDOFF_RESULTS == ("handed", "unsolved", "unanswered"), "%s" % (outcomes.HANDOFF_RESULTS,)
    )
    with Lines() as caught:
        outcomes.log_outcome("site.test", "session", "agent", 1234.6, WALLED)
        outcomes.log_handoff_outcome(
            "site.test", "agent", 61000, "handed", {"status": 200, "wall": "cloudflare"}
        )
        outcomes.log_handoff_outcome("site.test", "agent", 5000, "unsolved")
        outcomes.log_handoff_outcome("site.test", "agent", 600000, "unanswered")
        # The VNC view's one load on the way in is an ordinary line.
        outcomes.log_outcome("site.test", "handoff", "agent", 900, {"status": 200, "wall": None})
        outcomes.log_outcome("site.test", "session", "other", 0, "cooling")
        outcomes.log_handoff(
            outcomes.HandoffLine("site.test", "agent", "live", "completed", "handed", 12000, 3, 61000)
        )
        outcomes.log_handoff(outcomes.HandoffLine("bad site", "a b", "live\nx", "end=x", "handed", 0, 0, 1))
    messages = [line.split(" INFO ", 1)[1] for line in caught.lines]
    want = [
        "outcome site=site.test result=walled wall=cloudflare status=403 via=session caller=agent ms=1234",
        "outcome site=site.test result=handed wall=cloudflare status=200 via=handoff caller=agent ms=61000",
        "outcome site=site.test result=unsolved wall=- status=- via=handoff caller=agent ms=5000",
        "outcome site=site.test result=unanswered wall=- status=- via=handoff caller=agent ms=600000",
        "outcome site=site.test result=passed wall=- status=200 via=handoff caller=agent ms=900",
        "outcome site=site.test result=cooling wall=- status=- via=session caller=other ms=0",
        " ".join(
            (
                "handoff site=site.test view=live end=completed result=handed caller=agent",
                "wait_ms=12000 loads=3 ms=61000",
            )
        ),
        # A word with a space or an = in it cannot make a field of its own.
        "handoff site=bad/site view=live/x end=endx result=handed caller=a/b wait_ms=0 loads=0 ms=1",
    ]
    expect(messages == want, "the lines:\n%s\nwanted:\n%s" % ("\n".join(messages), "\n".join(want)))
    pattern = loki_pattern(DASHBOARD)
    fields = ("site", "result", "wall", "status", "via", "caller", "ms")
    for line, message in zip(caught.lines, messages, strict=True):
        if not message.startswith("outcome "):
            expect(DASHBOARD_FILTER not in line, "the dashboard counts a handoff line: %s" % line)
            continue
        expect(DASHBOARD_FILTER in line, "the dashboard's filter drops %s" % line)
        m = pattern.match(line)
        if m is None:
            raise Fail("the dashboard's pattern does not read %s" % line)
        read = "outcome " + " ".join("%s=%s" % (k, m.group(k)) for k in fields)
        expect(message == read, "the dashboard reads %s as %s" % (message, read))
    expect(fields == outcomes.OUTCOME_FIELDS, "OUTCOME_FIELDS: %s" % (outcomes.OUTCOME_FIELDS,))


# -- sessions ---------------------------------------------------------------------


async def site_handler(fx, request):
    pages = {
        "/": "<title>Home</title><h1>Home</h1>",
        "/next": "<title>Next</title><h1>Next</h1>",
        "/to-drop": "<title>Links</title><a href='%s'>Go</a>" % site("/drop", "other.test"),
    }
    if request.path == "/later":
        # It goes on to the wall by itself, a while after its load was answered.
        script = "<script>setTimeout(function () { location.href = '%s'; }, 4000);</script>"
        pages["/later"] = "<title>Later</title>" + script % site("/wall", "other.test")
    # Pages that read as blocked: (status, headers). The last has a vendor's sign that
    # every page behind it carries.
    blocked = {
        "/mitigated": (503, {"cf-ray": "1", "cf-mitigated": "challenge"}),
        "/forbidden": (403, {}),
        "/slow-down": (429, {}),
        "/down": (503, {"cf-ray": "1"}),
    }
    if request.path == "/bare-429":
        return web.Response(status=429)  # no body, as many a rate limiter answers
    if request.path == "/away":
        raise web.HTTPFound(site("/"))
    if request.path in blocked:
        status, headers = blocked[request.path]
        return web.Response(text="<p>no</p>", status=status, headers=headers, content_type="text/html")
    if request.path in pages:
        body, status = pages[request.path], 200
    elif request.path == "/drop":
        request.transport.abort()  # the connection dies with no answer
        body, status = "", 500
    elif request.path == "/wall":
        body, status = "<title>Just a moment...</title><p>checking</p>", 403
    else:
        body, status = "<title>Missing</title>", 404
    return web.Response(
        text="<!doctype html><html><body>%s</body></html>" % body, status=status, content_type="text/html"
    )


async def t_session_grace(http, fx):
    """A walled session of a HANDOFF_CALLERS token holds the site, its note says a
    handoff is possible, and another session's load and a scrape are refused as cooling."""
    loaded = len(fx.hits("/next", "other.test"))
    expect("agent" in handoff.HANDOFF_CALLERS and "other" not in handoff.HANDOFF_CALLERS, "the callers")
    with Outcomes() as seen:
        a = await opened(http, {"url": site("/wall", "other.test")})
        held = pacing.pacer.held.get("other.test")
        if held is None or held.owner != a["id"] or held.handoff:
            raise Fail("the wall held %s" % (held,))
        left = held.until - time.monotonic()
        expect(0 < left <= pacing.GRACE_S, "the grace has %.1fs left" % left)
        expect(pacing.pacer.cooling["other.test"] == held.until + COOLDOWN, "the rest is not after the grace")
        note = [n for n in a["notes"] if "blocked" in n]
        expect(
            len(note) == 1 and "A handoff can let a person finish it" in note[0] and "15 minutes" in note[0],
            "the wall's note: %s" % a["notes"],
        )
        b = await opened(http, {}, token="other-token")
        r = await act(http, "navigate", b["id"], token="other-token", url=site("/next", "other.test"))
        expect(
            any("held for the session it blocked" in n for n in r["notes"]),
            "another session's load of a held site: %s" % r["notes"],
        )
        try:
            await fetch.guarded(site("/next", "other.test"), loading.Load(), caller="scraper")
            raise Fail("a scrape loaded a held site")
        except pacing.Cooling:
            pass
    expect(len(fx.hits("/next", "other.test")) == loaded, "a held site was loaded")
    expect_outcomes(
        seen.lines,
        [
            {"site": "other.test", "result": "walled", "status": "403", "via": "session", "caller": "agent"},
            {"site": "other.test", "result": "cooling", "ms": "0", "via": "session", "caller": "other"},
            {"site": "other.test", "result": "cooling", "ms": "0", "via": "api", "caller": "scraper"},
        ],
    )


async def t_session_owner(http, fx):
    """With its id reaching the Pacer, the walled session loads its held site: a second
    wall leaves the grace's end, and a load with no wall frees the site with no rest."""
    a = await opened(http, {"url": site("/wall", "other.test")})
    sid = a["id"]
    held = pacing.pacer.held.get("other.test")
    if held is None or held.owner != sid:
        raise Fail("the wall held %s" % (held,))
    walls = len(fx.hits("/wall", "other.test"))
    with Outcomes() as seen:
        r = await act(http, "navigate", sid, url=site("/wall", "other.test"))
        expect(len(fx.hits("/wall", "other.test")) == walls + 1, "the owner's reload did not reach the site")
        expect(pacing.pacer.held.get("other.test") == held, "a second wall moved the grace")
        expect(any("A handoff can let" in n for n in r["notes"]), "the second wall's note: %s" % r["notes"])
        r = await act(http, "navigate", sid, url=site("/", "other.test"))
        expect(r["title"] == "Home", "the owner's load: %s" % r)
        expect(any("no longer holds it" in n for n in r["notes"]), "the clean load's note: %s" % r["notes"])
    expect(
        "other.test" not in pacing.pacer.held and "other.test" not in pacing.pacer.cooling,
        "a clean load in the grace left the site held or resting",
    )
    expect_outcomes(
        seen.lines,
        [
            {"site": "other.test", "result": "walled", "via": "session", "caller": "agent"},
            {"site": "other.test", "result": "passed", "via": "session", "caller": "agent"},
        ],
    )
    b = await opened(http, {}, token="other-token")
    r = await act(http, "navigate", b["id"], token="other-token", url=site("/next", "other.test"))
    expect(r["title"] == "Next", "a freed site was refused to another session: %s" % r)


async def t_session_other_token(http, fx):
    """A token outside HANDOFF_CALLERS is as it was: its wall blocks the site at once."""
    loaded = len(fx.hits("/", "other.test"))
    with Outcomes() as seen:
        b = await opened(http, {"url": site("/wall", "other.test")}, token="other-token")
        expect("other.test" not in pacing.pacer.held, "a token outside HANDOFF_CALLERS held the site")
        left = pacing.pacer.cooling_left("other.test")
        expect(COOLDOWN - 60 < left <= COOLDOWN, "the rest did not start at the wall: %.1fs left" % left)
        want = "other.test still reads as blocked (status 403); the service leaves it alone for 15 minutes"
        expect(want in b["notes"], "the wall's note: %s" % b["notes"])
        r = await act(http, "navigate", b["id"], token="other-token", url=site("/", "other.test"))
        expect(
            any("blocked us recently; cooling down" in n for n in r["notes"]),
            "its own reload: %s" % r["notes"],
        )
    expect(len(fx.hits("/", "other.test")) == loaded, "a cooling site was loaded")
    expect_outcomes(
        seen.lines,
        [
            {"site": "other.test", "result": "walled", "status": "403", "via": "session", "caller": "other"},
            {"site": "other.test", "result": "cooling", "ms": "0", "via": "session", "caller": "other"},
        ],
    )


async def t_session_no_port(http, fx):
    """A HANDOFF_CALLERS token on a service with no HANDOFF_PORT gets no grace: a handoff
    is what the grace waits for, and the service cannot give one."""
    was, handoff.HANDOFF_PORT = handoff.HANDOFF_PORT, 0
    try:
        a = await opened(http, {"url": site("/wall", "other.test")})
    finally:
        handoff.HANDOFF_PORT = was
    expect("other.test" not in pacing.pacer.held, "a service with no handoff held the site")
    left = pacing.pacer.cooling_left("other.test")
    expect(COOLDOWN - 60 < left <= COOLDOWN, "the rest did not start at the wall: %.1fs left" % left)
    expect(not any("A handoff can let" in n for n in a["notes"]), "the wall's note: %s" % a["notes"])


async def main():
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    # A grace is given only by a service with a handoff port. None listens here: the
    # tests ask for no handoff, and the grace reads only that the port is set.
    handoff.HANDOFF_PORT = 1
    tests = [
        ("a grace holds the site for its session", t_grace),
        ("no grace when off or cooling", t_grace_refused),
        ("a block during a hold", t_block_held),
        ("hold_for extends the hold to the handoff", t_hold_for),
        ("release, cleared and not", t_release),
        ("a clean load in the grace frees the site", t_clear_grace),
        ("one grace in a window", t_grace_once),
        ("the handoff's lines and the dashboard's pattern", t_lines),
        ("a session's wall holds the site for it", t_session_grace),
        ("the owner's own loads in its grace", t_session_owner),
        ("a clean load between two walls skips no rest", t_session_loop),
        ("a claim on a cooling site", t_claim),
        ("a site blocked while a load waits", t_blocked_while_waiting),
        ("a claim nothing came of", t_claim_unused),
        ("a handoff caller's one load of a cooling site", t_session_claim),
        ("a claimed load with no wall frees the site", t_session_claim_clean),
        ("a claimed load that fails is the one load", t_session_claim_failed),
        ("a claimed load a click starts", t_session_claim_click),
        ("a claimed load sent on to another site", t_session_claim_redirect),
        ("a claim left by a page's own load", t_session_claim_left),
        ("a claim in another tab", t_session_claim_two_tabs),
        ("what a person cannot finish", t_session_not_finishable),
        ("the site's name in a session's notes", t_notes_name_no_instruction),
        ("an error status with no body", t_bare_status),
        ("what takes no claim", t_session_claim_not_taken),
        ("a wall in a session's last handoff", t_session_last_handoff),
        ("a handoff asked for late", t_hold_late),
        ("what a blocked scrape's warning calls the page", t_wall_note_words),
        ("a session with no handoffs left claims nothing", t_session_no_handoffs_left),
        ("a walled scrape's warning", t_scrape_note),
        ("the time a walled scrape's warning gives", t_wall_note_time),
        ("a token outside HANDOFF_CALLERS", t_session_other_token),
        ("no grace on a service with no HANDOFF_PORT", t_session_no_port),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")
        timed = (pacing.pacer.held, pacing.pacer.cooling, pacing.pacer.site_next, pacing.pacer.graced)
        for entries in timed:
            entries.pop("other.test", None)

    return await harness.run(
        tests, session_port.session_app(), fx, during=[session_port.reap], after_each=cleanup
    )


if __name__ == "__main__":
    harness.main(main)
