"""Tests for the API's gate and its keys, GET /, --health, the entry point and the
watchdog, run inside the image against servers on 127.0.0.1.

Never against a real site: tests/harness.py says how the tests are kept off real
sites, and tests/run.sh runs this file. The watchdog runs in a child process of
this file (--stall), so its exit ends only the child.
"""

import ast
import asyncio
import base64
import contextlib
import hashlib
import importlib
import json
import logging
import os
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def block_for(seconds):
    """Hold the calling thread, as a slow call made on the event loop holds the loop."""
    time.sleep(seconds)


def stall(mode):
    """The watchdog's child: start it on a loop, then block the loop or idle on it.

    block holds the loop 5 s, short 3 s, and idle awaits 4 s, which leaves the
    loop free."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(os.environ.get("SERVICE_FILE", "/app/service.py"))))
    watchdog = importlib.import_module("rynocrawl.watchdog")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)

    async def on_the_loop():
        watchdog.start()
        print("started", flush=True)
        if mode == "idle":
            await asyncio.sleep(4)
        else:
            block_for({"block": 5, "short": 3}[mode])
        print("unblocked", flush=True)

    asyncio.run(on_the_loop())


if __name__ == "__main__" and sys.argv[1:2] == ["--stall"]:
    stall(sys.argv[2])
    sys.exit(0)


sys.path.insert(0, HERE)
import harness
from harness import Fixture, expect, site

harness.load_service(
    {
        "DATA_DIR": "/tmp/gate-test",
        "API_HOSTS": "rynocrawl.test  Other.Test.",
        "SITE_GAP_MIN_MS": "300",
        "SITE_GAP_MAX_MS": "400",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "2000",
        "SETTLE_MS": "500",
    }
)

from rynocrawl import api, gate

from aiohttp import web


def client_bodies():
    """FIRECRAWL_PY and OPEN_WEBUI, the exact bodies Hermes and Open WebUI send, read
    from api_test.py, which holds the one copy of each."""
    with open(os.path.join(HERE, "api_test.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("FIRECRAWL_PY", "OPEN_WEBUI"):
                found[name] = ast.literal_eval(node.value)
    return found["FIRECRAWL_PY"], found["OPEN_WEBUI"]


FIRECRAWL_PY, OPEN_WEBUI = client_bodies()

ARTICLE = (
    "<!doctype html><html><head><title>Gate article</title></head><body>"
    "<main><h1>Through the gate</h1><p>A paragraph that made it.</p></main></body></html>"
)


async def site_handler(fx, request):
    if request.path == "/article":
        return web.Response(text=ARTICLE, content_type="text/html")
    return web.Response(text="<!doctype html><title>Page</title><p>page</p>", content_type="text/html")


def port():
    return int(harness.API.rsplit(":", 1)[1])


async def exchange(head, body=b""):
    """Send one request exactly as written, each line feed in head sent as CRLF, and
    return every byte of the reply."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port())
    writer.write(head.replace(b"\n", b"\r\n") + body)
    await writer.drain()
    data = await reader.read()
    writer.close()
    return data


async def raw(text, body=b""):
    """Send one request exactly as written, and return (status, the reply's JSON or its text).
    text may be bytes, for a header that is not UTF-8."""
    data = await exchange(text.encode() if isinstance(text, str) else text, body)
    head, _, payload = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    try:
        return status, json.loads(payload)
    except ValueError:
        return status, payload.decode("utf-8", "replace")


async def get_root(http, headers):
    async with http.get(harness.API + "/", headers=headers) as r:
        return r.status, await r.json(content_type=None)


async def post(http, path, body, headers):
    async with http.post(harness.API + path, data=json.dumps(body), headers=headers) as r:
        return r.status, await r.json(content_type=None)


JSON = {"Content-Type": "application/json"}


def refused(status, reply, want_status, code):
    expect(status == want_status, "wanted %d %s, got %d: %s" % (want_status, code, status, reply))
    expect(
        isinstance(reply, dict) and reply.get("success") is False and reply.get("code") == code,
        "a refusal's body lacks success false and code %s: %s" % (code, reply),
    )
    expect(isinstance(reply.get("error"), str) and reply["error"], "a refusal says no reason: %s" % reply)


# -- the tests --------------------------------------------------------------------


async def t_host_values(http, fx):
    allowed = [
        "127.0.0.1",
        "127.0.0.1:3002",  # what a compose healthcheck inside the container sends
        "192.0.2.10:3002",
        "[::1]",
        "[::1]:3002",
        "[2001:db8::1]:3002",
        "rynocrawl.test",
        "RYNOCRAWL.test:3002",
        "rynocrawl.test.",
        "other.test",
    ]
    for value in allowed:
        expect(gate.host_allowed(value), "Host %r was refused" % value)
    for value in [
        "",
        "evil.example",
        "evil.example:3002",
        "sub.rynocrawl.test",
        "rynocrawl.test.evil.example",
        "::1",
        "[::1",
        "[evil.example]:3002",
        "[127.0.0.1]",
        "127.0.0.1:",
        "127.0.0.1:abc",
        "127.0.0.1:3002:3002",
        "127.1",
        "0x7f.0.0.1",
        "010.0.0.1",
        "2130706433",
        "127.0.0.1.",
        "127.0.0.1 ",
        "127.0.0.1:３００２",
    ]:
        expect(not gate.host_allowed(value), "Host %r was let through" % value)


async def t_host(http, fx):
    for value in ("evil.example", "evil.example:%d" % port(), "sub.rynocrawl.test"):
        st, b = await get_root(http, {"Host": value})
        refused(st, b, 403, "HOST_REFUSED")
        st, b = await post(http, "/v2/scrape", {"url": site("/article")}, {**JSON, "Host": value})
        refused(st, b, 403, "HOST_REFUSED")
    for value in ("127.0.0.1:%d" % port(), "127.0.0.1", "rynocrawl.test:%d" % port(), "[::1]:%d" % port()):
        st, b = await get_root(http, {"Host": value})
        expect(st == 200 and b.get("status") == "healthy", "GET / with Host %s: %s %s" % (value, st, b))
    # HTTP/1.0 lets a request carry no Host at all.
    st, b = await raw("GET / HTTP/1.0\n\n")
    refused(st, b, 403, "HOST_REFUSED")
    # aiohttp's parser refuses a second Host before the gate sees it.
    st, b = await raw("GET / HTTP/1.1\nHost: 127.0.0.1\nHost: evil.example\nConnection: close\n\n")
    expect(st == 400, "two Host headers: %s %s" % (st, b))
    expect(not fx.seen, "a refused request reached the site: %s" % fx.seen)


async def t_origin(http, fx):
    gate._logged.clear()
    lines = []

    class Catch(logging.Handler):
        def emit(self, record):
            if record.getMessage().startswith("api refused"):
                lines.append(record.getMessage())

    log = harness.service_log()
    catch = Catch()
    log.addHandler(catch)
    try:
        for origin in ("https://evil.example", "null", "http://127.0.0.1:%d" % port()):
            st, b = await get_root(http, {"Origin": origin})
            refused(st, b, 403, "ORIGIN_REFUSED")
            st, b = await post(http, "/v2/scrape", {"url": site("/article")}, {**JSON, "Origin": origin})
            refused(st, b, 403, "ORIGIN_REFUSED")
        # A browser's preflight carries Origin too.
        async with http.options(
            harness.API + "/v2/scrape",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
        ) as r:
            refused(r.status, await r.json(content_type=None), 403, "ORIGIN_REFUSED")
    finally:
        log.removeHandler(catch)
    expect(len(lines) == 1, "seven refusals in a row wrote %d log lines, wanted 1: %s" % (len(lines), lines))
    expect("Origin header" in lines[0] and "127.0.0.1" in lines[0], "the log line: %s" % lines[0])
    expect(not fx.seen, "a refused request reached the site: %s" % fx.seen)


async def t_content_type(http, fx):
    body = {"url": site("/article"), "bogus": 1}  # a 400 from the schema means the gate let it in
    for value in (
        "text/plain",
        "text/plain; charset=utf-8",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
        "application/json-patch+json",
        "application/jsonp",
        "",
    ):
        st, b = await post(http, "/v2/scrape", body, {"Content-Type": value})
        refused(st, b, 415, "CONTENT_TYPE_REFUSED")
    st, b = await raw(
        "POST /v2/scrape HTTP/1.1\nHost: 127.0.0.1\nContent-Length: 2\nConnection: close\n\n", b"{}"
    )
    refused(st, b, 415, "CONTENT_TYPE_REFUSED")
    for value in ("application/json", "application/json; charset=utf-8", "Application/JSON ; charset=UTF-8"):
        st, b = await post(http, "/v2/scrape", body, {"Content-Type": value})
        expect(st == 400 and b.get("details"), "Content-Type %r: %s %s" % (value, st, b))
    # A GET needs no Content-Type, and one is not checked.
    st, b = await get_root(http, {"Content-Type": "text/plain"})
    expect(st == 200, "GET / with a text/plain Content-Type: %s %s" % (st, b))
    expect(not fx.seen, "a refused request reached the site: %s" % fx.seen)


async def t_body_unread(http, fx):
    """A refused request's body is never read: one past client_max_size gets the gate's
    answer, and a 413 would mean it was read."""
    big = b"x" * (2 * 1024 * 1024)
    async with http.post(harness.API + "/v2/scrape", data=big, headers={"Content-Type": "text/plain"}) as r:
        refused(r.status, await r.json(content_type=None), 415, "CONTENT_TYPE_REFUSED")
    async with http.post(harness.API + "/v2/scrape", data=big, headers={**JSON, "Host": "evil.example"}) as r:
        refused(r.status, await r.json(content_type=None), 403, "HOST_REFUSED")
    async with http.post(harness.API + "/v2/scrape", data=big, headers=JSON) as r:
        expect(r.status == 413, "a JSON body past client_max_size answered %s, wanted 413" % r.status)


async def t_clients(http, fx):
    """Hermes's and Open WebUI's requests as each sends them: their JSON body, an
    address as Host, and no Origin."""
    for who, body, headers in (
        ("Hermes (firecrawl-py)", FIRECRAWL_PY, {**JSON, "Authorization": "Bearer x"}),
        ("Open WebUI", OPEN_WEBUI, {**JSON, "Authorization": "Bearer x"}),
        ("the MCP client", {"url": site("/article")}, {**JSON, "Accept": "application/json"}),
    ):
        st, b = await post(http, "/v2/scrape", {"url": site("/article"), **body}, headers)
        expect(st == 200 and b.get("success") is True, "%s: %s %s" % (who, st, json.dumps(b)[:500]))
        expect("Through the gate" in b["data"]["markdown"], "%s: the page did not load: %s" % (who, b))


async def t_root(http, fx):
    st, b = await get_root(http, {})
    expect(st == 200 and b.get("status") == "healthy", "GET /: %s %s" % (st, b))
    expect(isinstance(b.get("browser"), str) and b["browser"], "GET / names no browser version: %s" % b)
    # The state is set by egress.require() in main(); a test that loads the
    # service in-process never runs it, so the shape is what is checked here.
    eg = b.get("egress")
    expect(isinstance(eg, dict) and eg.get("state") in ("on", "off"), "GET / egress: %s" % b)
    expect(isinstance(b.get("pacer"), dict), "GET / pacer: %s" % b)


# -- API keys -----------------------------------------------------------------------

KEY_A = "rk-" + "5e" * 20
# 64 hex digits, the shape `openssl rand -hex 32` makes.
KEY_B = "0f" * 32
WRONG_KEY = "rk-" + "77" * 20
# A body the schema refuses: a 400 with details means the gate let the request in.
BOGUS = {"url": "http://site.test/article", "bogus": 1}
BIG = b"x" * (2 * 1024 * 1024)  # past client_max_size: a 413 would mean the body was read


def sha(key):
    return hashlib.sha256(key.encode()).hexdigest()


# Everything that must never reach a log line: each key, its hash in either case, and
# the Basic credentials one test sends.
SECRETS = [
    s
    for key in (KEY_A, KEY_B, WRONG_KEY)
    for s in (key, key.upper(), sha(key), sha(key).upper(), base64.b64encode(("x:" + key).encode()).decode())
]


@contextlib.contextmanager
def keys_set(**named):
    """gate.API_KEYS as API_KEYS of these names and keys sets it, for the with block, with the
    refusals' log windows cleared either side."""
    was = gate.API_KEYS
    gate.API_KEYS = gate.parse_keys(" ".join("%s:%s" % (n, sha(k)) for n, k in named.items()))
    gate._logged.clear()
    try:
        yield
    finally:
        gate.API_KEYS = was
        gate._logged.clear()


class EveryLine(logging.Handler):
    """Every record of every logger at every level, with its traceback, while a with block
    runs. The test's own output keeps the level it had."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))

    def __enter__(self):
        root = logging.getLogger()
        self.was = root.level
        self.others = list(root.handlers)
        for h in self.others:
            h.addFilter(self.as_before)
        root.addHandler(self)
        root.setLevel(logging.DEBUG)
        return self

    def as_before(self, record):
        return record.levelno >= self.was

    def __exit__(self, *exc):
        root = logging.getLogger()
        root.removeHandler(self)
        root.setLevel(self.was)
        for h in self.others:
            h.removeFilter(self.as_before)

    def clean(self):
        """No key and no hash in any line caught."""
        expect(self.lines, "no log line was caught at all")
        text = "\n".join(self.lines)
        found = [s[:12] for s in SECRETS if s in text]
        expect(not found, "a log line holds a key or its hash, %s: %s" % (found, text[-2000:]))


def scrape_with(auth):
    """A POST /v2/scrape's head, as bytes, with auth for its Authorization lines."""
    return (
        b"POST /v2/scrape HTTP/1.1\nHost: 127.0.0.1\nContent-Type: application/json\n"
        + auth
        + b"Content-Length: 2\nConnection: close\n\n"
    )


async def unauthorized(r, message):
    """r is the gate's 401: the API's error shape, code UNAUTHORIZED, this message and
    WWW-Authenticate: Bearer."""
    reply = await r.json(content_type=None)
    refused(r.status, reply, 401, "UNAUTHORIZED")
    expect(reply["error"] == message, "a 401 said %r, wanted %r" % (reply["error"], message))
    expect(
        r.headers.get("WWW-Authenticate") == "Bearer",
        "a 401's WWW-Authenticate is %r" % r.headers.get("WWW-Authenticate"),
    )


async def t_keys_parse(http, fx):
    """API_KEYS's entries: two parse, and each fault is refused naming the setting, without
    quoting a hash or what stands in its place."""
    h1, h2 = sha(KEY_A), sha(KEY_B)
    got = gate.parse_keys("  hermes:%s\topenwebui:%s \n" % (h1, h2.upper()))
    expect(got == {"hermes": h1, "openwebui": h2}, "two entries parsed as %s" % got)
    for text, said in (
        ("", "holds no key"),
        ("   ", "holds no key"),
        (KEY_A, "entry 1 of 1 is not name:<sha256 hex>: it has no colon"),
        ("hermes", "it has no colon"),
        ("Hermes:" + h1, "its name"),
        ("-x:" + h1, "its name"),
        ("x" * 33 + ":" + h1, "its name"),
        (":" + h1, "its name"),
        ("hermes:" + h1[:-1], "(hermes) is not name:<sha256 hex>: its hash is not 64 hex digits"),
        ("hermes:" + h1 + "0", "64 hex"),
        ("hermes:" + "g" * 64, "64 hex"),
        ("hermes:", "64 hex"),
        ("hermes:" + KEY_A, "64 hex"),
        ("hermes:act:" + h1, "second colon"),
        ("hermes:%s openwebui" % h1, "entry 2 of 2"),
        ("hermes:%s hermes:%s" % (h1, h2), "names hermes twice"),
        ("hermes:%s openwebui:%s" % (h1, h1.upper()), "gives hermes and openwebui the same key"),
    ):
        try:
            gate.parse_keys(text)
        except ValueError as exc:
            msg = str(exc)
        else:
            raise harness.Fail("API_KEYS %r was taken" % text)
        expect(msg.startswith("API_KEYS ") and said in msg, "API_KEYS %r: %r, wanted %r" % (text, msg, said))
        for secret in (h1, h2, h1.upper(), h1[:-1], "g" * 64, KEY_A):
            expect(secret not in msg, "the refusal of %r quotes %s: %s" % (text, secret[:12], msg))


async def t_keys_unset(http, fx):
    """Without API_KEYS the API takes no key, and reads no Authorization header."""
    expect(gate.API_KEYS == {}, "API_KEYS is set in the test's environment: %s" % list(gate.API_KEYS))
    for headers in ({}, {"Authorization": "Bearer " + WRONG_KEY}, {"Authorization": "Basic eDp5"}):
        st, b = await post(http, "/v2/scrape", BOGUS, {**JSON, **headers})
        expect(st == 400 and b.get("details"), "no keys, %s: %s %s" % (list(headers), st, b))
    st, b = await get_root(http, {})
    expect(st == 200, "GET / with no keys: %s %s" % (st, b))


async def t_key_refused(http, fx):
    """With API_KEYS set, each request without a key it holds is a 401 before its body is
    read, and its log line names the caller and the reason's class alone."""
    basic = base64.b64encode(("x:" + KEY_A).encode()).decode()
    before = len(fx.seen)
    with keys_set(hermes=KEY_A, openwebui=KEY_B), EveryLine() as every:
        for headers, message in (
            ({}, gate.KEY_REQUIRED),
            ({"Authorization": "Bearer " + WRONG_KEY}, gate.KEY_WRONG),
            ({"Authorization": "Bearer " + KEY_A.upper()}, gate.KEY_WRONG),
            ({"Authorization": "Bearer " + KEY_A[:-1]}, gate.KEY_WRONG),
            ({"Authorization": "Bearer " + sha(KEY_A)}, gate.KEY_WRONG),
            ({"Authorization": "Basic " + basic}, gate.KEY_REQUIRED),
            ({"Authorization": "Token " + KEY_A}, gate.KEY_REQUIRED),
            ({"Authorization": KEY_A}, gate.KEY_REQUIRED),
            ({"Authorization": "Bearer"}, gate.KEY_REQUIRED),
            ({"Authorization": "Bearer    "}, gate.KEY_REQUIRED),
            ({"Authorization": ""}, gate.KEY_REQUIRED),
        ):
            async with http.post(harness.API + "/v2/scrape", data=BIG, headers={**JSON, **headers}) as r:
                await unauthorized(r, message)
        # Every path but GET / asks for the key, a path the API does not answer included.
        for method, path in (
            ("GET", "/v2/crawl/abc"),
            ("POST", "/v2/search"),
            ("POST", "/v2/map"),
            ("POST", "/v2/crawl"),
            ("POST", "/v1/scrape"),
            ("POST", "/"),
            ("OPTIONS", "/v2/scrape"),
            ("GET", "/favicon.ico"),
        ):
            data = json.dumps(BOGUS) if method == "POST" else None
            async with http.request(method, harness.API + path, data=data, headers=JSON) as r:
                await unauthorized(r, gate.KEY_REQUIRED)
        # A key whose bytes are not UTF-8 is a refusal too, and never a 500.
        st, b = await raw(scrape_with(b"Authorization: Bearer \xff\xfe" + KEY_A.encode() + b"\n"), b"{}")
        refused(st, b, 401, "UNAUTHORIZED")
        # A control byte is refused by aiohttp's parser, before the gate. Its error quotes
        # the line it failed on, which must not reach the log.
        st, b = await raw(scrape_with(b"Authorization: Bearer " + KEY_A.encode() + b"\x01\n"), b"{}")
        expect(st == 400, "a key with a control byte: %s %s" % (st, b))
        two = ("Authorization: Bearer %s\n" % KEY_A).encode() * 2
        st, b = await raw(scrape_with(two), b"{}")
        refused(st, b, 401, "UNAUTHORIZED")
    every.clean()
    parser = [line for line in every.lines if "Error handling request" in line]
    said = "from 127.0.0.1: BadHttpMessage 400 Invalid header value char"
    expect(len(parser) == 1 and parser[0].endswith(said), "the parser's refusal logged %s" % parser)
    lines = [line for line in every.lines if "401 UNAUTHORIZED" in line]
    for why in (
        "no Authorization header",
        "an unknown key",
        "not a Bearer key",
        "an empty key",
        "more than one Authorization header",
    ):
        mine = [line for line in lines if "[%s]" % why in line]
        expect(len(mine) == 1, "the 401s for %s wrote %d lines, wanted 1: %s" % (why, len(mine), lines))
        expect("api refused" in mine[0] and "from 127.0.0.1" in mine[0], "the log line: %s" % mine[0])
    expect(len(fx.seen) == before, "a refused request reached the site: %s" % fx.seen[before:])


async def t_key_taken(http, fx):
    """With API_KEYS set, each key it holds gets through, in any case of Bearer."""
    with keys_set(hermes=KEY_A, openwebui=KEY_B), EveryLine() as every:
        for value in ("Bearer " + KEY_A, "bearer " + KEY_A, "BEARER " + KEY_B, "Bearer   " + KEY_B):
            st, b = await post(http, "/v2/scrape", BOGUS, {**JSON, "Authorization": value})
            expect(st == 400 and b.get("details"), "%s...: %s %s" % (value[:9], st, b))
        key = {"Authorization": "Bearer " + KEY_B}
        async with http.get(harness.API + "/v2/crawl/abc", headers=key) as r:
            expect(r.status == 404, "GET /v2/crawl/abc with a key: %s" % r.status)
        st, b = await post(http, "/v1/scrape", BOGUS, {**JSON, **key})
        expect(st == 404, "a path the API does not answer, with a key: %s %s" % (st, b))
        st, b = await post(http, "/", BOGUS, {**JSON, **key})
        expect(st == 405, "POST / with a key: %s %s" % (st, b))
        st, b = await post(http, "/v2/scrape", {"url": site("/article")}, {**JSON, **key})
        expect(st == 200 and b.get("success") is True, "a scrape with a key: %s %s" % (st, str(b)[:200]))
        expect("Through the gate" in b["data"]["markdown"], "the page did not load: %s" % b)
        # The gate's other refusals still hold for a caller with a key.
        st, b = await post(http, "/v2/scrape", BOGUS, {**JSON, **key, "Origin": "https://evil.example"})
        refused(st, b, 403, "ORIGIN_REFUSED")
    every.clean()


async def t_key_root_open(http, fx):
    """With API_KEYS set, GET / and HEAD / take no key, whatever Authorization says. The
    gate's other checks still hold there."""
    with keys_set(hermes=KEY_A), EveryLine() as every:
        for headers in ({}, {"Authorization": "Bearer " + WRONG_KEY}, {"Authorization": "Basic eDp5"}):
            st, b = await get_root(http, headers)
            expect(st == 200 and b.get("status") == "healthy", "GET / %s: %s %s" % (list(headers), st, b))
        async with http.head(harness.API + "/") as r:
            expect(r.status == 200, "HEAD / with keys set: %s" % r.status)
        st, b = await get_root(http, {"Origin": "https://evil.example"})
        refused(st, b, 403, "ORIGIN_REFUSED")
        st, b = await get_root(http, {"Host": "evil.example"})
        refused(st, b, 403, "HOST_REFUSED")
    every.clean()


# What GET / tells a caller without a key it holds, with API_KEYS set.
OPEN_ROOT = {"service", "version", "status", "limits", "search"}


async def t_key_root_fields(http, fx):
    """With API_KEYS set, GET / gives a request without a key it holds the service, its
    version, status, limits and search alone, and logs no refusal for it. A key it holds
    gets every field, as a caller does without API_KEYS."""
    st, b = await get_root(http, {})
    expect(st == 200 and set(b) > OPEN_ROOT, "GET / with no keys: %s %s" % (st, b))
    full = set(b)
    with keys_set(hermes=KEY_A, openwebui=KEY_B), EveryLine() as every:
        for headers in ({}, {"Authorization": "Bearer " + WRONG_KEY}, {"Authorization": "Basic eDp5"}):
            st, b = await get_root(http, headers)
            expect(st == 200 and set(b) == OPEN_ROOT, "GET / %s: %s %s" % (list(headers), st, b))
            expect(
                b["service"] == "rynocrawl" and b["status"] == "healthy" and b["limits"].get("queueS"),
                "GET / %s: %s" % (list(headers), b),
            )
        for key in (KEY_A, KEY_B):
            st, b = await get_root(http, {"Authorization": "Bearer " + key})
            expect(st == 200 and set(b) == full, "GET / with a key: %s %s" % (st, b))
            expect(isinstance(b.get("pacer"), dict) and b.get("browser"), "GET / with a key: %s" % b)
    refusals = [line for line in every.lines if " refused " in line]
    expect(not refusals, "GET / without a key logged a refusal: %s" % refusals)


async def t_expect(http, fx):
    """aiohttp answers Expect before the gate. With API_KEYS set, an Expect value it does
    not know is a 417 in plain text, with no WWW-Authenticate and no log line, with a key
    or without. 100-continue gets 100 Continue, then the gate's 401."""
    with keys_set(hermes=KEY_A), EveryLine() as every:
        for auth in (b"", ("Authorization: Bearer %s\n" % KEY_A).encode()):
            reply = await exchange(scrape_with(auth + b"Expect: bogus\n"), b"{}")
            head, _, _ = reply.partition(b"\r\n\r\n")
            lines = head.lower().split(b"\r\n")
            expect(lines[0].startswith(b"http/1.1 417 "), "Expect: bogus answered %r" % reply[:300])
            expect(
                b"content-type: text/plain; charset=utf-8" in lines
                and not [line for line in lines if line.startswith(b"www-authenticate:")],
                "the 417's head: %r" % head,
            )
        refusals = [line for line in every.lines if " refused " in line]
        expect(not refusals, "a 417 logged a refusal: %s" % refusals)
        reply = await exchange(scrape_with(b"Expect: 100-continue\n"), b"{}")
        first, _, rest = reply.partition(b"\r\n\r\n")
        expect(first == b"HTTP/1.1 100 Continue", "Expect: 100-continue answered %r" % reply[:300])
        status, _, rest = rest.partition(b"\r\n")
        expect(status.startswith(b"HTTP/1.1 401 "), "after 100 Continue: %r" % reply[:300])
        heads = rest.partition(b"\r\n\r\n")[0].split(b"\r\n")
        expect(b"WWW-Authenticate: Bearer" in heads, "the 401 after 100 Continue: %r" % rest)
    lines = [line for line in every.lines if "401 UNAUTHORIZED" in line]
    expect(len(lines) == 1, "the 401 after 100 Continue logged %s" % lines)
    every.clean()


async def t_path_logged(http, fx):
    """A path with an encoded line break, carriage return or escape writes one refusal
    line, with the path as it was sent, so a caller cannot forge a second line or
    rewrite one on a terminal. Without a key, with one, and refused by the gate or
    by the route."""
    key = ("Authorization: Bearer %s\n" % KEY_A).encode()
    with keys_set(hermes=KEY_A), EveryLine() as every:
        for method, path, auth, extra, status, sent in (
            ("GET", "/v2/x%0A2026-12-20%2012:00:00,000%20WARNING%20forged", b"", b"", 401, "%0A"),
            ("GET", "/v2/y%0D%1B%5B2Kgone", b"", b"", 401, "%0D%1B"),
            ("GET", "/v2/nope%0Aforged", key, b"", 404, "%0A"),
            ("PUT", "/v2/crawl/a%0Aforged", key, b"Content-Length: 0\n", 405, "%0A"),
            ("GET", "/v2/z%0Aforged", key, b"Origin: https://evil.example\n", 403, "%0A"),
        ):
            gate._logged.clear()
            before = len(every.lines)
            head = ("%s %s HTTP/1.1\nHost: 127.0.0.1\n" % (method, path)).encode()
            st, b = await raw(head + auth + extra + b"Connection: close\n\n")
            expect(st == status, "%s %s: %s %s" % (method, path, st, b))
            if status in (404, 405):
                said = "%s %s: this service answers" % (method, path)
                expect(b["error"].startswith(said), "%s %s answered %r" % (method, path, b["error"]))
            caught = every.lines[before:]
            mine = [line for line in caught if line.startswith("api refused %s " % method)]
            expect(
                len(mine) == 1,
                "%s %s wrote %d refusal lines, wanted 1: %s" % (method, path, len(mine), caught),
            )
            expect(
                mine[0].startswith("api refused %s %s from 127.0.0.1: %d" % (method, path, status)),
                "%s %s logged %r" % (method, path, mine[0]),
            )
            expect(sent in mine[0], "%s %s: the line lacks %s: %r" % (method, path, sent, mine[0]))
            for line in caught:
                expect(
                    not any(c in line for c in "\n\r\x1b"),
                    "%s %s logged a control byte: %r" % (method, path, line),
                )
        # An absolute-form request line: the line holds its path alone, with no
        # password and no query.
        gate._logged.clear()
        before = len(every.lines)
        st, b = await raw(
            "GET http://user:s3cret@127.0.0.1/v2/a%0Ab?k=s3cret HTTP/1.1\nHost: 127.0.0.1\n"
            "Connection: close\n\n"
        )
        refused(st, b, 401, "UNAUTHORIZED")
        caught = every.lines[before:]
        mine = [line for line in caught if line.startswith("api refused GET ")]
        expect(
            len(mine) == 1 and mine[0].startswith("api refused GET /v2/a%0Ab from 127.0.0.1: 401"),
            "an absolute-form request line logged %s" % caught,
        )
        expect(not [line for line in caught if "s3cret" in line], "a line holds the password: %s" % caught)
    every.clean()


async def run_child(args, env, timeout=30):
    """(exit status, stdout, stderr) of python -I args, with env as its whole environment."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(), err.decode()


ENTRY = os.environ.get("SERVICE_FILE", "/app/service.py")


def without_ports():
    return {k: v for k, v in os.environ.items() if k not in ("API_PORT", "SESSION_PORT")}


async def t_health(http, fx):
    """--health as a container health check runs it: python -I service.py --health."""
    env = without_ports()
    rc, out, err = await run_child([ENTRY, "--health"], {**env, "API_PORT": str(port())})
    expect(rc == 0 and not out and not err, "--health on a live API: %s %r %r" % (rc, out, err))
    free = harness.spare_port()
    rc, out, err = await run_child([ENTRY, "--health"], {**env, "API_PORT": str(free)})
    expect(rc == 1 and not out and str(free) in err, "--health on a closed port: %s %r %r" % (rc, out, err))
    rc, out, err = await run_child([ENTRY, "--health"], env)
    expect(rc == 1 and "API_PORT" in err, "--health with no API_PORT: %s %r %r" % (rc, out, err))


async def serve_entry(env, while_up=None):
    """Start the service as the image does, wait for --health to pass, await while_up(),
    then stop it with SIGTERM: its log. A service that exits first, never answers, or
    stops other than cleanly fails the test, with its log."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", ENTRY, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        healthy = False
        for _ in range(90):
            if proc.returncode is not None:
                break
            rc, _out, _err = await run_child([ENTRY, "--health"], env)
            if rc == 0:
                healthy = True
                break
            await asyncio.sleep(1)
        if healthy and while_up is not None:
            await while_up()
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
        out_b, _ = await asyncio.wait_for(proc.communicate(), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    log = out_b.decode()
    expect(
        healthy, "the service never answered --health, and exited %s:\n%s" % (proc.returncode, log[-2000:])
    )
    expect(proc.returncode == 0, "SIGTERM: exit %s, wanted 0:\n%s" % (proc.returncode, log[-2000:]))
    return log


async def t_entry(http, fx):
    """The service as the image starts it: both sites up, healthy, and a clean stop on SIGTERM.
    With neither port set it exits naming both."""
    env = without_ports()
    rc, out, err = await run_child([ENTRY], env)
    expect(
        rc == 1 and "API_PORT" in err and "SESSION_PORT" in err,
        "no port set: %s %r %r" % (rc, out, err),
    )
    api_port, session_port = harness.spare_port(), harness.spare_port()
    env.update(
        API_PORT=str(api_port),
        SESSION_PORT=str(session_port),
        SEARXNG_URL="http://127.0.0.1:9",
        EXTRACT_URL="http://127.0.0.1:9/v1/",
        EXTRACT_MODEL="qwen3 8b",
        DATA_DIR="/tmp/gate-entry",
        WATCHDOG_S="30",
    )
    log = await serve_entry(env)
    for want in (
        "session API on :%d" % session_port,
        "API (Firecrawl's",
        "on :%d" % api_port,
        "search through http://127.0.0.1:9",
        "API requires no key: API_KEYS is not set",
        "json and summary formats through http://127.0.0.1:9, model qwen3/8b\n",
        "stopping",
    ):
        expect(want in log, "the service's log lacks %r:\n%s" % (want, log[-2000:]))


async def t_entry_no_search(http, fx):
    """The API with no SEARXNG_URL and no EXTRACT_URL: it starts, its GET / says search is
    off, and its start lines say both are off."""
    api_port = harness.spare_port()
    env = {k: v for k, v in without_ports().items() if k != "SEARXNG_URL"}
    env.update(API_PORT=str(api_port), DATA_DIR="/tmp/gate-entry-no-search", WATCHDOG_S="30")
    seen = {}

    async def ask():
        async with http.get("http://127.0.0.1:%d/" % api_port) as r:
            seen["root"] = r.status, await r.json(content_type=None)

    log = await serve_entry(env, ask)
    status, body = seen["root"]
    expect(status == 200 and body.get("search") is False, "GET / with no SEARXNG_URL: %s %s" % (status, body))
    for want in (
        "API (Firecrawl's",
        "on :%d" % api_port,
        "search is off: SEARXNG_URL is not set",
        "json and summary formats are off: EXTRACT_URL is not set",
    ):
        expect(want in log, "the service's log lacks %r:\n%s" % (want, log[-2000:]))


async def t_entry_keys(http, fx):
    """The service as the image starts it, with API_KEYS: its start line names the keys and
    no hash, --health passes on GET /, which takes no key, and /v2 takes a key it holds."""
    api_port = harness.spare_port()
    env = without_ports()
    env.update(
        API_PORT=str(api_port),
        DATA_DIR="/tmp/gate-entry-keys",
        WATCHDOG_S="30",
        API_KEYS="hermes:%s openwebui:%s" % (sha(KEY_A), sha(KEY_B)),
    )
    seen = {}

    async def ask():
        url = "http://127.0.0.1:%d/v2/scrape" % api_port
        for name, headers in (
            ("none", JSON),
            ("wrong", {**JSON, "Authorization": "Bearer " + WRONG_KEY}),
            ("key", {**JSON, "Authorization": "Bearer " + KEY_B}),
        ):
            async with http.post(url, data=json.dumps(BOGUS), headers=headers) as r:
                seen[name] = r.status, r.headers.get("WWW-Authenticate")

    log = await serve_entry(env, ask)
    expect(seen["none"] == (401, "Bearer"), "no key: %s" % (seen["none"],))
    expect(seen["wrong"] == (401, "Bearer"), "a wrong key: %s" % (seen["wrong"],))
    expect(seen["key"][0] == 400, "a key it holds: %s" % (seen["key"],))
    for want in (
        "API requires a key: 2 set, for hermes, openwebui",
        "401 UNAUTHORIZED: %s [no Authorization header]" % gate.KEY_REQUIRED,
        "401 UNAUTHORIZED: %s [an unknown key]" % gate.KEY_WRONG,
    ):
        expect(want in log, "the service's log lacks %r:\n%s" % (want, log[-2000:]))
    found = [s for s in SECRETS if s in log]
    expect(not found, "the service's log holds a key or its hash, %s:\n%s" % (found[:1], log[-2000:]))


async def t_entry_bad_keys(http, fx):
    """A malformed API_KEYS, or an empty one, stops the service at start, naming the setting
    and quoting no hash."""
    h = sha(KEY_A)
    env = without_ports()
    env.update(API_PORT=str(harness.spare_port()), DATA_DIR="/tmp/gate-entry-bad-keys", WATCHDOG_S="30")
    for value, said in (
        ("hermes:%s openwebui" % h, "entry 2 of 2 is not name:<sha256 hex>: it has no colon"),
        ("hermes:" + h[:-2], "(hermes) is not name:<sha256 hex>: its hash is not 64 hex digits"),
        ("hermes:" + "z" * 64, "its hash is not 64 hex digits"),
        ("hermes:%s hermes:%s" % (h, sha(KEY_B)), "names hermes twice"),
        ("", "holds no key"),
        ("  ", "holds no key"),
    ):
        rc, out, err = await run_child([ENTRY], {**env, "API_KEYS": value})
        expect(
            rc == 1 and "API_KEYS" in err and said in err,
            "API_KEYS=%r: exit %s, wanted 1 naming it: %r %r" % (value[:20], rc, out, err[-500:]),
        )
        expect(h[:-2] not in out + err and "z" * 64 not in out + err, "the refusal quotes a hash: %r" % err)


async def t_watchdog(http, fx):
    """The watchdog in a child: a 5 s block under WATCHDOG_S=2 ends it with 70 before
    the block does; an idle loop and WATCHDOG_S=0 do not."""
    me = os.path.abspath(__file__)
    rc, out, err = await run_child([me, "--stall", "block"], {**os.environ, "WATCHDOG_S": "2"})
    expect(rc == 70, "a 5 s block under WATCHDOG_S=2 exited %s, wanted 70: %r %r" % (rc, out, err))
    expect("started" in out and "unblocked" not in out, "the block ran to its end: %r" % out)
    expect(
        "event loop has not run" in out and "gate_test.py:" in out and "in block_for" in out,
        "the watchdog's line does not name the stall: %r" % out,
    )
    rc, out, err = await run_child([me, "--stall", "idle"], {**os.environ, "WATCHDOG_S": "2"})
    expect(rc == 0 and "unblocked" in out, "an idle loop under WATCHDOG_S=2 ended: %s %r %r" % (rc, out, err))
    rc, out, err = await run_child([me, "--stall", "short"], {**os.environ, "WATCHDOG_S": "0"})
    expect(
        rc == 0 and "unblocked" in out and "watchdog off" in out,
        "a 3 s block with WATCHDOG_S=0 was killed: %s %r %r" % (rc, out, err),
    )


async def main():
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("Host values", t_host_values),
        ("Host over HTTP", t_host),
        ("Origin", t_origin),
        ("Content-Type", t_content_type),
        ("the body is never read", t_body_unread),
        ("Hermes, Open WebUI and the MCP client get through", t_clients),
        ("GET /", t_root),
        ("API_KEYS entries", t_keys_parse),
        ("no API_KEYS: no key asked for", t_keys_unset),
        ("API_KEYS: a request without a key it holds is a 401", t_key_refused),
        ("API_KEYS: each key it holds gets through", t_key_taken),
        ("API_KEYS: GET / takes no key", t_key_root_open),
        ("API_KEYS: GET / without a key gives health and limits alone", t_key_root_fields),
        ("API_KEYS: Expect is answered before the gate", t_expect),
        ("a path's line break or escape stays encoded in the log", t_path_logged),
        ("--health", t_health),
        ("the watchdog", t_watchdog),
        ("the entry point", t_entry),
        ("the entry point with no SEARXNG_URL", t_entry_no_search),
        ("the entry point with API_KEYS", t_entry_keys),
        ("the entry point refuses a bad API_KEYS", t_entry_bad_keys),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
