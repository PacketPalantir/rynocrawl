"""Tests for the API's gate, GET /, --health, the entry point and the watchdog, run inside
the image against servers on 127.0.0.1.

Never against a real site: tests/harness.py says how the tests are kept off real
sites, and tests/run.sh runs this file. The watchdog runs in a child process of
this file (--stall), so its exit ends only the child.
"""

import ast
import asyncio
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


async def raw(text, body=b""):
    """Send one request exactly as written, and return (status, the reply's JSON or its text)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port())
    writer.write(text.replace("\n", "\r\n").encode() + body)
    await writer.drain()
    data = await reader.read()
    writer.close()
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


async def free_port():
    """A port that was free a moment ago, so nothing answers on it."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    free = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    return free


def without_ports():
    return {k: v for k, v in os.environ.items() if k not in ("API_PORT", "SESSION_PORT")}


async def t_health(http, fx):
    """--health as a container health check runs it: python -I service.py --health."""
    env = without_ports()
    rc, out, err = await run_child([ENTRY, "--health"], {**env, "API_PORT": str(port())})
    expect(rc == 0 and not out and not err, "--health on a live API: %s %r %r" % (rc, out, err))
    free = await free_port()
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
    api_port, session_port = await free_port(), await free_port()
    env.update(
        API_PORT=str(api_port),
        SESSION_PORT=str(session_port),
        SEARXNG_URL="http://127.0.0.1:9",
        DATA_DIR="/tmp/gate-entry",
        WATCHDOG_S="30",
    )
    log = await serve_entry(env)
    for want in (
        "session API on :%d" % session_port,
        "API (Firecrawl's",
        "on :%d" % api_port,
        "search through http://127.0.0.1:9",
        "stopping",
    ):
        expect(want in log, "the service's log lacks %r:\n%s" % (want, log[-2000:]))


async def t_entry_no_search(http, fx):
    """The API with no SEARXNG_URL: it starts, its GET / says search is off, and its start
    line says so."""
    api_port = await free_port()
    env = {k: v for k, v in without_ports().items() if k != "SEARXNG_URL"}
    env.update(API_PORT=str(api_port), DATA_DIR="/tmp/gate-entry-no-search", WATCHDOG_S="30")
    seen = {}

    async def ask():
        async with http.get("http://127.0.0.1:%d/" % api_port) as r:
            seen["root"] = r.status, await r.json(content_type=None)

    log = await serve_entry(env, ask)
    status, body = seen["root"]
    expect(status == 200 and body.get("search") is False, "GET / with no SEARXNG_URL: %s %s" % (status, body))
    for want in ("API (Firecrawl's", "on :%d" % api_port, "search is off: SEARXNG_URL is not set"):
        expect(want in log, "the service's log lacks %r:\n%s" % (want, log[-2000:]))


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
        ("--health", t_health),
        ("the watchdog", t_watchdog),
        ("the entry point", t_entry),
        ("the entry point with no SEARXNG_URL", t_entry_no_search),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
