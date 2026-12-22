"""Tests for the browser's recovery from a kill: of the browser's own processes, as
a browser crash leaves things, and of Playwright's driver and everything under
it, as an OOM kill of the driver does. A session open in the killed browser is
closed at its next action, which answers 410, whether or not a scrape has
relaunched the browser first.

Never against a real site: tests/harness.py says how the tests are kept off
real sites, and tests/run.sh runs this file.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import signal
import sys
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fixture, expect, site

TOKEN = "recovery-token"

harness.load_service(
    {
        "DATA_DIR": "/tmp/recovery-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s" % hashlib.sha256(TOKEN.encode()).hexdigest(),
        "SESSION_SOURCES": "127.0.0.1/32",
        # A session for each action tried on a dead one: see dead_actions().
        "SESSION_MAX_PER_CALLER": "5",
        # No pause between loads, so a scrape is tried every half second after a kill.
        "SITE_GAP_MIN_MS": "0",
        "SITE_GAP_MAX_MS": "0",
        "GLOBAL_PER_MINUTE": "100000",
        "GLOBAL_PER_HOUR": "1000000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "300",
    }
)

from rynocrawl import api, browser, session_port

from aiohttp import web

holder = browser.holder
SESSION_API = ""  # main() sets it: the base URL of the session app

# The longest a scrape may take to answer again after a kill. Recovery is one
# relaunch and one load. LAUNCH_S is the service's own bound on a launch: one
# that takes longer is killed and fails its load. Under amd64 emulation on an
# arm64 host the relaunch and the scrape take 9 to 12 s. A dead driver the
# holder does not notice is relaunched only at RECYCLE_AFTER, after 200 failed
# loads, which takes over 100 s at one every RETRY_S.
RECOVERY_S = browser.LAUNCH_S

# The gap between two scrapes after a kill, as the bench tries them.
RETRY_S = 0.5

COUNT = [0]


async def site_handler(fx, request):
    COUNT[0] += 1
    body = (
        "<title>Page %d</title><main><h1>Page %d</h1><p>A page of the fixture.</p>"
        "<button>Bump</button></main>" % (COUNT[0], COUNT[0])
    )
    return web.Response(text="<!doctype html><html><body>%s</body></html>" % body, content_type="text/html")


async def scrape(http, path):
    """(whether a scrape of path answered with its page, what it answered)."""
    async with http.post(
        harness.API + "/v2/scrape",
        data=json.dumps({"url": site(path), "formats": ["markdown"]}),
        headers={"Content-Type": "application/json"},
    ) as r:
        b = await r.json(content_type=None)
    ok = r.status == 200 and b.get("success") is True and "A page of the fixture" in json.dumps(b)
    return ok, "%s %s" % (r.status, json.dumps(b)[:300])


async def session_call(http, name, body):
    async with http.post(
        SESSION_API + "/session/" + name, json=body, headers={"Authorization": "Bearer " + TOKEN}
    ) as r:
        return r.status, await r.json(content_type=None)


def alive(pid):
    """Whether a process is running: there, and no zombie waiting to be reaped."""
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


async def kill(driver_too):
    """SIGKILL the browser's processes, and with driver_too Playwright's driver as well, as
    the bench does. Returns once every one has ended."""
    manager = holder.manager
    driver = browser.driver_pid(manager)
    expect(driver is not None, "the service has no Playwright driver")
    pids = [pid for pid in browser.processes(manager) if driver_too or pid != driver]
    expect(len(pids) >= 2, "the browser has too few processes to kill: %s" % pids)
    for pid in pids:
        with contextlib.suppress(OSError):  # it ended meanwhile
            os.kill(pid, signal.SIGKILL)
    until = time.monotonic() + 10
    while any(alive(pid) for pid in pids) and time.monotonic() < until:
        await asyncio.sleep(0.05)
    left = [pid for pid in pids if alive(pid)]
    expect(not left, "killed processes still running after 10 s: %s" % left)
    return pids


async def recovered(http, tag):
    """Scrape every RETRY_S until one answers, and fail past RECOVERY_S. Returns the
    failures before the answer."""
    started = time.monotonic()
    failed: list[str] = []
    while True:
        left = max(0.1, RECOVERY_S - (time.monotonic() - started))
        try:
            ok, why = await asyncio.wait_for(scrape(http, "/%s/%d" % (tag, len(failed))), left)
        except TimeoutError:
            ok, why = False, "no answer within the time left"
        took = time.monotonic() - started
        if ok:
            print("      a scrape answered %.1f s after the kill, %d failed first" % (took, len(failed)))
            return failed
        failed.append(why)
        expect(
            took < RECOVERY_S,
            "no scrape answered within %d s of the kill: %d failed, the last: %s"
            % (RECOVERY_S, len(failed), failed[-1]),
        )
        await asyncio.sleep(RETRY_S)


# -- the tests --------------------------------------------------------------------


async def t_browser_killed(http, fx):
    """The browser's own processes killed, the driver left: the next scrape but one at most
    answers, in a new browser."""
    ok, why = await scrape(http, "/before-browser-kill")
    expect(ok, "the scrape before the kill: %s" % why)
    old = holder.browser
    await kill(driver_too=False)
    failed = await recovered(http, "after-browser-kill")
    # The driver tells the service of the browser's end in a message of its own,
    # and a load that begins before it arrives fails.
    expect(len(failed) <= 1, "%d scrapes failed after the browser was killed: %s" % (len(failed), failed))
    expect(holder.browser is not old, "the killed browser is still the holder's")


async def t_driver_killed(http, fx):
    """Playwright's driver and every process under it killed: the next scrape but one at
    most answers, in a new browser on a new driver."""
    ok, why = await scrape(http, "/before-driver-kill")
    expect(ok, "the scrape before the kill: %s" % why)
    old = holder.browser
    killed = await kill(driver_too=True)
    failed = await recovered(http, "after-driver-kill")
    # The service learns of the driver's end when it reads the driver's pipe, and
    # a load that begins before that read fails. kill() can return before it.
    expect(len(failed) <= 1, "%d scrapes failed after the driver had ended: %s" % (len(failed), failed[:3]))
    expect(holder.browser is not old, "the browser of the killed driver is still the holder's")
    expect(browser.driver_pid(holder.manager) not in killed, "the holder's driver is the one that was killed")


def dead_actions():
    """Each action tried on a session whose browser was killed, with its body. press
    fails on a dead context. The other four raise nothing there, and would answer
    200 with the page they last read."""
    return (
        ("press", {"key": "Tab"}),
        ("snapshot", {}),
        ("tabs", {}),
        ("back", {}),
        ("navigate", {"url": site("/session-next")}),
    )


async def dead_sessions(http, driver_too, relaunched):
    """Sessions open when the browser is killed, with its driver when driver_too, are
    gone: each one's next action is answered 410 at once, and the session is
    closed. With relaunched, a scrape first relaunches the browser. A session
    opened after them works."""
    sids = []
    actions = dead_actions()
    for name, _ in actions:
        st, b = await session_call(http, "open", {"url": site("/session-before-%s" % name)})
        expect(st == 200 and "id" in b, "the session's open: %s %s" % (st, json.dumps(b)[:300]))
        sids.append(b["id"])
    old: Any = holder.browser
    await kill(driver_too)
    if relaunched:
        await recovered(http, "between-%s" % ("driver" if driver_too else "browser"))
        expect(holder.browser is not old, "the scrape after the kill ran in the killed browser")
    else:
        # The service learns of the end when it reads the driver's pipe, or the
        # driver's message for the browser. kill() can return before that, and an
        # action in between runs into the dead browser.
        until = time.monotonic() + 10
        while old.is_connected() and time.monotonic() < until:
            await asyncio.sleep(0.05)
        expect(not old.is_connected(), "the killed browser still reads as connected after 10 s")
    for sid, (name, body) in zip(sids, actions, strict=True):
        started = time.monotonic()
        st, b = await asyncio.wait_for(session_call(http, name, {"id": sid, **body}), 30)
        took = time.monotonic() - started
        expect(
            st == 410 and "the browser restarted" in b.get("error", ""),
            "%s on a session whose browser was killed: %s %s" % (name, st, json.dumps(b)[:300]),
        )
        expect(took < 5, "%s on a dead session took %.1f s to fail" % (name, took))
        expect(sid not in browser.sessions, "the dead session of %s is still listed" % name)
        st, b = await session_call(http, name, {"id": sid, **body})
        expect(
            st == 404 and "the browser restarted under it" in b.get("error", ""),
            "%s again on the closed session: %s %s" % (name, st, json.dumps(b)[:300]),
        )
    st, b = await asyncio.wait_for(session_call(http, "open", {"url": site("/session-after")}), RECOVERY_S)
    expect(st == 200 and "id" in b, "a session after the kill: %s %s" % (st, json.dumps(b)[:300]))
    st, b = await session_call(http, "close", {"id": b["id"]})
    expect(st == 200, "the new session's close: %s %s" % (st, b))


async def t_session_driver_killed(http, fx):
    await dead_sessions(http, driver_too=True, relaunched=False)


async def t_session_driver_killed_relaunched(http, fx):
    await dead_sessions(http, driver_too=True, relaunched=True)


async def t_session_browser_killed(http, fx):
    await dead_sessions(http, driver_too=False, relaunched=False)


async def t_session_browser_killed_relaunched(http, fx):
    await dead_sessions(http, driver_too=False, relaunched=True)


async def main():
    global SESSION_API
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    runner = web.AppRunner(session_port.session_app(), access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    SESSION_API = "http://127.0.0.1:%d" % harness.bound_port(tcp)
    tests = [
        ("the browser's processes killed", t_browser_killed),
        ("the driver and all under it killed", t_driver_killed),
        ("sessions open when the driver is killed", t_session_driver_killed),
        ("sessions open when the driver is killed, and a scrape after", t_session_driver_killed_relaunched),
        ("sessions open when the browser is killed", t_session_browser_killed),
        ("sessions open when the browser is killed, and a scrape after", t_session_browser_killed_relaunched),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")

    try:
        return await harness.run(tests, api.api_app(), fx, after_each=cleanup)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    harness.main(main)
