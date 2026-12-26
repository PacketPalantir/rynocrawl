"""A latency and soak bench for rynocrawl, run inside its test image against servers on 127.0.0.1.

A manual script, not a suite: CI runs every tests/*_test.py and not this. It
loads no site. tests/harness.py keeps the service off real addresses, and
tests/run.sh runs this file with no network.

    tests/run.sh . tests/bench.py [N=20] [C=3] [MINUTES=10] [RATE=12] [JSON=-]

Each option is a flag as well (--n, --c, --minutes, --rate, --json), for a run
outside run.sh. run.sh passes NAME=value only, and its container is removed
when the run ends, so JSON=- prints the raw numbers on stdout, after the table.

The bench raises the pacer's limits (SITE_GAP_MIN_MS, SITE_GAP_MAX_MS,
GLOBAL_PER_MINUTE, GLOBAL_PER_HOUR) as the suites do, so a figure here is the
service's own time and leaves out the pause the pacer puts between page loads.
The output says so. Under emulation, as on an arm64 host running the amd64
image, the figures are a smoke run only.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import signal
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fixture, expect


def options():
    env = os.environ
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--n", type=int, default=int(env.get("N", 20)), help="requests per endpoint")
    p.add_argument("--c", type=int, default=int(env.get("C", 3)), help="concurrent scrapes")
    p.add_argument(
        "--minutes", type=float, default=float(env.get("MINUTES", 0)), help="soak length; 0 skips it"
    )
    p.add_argument("--rate", type=float, default=float(env.get("RATE", 12)), help="soak scrapes a minute")
    p.add_argument("--json", default=env.get("JSON", ""), help="write the raw numbers here; - for stdout")
    return p.parse_args()


OPTS = options()

TOKEN = "bench-token"
SESSION_API = ""  # bench() sets it: the base URL of the session app
COUNT = [0]
PACER = {
    "SITE_GAP_MIN_MS": "0",
    "SITE_GAP_MAX_MS": "0",
    "GLOBAL_PER_MINUTE": "100000",
    "GLOBAL_PER_HOUR": "1000000",
}
SETTINGS = {
    "DATA_DIR": "/tmp/bench",
    "SESSION_PORT": "0",
    "SESSION_CALLERS": "bench:act:%s" % hashlib.sha256(TOKEN.encode()).hexdigest(),
    "SESSION_SOURCES": "127.0.0.1/32",
    "CHALLENGE_WAIT_MS": "2000",
    "SETTLE_MS": "500",
    **PACER,
}

LOADED_AT = time.monotonic()
harness.load_service(SETTINGS)

from rynocrawl import api, browser, playwright_private, session_port

from aiohttp import web

ARTICLE = (
    "<title>Article %d</title><main><h1>Article %d</h1>"
    + "".join(
        "<p>Paragraph %d of a short article, with <a href='/rel'>a link</a> and <b>bold</b>.</p>" % i
        for i in range(20)
    )
    + "<ul><li>one</li><li>two</li></ul></main>"
)


def sitemap():
    """The sitemap, built when asked for: the fixture's port is known only once it has started."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join("<url><loc>%s</loc></url>" % harness.site("/page/%d" % i) for i in range(100))
        + "</urlset>"
    )


CONTROLS = (
    "<title>Controls</title><h1>Controls</h1><input aria-label='Name'> "
    "<button onclick=\"document.getElementById('o').textContent = 'clicked'\">Bump</button><p id='o'>idle</p>"
)


async def site_handler(fx, request):
    path = request.path

    def html(body):
        return web.Response(
            text="<!doctype html><html><body>%s</body></html>" % body, content_type="text/html"
        )

    if path == "/robots.txt":
        return web.Response(status=404, text="none", content_type="text/plain")
    if path == "/sitemap.xml":
        return web.Response(text=sitemap(), content_type="application/xml")
    if path == "/controls":
        return html(CONTROLS)
    # The fixture records every request. In this process that would be growth the soak reads as the service's.
    fx.seen.clear()
    fx.requests.clear()
    COUNT[0] += 1
    return html(ARTICLE % (COUNT[0], COUNT[0]))


# -- measuring -------------------------------------------------------------------------

TICK = os.sysconf("SC_CLK_TCK")
PAGE_KB = os.sysconf("SC_PAGE_SIZE") // 1024


def rss_mb(pid):
    """A process's resident set in MB, from /proc, or 0 where it has ended."""
    try:
        with open("/proc/%d/statm" % pid, encoding="ascii") as f:
            return int(f.read().split()[1]) * PAGE_KB / 1024
    except (OSError, ValueError, IndexError):
        return 0.0


def cpu_s(pid):
    """A process's user and system CPU seconds so far, from /proc."""
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        # utime, stime, and the cutime and cstime of the children it has waited for
        return sum(int(x) for x in fields[11:15]) / TICK
    except (OSError, ValueError, IndexError):
        return 0.0


def browser_pids():
    manager = browser.holder.manager
    return browser.processes(manager) if manager is not None else []


def snapshot():
    """The service's and the browser's resident MB, and the CPU seconds each has used."""
    pids = browser_pids()
    return {
        "service_mb": rss_mb(os.getpid()),
        "browser_mb": sum(rss_mb(p) for p in pids),
        "browser_procs": len(pids),
        "service_cpu_s": cpu_s(os.getpid()),
        "browser_cpu_s": sum(cpu_s(p) for p in pids),
        "pids": sorted(pids),
    }


def pct(values, q):
    """The q-th percentile by nearest rank, in the values' unit."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, round(q / 100 * len(ordered) + 0.4999) - 1))]


def stats(values):
    return {
        "n": len(values),
        "p50": pct(values, 50),
        "p95": pct(values, 95),
        "p99": pct(values, 99),
        "max": max(values) if values else float("nan"),
    }


class Timed:
    """Latencies in ms for each named step, and the failures."""

    def __init__(self):
        self.ms = {}
        self.errors = {}

    def add(self, name, started, ok=True, why=""):
        took = (time.monotonic() - started) * 1000
        if ok:
            self.ms.setdefault(name, []).append(took)
        else:
            self.errors.setdefault(name, []).append(why[:200])
        return took


async def post(http, path, body):
    async with http.post(
        harness.API + path, data=json.dumps(body), headers={"Content-Type": "application/json"}
    ) as r:
        return r.status, await r.json(content_type=None)


async def scrape(http, i, formats=("markdown",), timeout_s=120):
    st, b = await asyncio.wait_for(
        post(http, "/v2/scrape", {"url": harness.site("/article/%d" % i), "formats": list(formats)}),
        timeout_s,
    )
    ok = (
        st == 200
        and b.get("success") is True
        and "Paragraph" in json.dumps(b.get("data", {}).get(formats[0], ""))
    )
    return ok, "%s %s" % (st, json.dumps(b)[:150])


async def timed_scrape(http, timed, name, i, formats=("markdown",)):
    started = time.monotonic()
    try:
        ok, why = await scrape(http, i, formats)
    except Exception as exc:
        ok, why = False, "%s: %s" % (type(exc).__name__, exc)
    return timed.add(name, started, ok, why)


async def session_call(http, name, body):
    async with http.post(
        SESSION_API + "/session/" + name,
        json=body,
        headers={"Authorization": "Bearer " + TOKEN},
    ) as r:
        return r.status, await r.json(content_type=None)


def ref(snapshot_text, role, name):
    m = re.search(r'%s "%s"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]' % (role, re.escape(name)), snapshot_text or "")
    return m.group(1) if m else None


# -- the measurements ------------------------------------------------------------------


async def latencies(http, timed, n):
    for i in range(n):
        await timed_scrape(http, timed, "scrape markdown", i)
    for i in range(n):
        await timed_scrape(http, timed, "scrape html", n + i, ("html",))
    for _ in range(n):
        started = time.monotonic()
        try:
            st, b = await post(http, "/v2/map", {"url": harness.site("/"), "sitemap": "only"})
            ok, why = st == 200 and len(b.get("links") or []) > 0, "%s %s" % (st, json.dumps(b)[:150])
        except Exception as exc:
            ok, why = False, "%s: %s" % (type(exc).__name__, exc)
        timed.add("map", started, ok, why)
    for _ in range(n):
        await one_session(http, timed)


async def one_session(http, timed):
    started = time.monotonic()
    sid = None
    try:
        st, b = await session_call(http, "open", {"url": harness.site("/controls")})
        ok = st == 200 and "id" in b
        timed.add("session open", started, ok, "%s %s" % (st, json.dumps(b)[:150]))
        if not ok:
            return
        sid = b["id"]
        snap = b.get("snapshot")
        button, box = ref(snap, "button", "Bump"), ref(snap, "textbox", "Name")
        for name, action, body in (
            ("session click", "click", {"ref": button}),
            ("session type", "type", {"ref": box, "text": "Ada"}),
        ):
            started = time.monotonic()
            if body["ref"] is None:
                timed.add(name, started, False, "no ref in the snapshot")
                continue
            st, b = await session_call(http, action, {"id": sid, **body})
            timed.add(name, started, st == 200, "%s %s" % (st, json.dumps(b)[:150]))
    except Exception as exc:
        timed.add("session open", time.monotonic(), False, "%s: %s" % (type(exc).__name__, exc))
    finally:
        if sid is not None:
            started = time.monotonic()
            try:
                st, b = await session_call(http, "close", {"id": sid})
                timed.add("session close", started, st == 200, "%s %s" % (st, json.dumps(b)[:150]))
            except Exception as exc:
                timed.add("session close", started, False, "%s: %s" % (type(exc).__name__, exc))


async def under_load(http, c, n):
    """n scrapes through c at once, with memory sampled every 0.25 s and CPU over the run."""
    timed = Timed()
    before, wall = snapshot(), time.monotonic()
    peak = {"service_mb": 0.0, "browser_mb": 0.0, "procs": 0}
    done = asyncio.Event()

    async def sample():
        while not done.is_set():
            s = snapshot()
            peak["service_mb"] = max(peak["service_mb"], s["service_mb"])
            peak["browser_mb"] = max(peak["browser_mb"], s["browser_mb"])
            peak["procs"] = max(peak["procs"], s["browser_procs"])
            await asyncio.sleep(0.25)

    queue = iter(range(n))

    async def worker():
        for i in queue:
            await timed_scrape(http, timed, "scrape markdown", 5000 + i)

    sampler = asyncio.create_task(sample())
    await asyncio.gather(*(worker() for _ in range(c)))
    done.set()
    await sampler
    wall = time.monotonic() - wall
    after = snapshot()
    # The browser may have been relaunched, which restarts its CPU count. Then the figure is a floor.
    cpu_service = after["service_cpu_s"] - before["service_cpu_s"]
    cpu_browser = after["browser_cpu_s"] - before["browser_cpu_s"]
    return {
        "concurrency": c,
        "scrapes": n,
        "wall_s": wall,
        "throughput_per_s": len(timed.ms.get("scrape markdown", [])) / wall,
        "latency_ms": stats(timed.ms.get("scrape markdown", [])),
        "errors": len(timed.errors.get("scrape markdown", [])),
        "peak_service_mb": peak["service_mb"],
        "peak_browser_mb": peak["browser_mb"],
        "peak_browser_procs": peak["procs"],
        "cpu_service_pct": 100 * cpu_service / wall,
        "cpu_browser_pct": 100 * cpu_browser / wall,
    }


async def recovery(http, mode):
    """Kill the browser, then scrape until one answers. Time to that answer.

    mode "browser" kills the browser's own processes and leaves Playwright's driver, as a crashed
    browser does. Mode "driver" kills the driver too, and so every process under it."""
    before = snapshot()
    driver = playwright_private.driver_pid(browser.holder.manager)
    pids = [p for p in browser_pids() if mode == "driver" or p != driver]
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    killed = len(pids)
    started = time.monotonic()
    attempts, last = 0, ""
    while time.monotonic() - started < 240:
        attempts += 1
        try:
            ok, last = await scrape(http, 9000 + attempts, timeout_s=120)
        except Exception as exc:
            ok, last = False, "%s: %s" % (type(exc).__name__, exc)
        if ok:
            after = snapshot()
            return {
                "mode": mode,
                "recovered": True,
                "seconds": time.monotonic() - started,
                "attempts": attempts,
                "killed_procs": killed,
                "new_browser": not set(before["pids"]) & set(after["pids"]),
            }
        await asyncio.sleep(0.5)
    return {
        "mode": mode,
        "recovered": False,
        "seconds": time.monotonic() - started,
        "attempts": attempts,
        "last": last,
    }


async def soak(http, minutes, rate):
    gap = 60.0 / rate
    total = minutes * 60
    start = time.monotonic()
    samples: list[tuple[float, dict]] = []  # (t, snapshot)
    scrapes: list[tuple[float, float]] = []  # (t, ms)
    next_sample, next_scrape, i = start, start, 0
    launches = {id(browser.holder.manager)}
    timed = Timed()
    while time.monotonic() - start < total:
        now = time.monotonic()
        if now >= next_sample:
            s = snapshot()
            samples.append((now - start, s))
            launches.add(id(browser.holder.manager))
            print(
                "  soak %5.0fs  service %6.1f MB  browser %7.1f MB  scrapes %d"
                % (now - start, s["service_mb"], s["browser_mb"], len(scrapes)),
                flush=True,
            )
            next_sample += 30
        if now >= next_scrape:
            i += 1
            ms = await timed_scrape(http, timed, "soak", 20000 + i)
            scrapes.append((now - start, ms))
            next_scrape += gap
            continue
        await asyncio.sleep(min(0.2, max(0.0, min(next_sample, next_scrape) - time.monotonic())))
    samples.append((time.monotonic() - start, snapshot()))

    def tenth(items, key, first):
        cut = len(items) // 10 or 1
        part = items[:cut] if first else items[-cut:]
        return statistics.fmean(key(x) for x in part) if part else float("nan")

    def growth(key):
        a, b = tenth(samples, key, True), tenth(samples, key, False)
        return {"first_tenth": a, "last_tenth": b, "change": b - a}

    lat = scrapes
    return {
        "minutes": minutes,
        "rate_per_min": rate,
        "scrapes": len(scrapes),
        "errors": len(timed.errors.get("soak", [])),
        "samples": [
            {
                "t": t,
                "service_mb": s["service_mb"],
                "browser_mb": s["browser_mb"],
                "browser_procs": s["browser_procs"],
            }
            for t, s in samples
        ],
        "service_mb": growth(lambda s: s[1]["service_mb"]),
        "browser_mb": growth(lambda s: s[1]["browser_mb"]),
        "total_mb": growth(lambda s: s[1]["service_mb"] + s[1]["browser_mb"]),
        "p50_ms_first_tenth": tenth(lat, lambda x: x[1], True),
        "p50_ms_last_tenth": tenth(lat, lambda x: x[1], False),
        "browser_relaunches": len(launches) - 1,
        "recycle_after": browser.RECYCLE_AFTER,
    }


# -- the report ------------------------------------------------------------------------


def fmt(x):
    return "%8.0f" % x if not math.isnan(x) else "     n/a"


def report(out):
    print()
    print(
        "rynocrawl bench (a smoke run unless on an amd64 host; the browser is real, the sites are fixtures)"
    )
    print(
        "pacer raised for the run: SITE_GAP_MIN_MS=%(SITE_GAP_MIN_MS)s SITE_GAP_MAX_MS=%(SITE_GAP_MAX_MS)s "
        "GLOBAL_PER_MINUTE=%(GLOBAL_PER_MINUTE)s GLOBAL_PER_HOUR=%(GLOBAL_PER_HOUR)s" % PACER
    )
    print("so these are the service's own times, without the pause the pacer puts between loads")
    print(
        "options: N=%d C=%d MINUTES=%g RATE=%g/min  MAX_CONCURRENT_PAGES=%d RECYCLE_AFTER=%d  cpus=%s"
        % (OPTS.n, OPTS.c, OPTS.minutes, OPTS.rate, browser.MAX_PAGES, browser.RECYCLE_AFTER, os.cpu_count())
    )
    print()
    print("latency per endpoint (ms)")
    print("%-18s %5s %8s %8s %8s %8s %6s" % ("endpoint", "n", "p50", "p95", "p99", "max", "errors"))
    for name, s in out["latency"].items():
        print(
            "%-18s %5d %s %s %s %s %6d"
            % (
                name,
                s["n"],
                fmt(s["p50"]),
                fmt(s["p95"]),
                fmt(s["p99"]),
                fmt(s["max"]),
                out["latency_errors"][name],
            )
        )
    print()
    cold = out["cold_start"]
    print(
        "cold start: service load to first answered scrape %.2f s (the first scrape alone %.0f ms)"
        % (cold["load_to_first_scrape_s"], cold["first_scrape_ms"])
    )
    print(
        "warm scrape: p50 %.0f ms over %d"
        % (out["latency"]["scrape markdown"]["p50"], out["latency"]["scrape markdown"]["n"])
    )
    print()
    u = out["under_load"]
    print("under %d concurrent scrapes (%d scrapes, %.1f s)" % (u["concurrency"], u["scrapes"], u["wall_s"]))
    print(
        "  throughput %.2f/s  latency p50 %.0f p95 %.0f p99 %.0f ms  errors %d"
        % (
            u["throughput_per_s"],
            u["latency_ms"]["p50"],
            u["latency_ms"]["p95"],
            u["latency_ms"]["p99"],
            u["errors"],
        )
    )
    print(
        "  peak RSS: service %.0f MB, browser %.0f MB (%d processes)"
        % (u["peak_service_mb"], u["peak_browser_mb"], u["peak_browser_procs"])
    )
    print(
        "  CPU (percent of one core): service %.0f, browser %.0f"
        % (u["cpu_service_pct"], u["cpu_browser_pct"])
    )
    print(
        "idle RSS before the run: service %.0f MB, browser %.0f MB"
        % (out["idle"]["service_mb"], out["idle"]["browser_mb"])
    )
    print()
    for r in out["recovery"]:
        what = "its own processes" if r["mode"] == "browser" else "the driver and all under it"
        if r["recovered"]:
            print(
                "recovery, killed %s (%d processes): a scrape answered after %.2f s "
                "(%d attempt%s, new browser: %s)"
                % (
                    what,
                    r["killed_procs"],
                    r["seconds"],
                    r["attempts"],
                    "" if r["attempts"] == 1 else "s",
                    r["new_browser"],
                )
            )
        else:
            print(
                "recovery, killed %s: NO scrape answered in %.0f s (%d attempts); last: %s"
                % (what, r["seconds"], r["attempts"], r["last"])
            )
    if "soak" in out:
        s = out["soak"]
        print()
        print(
            "soak: %g min at %g/min, %d scrapes, %d errors, %d browser relaunches (RECYCLE_AFTER=%d)"
            % (
                s["minutes"],
                s["rate_per_min"],
                s["scrapes"],
                s["errors"],
                s["browser_relaunches"],
                s["recycle_after"],
            )
        )
        print("%-10s %12s %12s %10s" % ("RSS (MB)", "first tenth", "last tenth", "change"))
        for key, label in (("service_mb", "service"), ("browser_mb", "browser"), ("total_mb", "total")):
            g = s[key]
            print("%-10s %12.1f %12.1f %+10.1f" % (label, g["first_tenth"], g["last_tenth"], g["change"]))
        print(
            "scrape p50 ms: first tenth %.0f, last tenth %.0f"
            % (s["p50_ms_first_tenth"], s["p50_ms_last_tenth"])
        )


async def bench(http, fx):
    out = {"options": vars(OPTS), "pacer": PACER}
    session_app = session_port.session_app()
    runner = web.AppRunner(session_app, access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    global SESSION_API
    SESSION_API = "http://127.0.0.1:%d" % harness.bound_port(tcp)
    reaper = asyncio.create_task(session_port.reap())
    try:
        # Cold start: the service was loaded at LOADED_AT, and harness.run has since launched the browser.
        timed = Timed()
        first = await timed_scrape(http, timed, "first", 1)
        expect(not timed.errors, "the first scrape failed: %s" % timed.errors)
        out["cold_start"] = {"load_to_first_scrape_s": time.monotonic() - LOADED_AT, "first_scrape_ms": first}
        out["idle"] = snapshot()
        print("cold start done; measuring latency", flush=True)

        timed = Timed()
        await latencies(http, timed, OPTS.n)
        out["latency"] = {k: stats(v) for k, v in timed.ms.items()}
        out["latency_errors"] = {k: len(timed.errors.get(k, [])) for k in out["latency"]}
        for name, why in timed.errors.items():
            print("  failures in %s, first: %s" % (name, why[0]), flush=True)
            out["latency"].setdefault(name, stats([]))
            out["latency_errors"][name] = len(why)
        print("latency done; measuring %d concurrent scrapes" % OPTS.c, flush=True)

        out["under_load"] = await under_load(http, OPTS.c, max(OPTS.n, OPTS.c * 4))
        print("load done; killing the browser", flush=True)
        out["recovery"] = [await recovery(http, "browser")]
        if out["recovery"][0]["recovered"]:
            print("killing the driver too", flush=True)
            out["recovery"].append(await recovery(http, "driver"))
        expect(
            all(r["recovered"] for r in out["recovery"]), "no scrape answered after the browser was killed"
        )
        if OPTS.minutes > 0:
            print("soak: %g minutes" % OPTS.minutes, flush=True)
            out["soak"] = await soak(http, OPTS.minutes, OPTS.rate)
    finally:
        reaper.cancel()
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "bench cleanup")
        await runner.cleanup()
        if "latency" in out:
            report(out)
            if OPTS.json == "-":
                print("BENCH JSON " + json.dumps(out, default=str))
            elif OPTS.json:
                with open(OPTS.json, "w", encoding="utf-8") as f:
                    json.dump(out, f, indent=2, default=str)


async def main():
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    return await harness.run([("bench", bench)], api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
