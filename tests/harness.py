"""The shared part of the service tests: the service loaded from its entry, a
guard that keeps every test off real sites, fixture servers on 127.0.0.1, a fake
model API for the json and summary formats, the outcome-line catcher, and the
runner.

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
import contextlib
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import re
import socket
import ssl
import sys
import time
import traceback
from typing import Any

from aiohttp import ClientSession, web

SITE_PORT = INSIDE_PORT = 0  # a test file's main() sets them before any test
TLS_PORT = 0  # https_site() sets it while it serves
API = ""  # run() sets it: the base URL of the app under test
PUBLIC: list[str] = []  # public addresses the service asked for, each refused
_spare = 0  # spare_port()'s last step below the ephemeral range
VISITOR: Any = None  # load_service() sets it: the service's own loading.act_human


async def no_visitor(page, rounds=None):
    """The suites' stand-in for loading.act_human: no move, no scroll, no wait."""


def load_service(settings):
    """Load the service's entry with settings in the environment, as the image starts it.

    It checks that the rynocrawl package imported is the one beside the entry,
    puts allowed() in front of the guard's own check, and takes out what runs at
    a person's pace: the scrape's visitor (VISITOR keeps the real one) and the
    waits base.PACE_SCALE scales.

    The identity is preset:linux unless the environment or settings name
    another. Unset, it would follow the kernel, and a Mac's Docker VM would
    make it preset:macos. A suite then tests one identity on a Mac and in CI."""
    os.environ.setdefault("CAMOUFOX_IDENTITY", "preset:linux")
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
    # A scrape's visitor moves, scrolls and lingers about 3.6 s a page, and its moves
    # alone are 2 s of round trips to the browser. A session waits after each action
    # and between keys. Over the suites' hundreds of loads and actions that is most
    # of their time. load_test.py's visitor test and input_test.py's rhythm test run
    # the real ones at a person's pace.
    global VISITOR
    loading: Any = importlib.import_module("rynocrawl.loading")
    VISITOR = loading.act_human
    loading.act_human = no_visitor
    base.PACE_SCALE = 0.0

    def allowed(addr, port):
        if str(addr) == "127.0.0.1" and port and port in (SITE_PORT, TLS_PORT):
            return True
        if real_allowed(addr, port):
            # A public address the service would have connected to. The tests
            # never reach a real site, and CI's job has the internet, so refuse
            # it here and fail the run in run().
            PUBLIC.append("%s:%s" % (addr, port))
        return False

    guard.address_allowed = allowed


def sha(text):
    """A token's or a key's SHA-256, as SESSION_CALLERS and API_KEYS hold it."""
    return hashlib.sha256(text.encode()).hexdigest()


def service_log():
    """The service's logger, once load_service has run."""
    return importlib.import_module("rynocrawl.base").log


def spare_port():
    """A port free on every address, for a service the test starts and that binds the
    port itself, some seconds later. Each call returns another port.

    The port lies below the kernel's ephemeral range. A port inside it can go to any
    outgoing connection between the pick and the bind, and the browser opens many to
    the Guard while it launches. The bind then fails with EADDRINUSE. Below the range,
    only a listener takes a port."""
    global _spare
    try:
        with open("/proc/sys/net/ipv4/ip_local_port_range", encoding="ascii") as f:
            low = int(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        low = 32768
    span = max(1, min(8000, low - 1024))
    if not _spare:
        _spare = os.getpid() % span
    for _ in range(span):
        _spare = _spare % span + 1
        port = low - _spare
        with socket.socket() as probe:
            try:
                probe.bind(("", port))
            except OSError:
                continue
        return port
    raise RuntimeError("no free port in the %d below %d" % (span, low))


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


@contextlib.asynccontextmanager
async def https_site(fx):
    """fx's pages over https too while the block runs. Yields their base URL. The certificate
    is the session port's own, which no browser trusts, so a session opened in the
    block takes any certificate."""
    global TLS_PORT
    session: Any = importlib.import_module("rynocrawl.session")
    tls: Any = importlib.import_module("rynocrawl.tls")
    tcp = web.TCPSite(fx.runner, "127.0.0.1", 0, ssl_context=tls.tls_context())
    await tcp.start()
    real = session.make_context
    session.make_context = lambda browser, **options: real(browser, ignore_https_errors=True, **options)
    TLS_PORT = bound_port(tcp)
    try:
        yield "https://site.test:%d" % TLS_PORT
    finally:
        session.make_context, TLS_PORT = real, 0
        await tcp.stop()


def chat(content, finish="stop"):
    """An OpenAI chat completion whose one choice holds content."""
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}
        ],
    }


class FakeModel(Fixture):
    """An OpenAI-compatible chat completions API on 127.0.0.1, for the json and summary
    formats. It never runs a model.

    Each POST to /v1/chat/completions takes the next answer in script: a string,
    sent as the reply's content, or a coroutine function of the request's body
    that returns a web.Response. With the script empty it answers 500. bodies
    holds the JSON of each call and calls its headers, in order. busy is the
    most calls it held at once."""

    def __init__(self):
        super().__init__(FakeModel.answer)
        self.script: list[Any] = []
        self.bodies: list[dict] = []
        self.calls: list[dict] = []
        self.open = 0
        self.busy = 0

    async def answer(self, request):
        if request.method != "POST" or request.path != "/v1/chat/completions":
            return web.Response(status=404)
        body = await request.json()
        self.bodies.append(body)
        self.calls.append(dict(request.headers))
        if not self.script:
            return web.json_response({"error": {"message": "the script is empty"}}, status=500)
        step = self.script.pop(0)
        self.open += 1
        self.busy = max(self.busy, self.open)
        try:
            if isinstance(step, str):
                return web.json_response(chat(step))
            return await step(body)
        finally:
            self.open -= 1

    def reset(self):
        self.script, self.bodies, self.calls, self.busy = [], [], [], 0


class Fail(Exception):
    pass


class LinkLost(Fail):
    """Playwright's link into a person's page, in a test's own Camoufox, died with the
    handoff open: the page answers no evaluate and sends no event, while a fresh page
    in the same browser still answers. It is a fault of Camoufox's agent for that
    one page, in about 4% of the times one is opened, and the page itself works on.
    run() runs a test that raises it again, up to LINK_TRIES times in all."""


async def link_lost(page):
    """Whether Playwright's link into page is gone while its browser still answers."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(page.evaluate("() => 1"), 10)
        return False
    try:
        fresh = await asyncio.wait_for(page.context.new_page(), 10)
    except Exception:
        return False
    try:
        return await asyncio.wait_for(fresh.evaluate("() => 1 + 1"), 10) == 2
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(fresh.close(), 10)


def expect(cond, what):
    if not cond:
        raise Fail(what)


async def until(check, seconds, what):
    """Wait for check(), an async or plain callable, to be true, and return what it gave.
    what says what failed, or is a callable, async or plain, that says it as the
    wait runs out."""
    deadline = time.monotonic() + seconds
    while True:
        got = check()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return got
        if time.monotonic() > deadline:
            if callable(what):
                what = what()
                if asyncio.iscoroutine(what):
                    what = await what
            raise Fail("in %ss, %s" % (seconds, what))
        await asyncio.sleep(0.05)


def alive(pid):
    """Whether a process is running: there, and no zombie waiting to be reaped."""
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def trust():
    """A TLS client that trusts the authority the service made, as a person's device
    does, and checks the served certificate's name."""
    return ssl.create_default_context(cafile=os.path.join(os.environ["DATA_DIR"], "handoff-tls", "ca.pem"))


async def post(http, path, body):
    """POST body to the API, and (status, reply)."""
    async with http.post(
        API + path, data=json.dumps(body), headers={"Content-Type": "application/json"}
    ) as r:
        return r.status, await r.json(content_type=None)


async def call(http, path, body=None, token="agent-token", method="POST"):
    """A session call with a caller's token, or with none, and (status, reply)."""
    headers = {"Authorization": "Bearer " + token} if token else {}
    async with http.request(method, API + path, json=body, headers=headers) as r:
        return r.status, await r.json()


async def opened(http, body=None, token="agent-token"):
    """The reply of a session opened with body."""
    st, b = await call(http, "/session/open", body or {}, token)
    expect(st == 200, "open answered %s: %s" % (st, b))
    return b


async def act(http, name, sid, token="agent-token", want=200, **body):
    """The reply of one action in a session, which must answer want."""
    st, b = await call(http, "/session/" + name, {"id": sid, **body}, token)
    expect(st == want, "%s answered %s, wanted %s: %s" % (name, st, want, json.dumps(b)[:600]))
    return b


def ref(snapshot, role, name):
    """The ref of the element a snapshot shows with this role and name."""
    m = re.search(r'%s "%s"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]' % (role, re.escape(name)), snapshot or "")
    if m is None:
        raise Fail("no %s %r in the snapshot:\n%s" % (role, name, snapshot))
    return m.group(1)


# Where Firefox says a script of its own came from, when its content blocker's
# line 19 trips a handoff page's policy: a blob of the extension in a browser that
# has loaded pages, and sandbox eval code in a new one. A page's own scripts are
# files under /static/, and are named so.
BROWSERS_OWN = ("moz-extension:", '{file: "sandbox eval code"')


def page_clean(said):
    """Nothing of a handoff page's refused by the door's policy, and no error from it,
    in what the page logged. The browser's own scripts are left out."""
    page_s = [line for line in said if not any(own in line for own in BROWSERS_OWN)]
    refused = [line for line in page_s if "Content-Security-Policy" in line]
    expect(not refused, "the door's policy refused something of the page's: %s" % refused[:3])
    errors = [line for line in page_s if line.startswith("error")]
    expect(not errors, "the page's errors: %s" % errors[:3])


class Outcomes(logging.Handler):
    """The service's outcome lines while a with block runs, each as a dict of its fields.
    A subclass's emit() keeps other lines, of LEVEL and up."""

    LEVEL = logging.INFO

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
        log.setLevel(self.LEVEL)
        log.propagate = False
        return self

    def __exit__(self, *exc):
        log = service_log()
        log.removeHandler(self)
        log.setLevel(self.was[0])
        log.propagate = self.was[1]


class Said(Outcomes):
    """Every line the service logs while a with block runs, as its text."""

    def emit(self, record):
        self.lines.append(record.getMessage())


def expect_outcomes(lines, want):
    """Each line has the fields its want names, an ms, and no path or query."""
    expect(len(lines) == len(want), "outcome lines %s, wanted %s" % (lines, want))
    for line, w in zip(lines, want, strict=True):
        expect(all(line.get(k) == v for k, v in w.items()), "outcome line %s, wanted %s" % (line, w))
        expect(line.get("ms", "").isdigit(), "outcome line has no ms: %s" % line)
        expect("/" not in line.get("site", "/"), "outcome line carries a path: %s" % line)


# Seconds one test may take. A test that hangs fails by name, and the tests after it
# still run, before the file's own limit in CI (10 minutes) stops the file.
TEST_S = 240


# How often a test that raises LinkLost runs. A test that opens two pages loses one in
# about 8% of its runs, so two tries in a row still failed now and then.
LINK_TRIES = 3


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
            for attempt in range(1, LINK_TRIES + 1):
                try:
                    async with asyncio.timeout(TEST_S):
                        await test(http, fx)
                    print("ok    %s (%.1fs)" % (name, time.monotonic() - started), flush=True)
                except LinkLost as exc:
                    if attempt < LINK_TRIES:
                        print("again %s: the person's page lost its link: %s" % (name, exc), flush=True)
                        if after_each is not None:
                            await after_each()
                        continue
                    failed += 1
                    print("FAIL  %s, run %d times: %s" % (name, attempt, exc), flush=True)
                except Exception as exc:
                    failed += 1
                    print("FAIL  %s: %s" % (name, exc), flush=True)
                    if not isinstance(exc, Fail):
                        traceback.print_exc()
                break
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
