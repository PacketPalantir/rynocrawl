"""The Pacer's holds for a handoff and the handoff's log lines: pacing.py's grace(),
hold_for(), release() and the owner hold() lets through, session.py's
after_load(), and outcomes.py's outcome and handoff lines. Run inside the image
against servers on 127.0.0.1:

    tests/run.sh . tests/grace_test.py

Never against a real site: tests/harness.py says how the tests are kept off
them. The Pacer's own cases run on a Pacer of their own with a clock the test
moves, so no case depends on how fast the machine runs.
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fail, Fixture, Outcomes, expect, expect_outcomes, site


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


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

from rynocrawl import browser, fetch, handoff, loading, outcomes, pacing, session_port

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


class Lines(logging.Handler):
    """The service's outcome and handoff lines while a with block runs, each as the
    journal holds it."""

    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter(SERVICE_FORMAT))
        self.lines = []

    def emit(self, record):
        if record.getMessage().startswith(("outcome ", "handoff ")):
            self.lines.append(self.format(record))

    def __enter__(self):
        log = harness.service_log()
        self.was = log.level, log.propagate
        log.addHandler(self)
        log.setLevel(logging.INFO)
        log.propagate = False
        return self

    def __exit__(self, *exc):
        log = harness.service_log()
        log.removeHandler(self)
        log.setLevel(self.was[0])
        log.propagate = self.was[1]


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
    }
    if request.path in pages:
        body, status = pages[request.path], 200
    elif request.path == "/wall":
        body, status = "<title>Just a moment...</title><p>checking</p>", 403
    else:
        body, status = "<title>Missing</title>", 404
    return web.Response(
        text="<!doctype html><html><body>%s</body></html>" % body, status=status, content_type="text/html"
    )


async def call(http, path, body=None, token="agent-token"):
    headers = {"Authorization": "Bearer " + token}
    async with http.post(harness.API + path, json=body, headers=headers) as r:
        return r.status, await r.json()


async def opened(http, body=None, token="agent-token"):
    st, b = await call(http, "/session/open", body or {}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    return b


async def act(http, name, sid, token="agent-token", **body):
    st, b = await call(http, "/session/" + name, {"id": sid, **body}, token)
    expect(st == 200, "%s answered %s: %s" % (name, st, json.dumps(b)[:600]))
    return b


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
