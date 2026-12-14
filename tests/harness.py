"""The shared part of the service tests: the service loaded from its entry, a
guard that keeps every test off real sites, fixture servers on 127.0.0.1, the
outcome-line catcher, and the runner.

Never against a real site. A test runs in a throwaway container with no network
(tests/run.sh), where these names resolve to 127.0.0.1:

  site.test, other.test   the fixture site, which the test lets the service reach
  inside.test             a stand-in for the private network, which must see no request
  denied.test             the fixture site under a name on the deny list

A test file is run as a file, python -I tests/<name>_test.py, and finds this
module beside it. The service's modules read their settings when they are
imported, so a test file sets its settings, loads the service, and only then
imports from rynocrawl:

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import harness

    harness.load_service({"DATA_DIR": "/tmp/x-test", ...})
    from rynocrawl import api, browser

load_service runs /app/service.py, so a test exercises exactly the code the
image carries; SERVICE_FILE names another copy's entry, as tests/run.sh and
CI's service job do. It replaces only guard.address_allowed: the fixture's port
on 127.0.0.1 is let through, the real check decides the rest, and an address
that check would let through fails the run, so a test cannot reach a real site
even where the network is up.
"""

import asyncio
import importlib
import importlib.util
import logging
import os
import sys
import time
import traceback
from typing import Any

from aiohttp import ClientSession, web

SITE_PORT = INSIDE_PORT = 0  # a test file's main() sets them before any test
API = ""  # run() sets it: the base URL of the app under test
PUBLIC: list[str] = []  # public addresses the service asked for, each refused


def load_service(settings):
    """Load the service's entry with settings in the environment, as the image starts it.

    It checks that the rynocrawl package imported is the one beside the entry,
    and puts allowed() in front of the guard's own check."""
    os.environ.update(settings)
    os.makedirs(os.path.join(os.environ["DATA_DIR"], "sites"), exist_ok=True)
    entry = os.environ.get("SERVICE_FILE", "/app/service.py")
    spec = importlib.util.spec_from_file_location("service", entry)
    if spec is None or spec.loader is None or spec.origin is None:
        sys.exit("SERVICE_FILE does not name a Python file the service can be loaded from")
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
    # The entry put the package beside it first on sys.path. Test that copy, no other.
    base: Any = importlib.import_module("rynocrawl.base")
    guard: Any = importlib.import_module("rynocrawl.guard")
    beside = os.path.join(os.path.dirname(os.path.abspath(spec.origin)), "rynocrawl")
    if os.path.dirname(os.path.abspath(base.__file__)) != beside:
        sys.exit("the rynocrawl package imported is %s, not the one beside %s" % (base.__file__, spec.origin))
    real_allowed = guard.address_allowed

    def allowed(addr, port):
        if str(addr) == "127.0.0.1" and port == SITE_PORT:
            return True
        if real_allowed(addr, port):
            # A public address the service would have connected to. The tests
            # never reach a real site, and CI's job has the internet, so refuse
            # it here and fail the run in run().
            PUBLIC.append("%s:%s" % (addr, port))
        return False

    guard.address_allowed = allowed


def service_log():
    """The service's logger, once load_service has run."""
    return importlib.import_module("rynocrawl.base").log


def bound_port(tcp):
    """The port a started aiohttp site listens on."""
    server = tcp._server
    if not isinstance(server, asyncio.Server):
        raise RuntimeError("the site did not start")
    return server.sockets[0].getsockname()[1]


def site(path, host="site.test"):
    return "http://%s:%d%s" % (host, SITE_PORT, path)


def inside(path, host="inside.test"):
    return "http://%s:%d%s" % (host, INSIDE_PORT, path)


class Fixture:
    """An aiohttp server on 127.0.0.1 that records every request it is sent.

    handler(fx, request) answers each one."""

    def __init__(self, handler):
        self.handler = handler
        self.seen = []  # (monotonic time, method, host, path)
        self.requests = []
        self.runner = None
        self.port = 0

    async def start(self):
        async def record(request):
            self.seen.append((time.monotonic(), request.method, request.host.split(":")[0], request.path))
            self.requests.append(request)
            return await self.handler(self, request)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", record)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        tcp = web.TCPSite(self.runner, "127.0.0.1", 0)
        await tcp.start()
        self.port = bound_port(tcp)

    def hits(self, path, host="site.test"):
        """When each request for path at host arrived, any method."""
        return [t for t, m, h, p in self.seen if p == path and h == host]

    def last(self, path, host="site.test"):
        """When the last GET of path at host arrived, or None."""
        times = [t for t, m, h, p in self.seen if p == path and h == host and m == "GET"]
        return times[-1] if times else None


class Fail(Exception):
    pass


def expect(cond, what):
    if not cond:
        raise Fail(what)


class Outcomes(logging.Handler):
    """The service's outcome lines while a with block runs, each as a dict of its fields."""

    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("outcome "):
            self.lines.append(dict(kv.split("=", 1) for kv in message.split()[1:]))

    def __enter__(self):
        log = service_log()
        self.was = log.level, log.propagate
        log.addHandler(self)
        log.setLevel(logging.INFO)
        log.propagate = False
        return self

    def __exit__(self, *exc):
        log = service_log()
        log.removeHandler(self)
        log.setLevel(self.was[0])
        log.propagate = self.was[1]


def expect_outcomes(lines, want):
    """Each line has the fields its want names, an ms, and no path or query."""
    expect(len(lines) == len(want), "outcome lines %s, wanted %s" % (lines, want))
    for line, w in zip(lines, want, strict=True):
        expect(all(line.get(k) == v for k, v in w.items()), "outcome line %s, wanted %s" % (line, w))
        expect(line.get("ms", "").isdigit(), "outcome line has no ms: %s" % line)
        expect("/" not in line.get("site", "/"), "outcome line carries a path: %s" % line)


async def run(tests, app, fx, during=(), after_each=None):
    """Serve app on 127.0.0.1, start the browser, and run each test whose name holds ONLY.

    tests is a list of (name, test), each called as test(http, fx). during
    holds coroutine functions run beside the tests and cancelled after them;
    after_each runs after every test, passed or failed. The last line printed is
    "all N passed" or "N of M failed", which CI reads; the exit status is 1 on
    any failure, a public address asked for included."""
    global API
    browser = importlib.import_module("rynocrawl.browser")
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    API = "http://127.0.0.1:%d" % bound_port(tcp)
    await browser.holder.ensure()
    tasks = [asyncio.create_task(f()) for f in during]
    only = os.environ.get("ONLY")
    tests = [t for t in tests if not only or only in t[0]]
    failed = 0
    async with ClientSession() as http:
        for name, test in tests:
            started = time.monotonic()
            try:
                await test(http, fx)
                print("ok    %s (%.1fs)" % (name, time.monotonic() - started), flush=True)
            except Exception as exc:
                failed += 1
                print("FAIL  %s: %s" % (name, exc), flush=True)
                if not isinstance(exc, Fail):
                    traceback.print_exc()
            if after_each is not None:
                await after_each()
    for task in tasks:
        task.cancel()
    await runner.cleanup()
    await browser.holder.close()
    if PUBLIC:
        failed += 1
        print(
            "FAIL  a test asked for a public address, refused: %s" % ", ".join(sorted(set(PUBLIC))),
            flush=True,
        )
    print("%d of %d failed" % (failed, len(tests)) if failed else "all %d passed" % len(tests))
    return 1 if failed else 0


def main(start):
    """Run start, a test file's async main, with the service logging at LOG's level, and exit
    with what it returns."""
    logging.basicConfig(
        level=os.environ.get("LOG", "WARNING"), format="%(levelname)s %(message)s", stream=sys.stdout
    )
    sys.exit(asyncio.run(start()))
