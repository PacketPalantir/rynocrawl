"""Tests for the Guard itself: the deny file, the threads names resolve on, and
the byte budget of a connection.

Never against a real site. All but the last speak SOCKS5 to a Guard as the
browser does, with no browser in between. Two things stand in for the network:

  - Wired, a Guard whose every connection lands on the fixture on 127.0.0.1
    whatever address it was asked for. The tests that deny and allow public
    addresses use it under the Guard's own address check, so the check under
    test is the real one and still nothing leaves the machine.
  - A resolver of the test's own in place of socket.getaddrinfo, so no name is
    ever asked of a DNS server.

The last test loads an endless page through the API with the real browser, to
see that a connection cut at the budget is a failed load and not a hung one.
tests/harness.py says how the tests are kept off real sites, and tests/run.sh
runs this file.
"""

import asyncio
import concurrent.futures
import contextlib
import ipaddress
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness
from harness import expect

# The Guard's own address check, taken before the harness puts its own in front.
sys.path.insert(0, os.path.dirname(os.path.abspath(os.environ.get("SERVICE_FILE", "/app/service.py"))))
from rynocrawl import egress, guard

OWN_CHECK = guard.address_allowed

harness.load_service(
    {
        "DATA_DIR": "/tmp/guard-test",
        "SITE_GAP_MIN_MS": "300",
        "SITE_GAP_MAX_MS": "400",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "2000",
        "SETTLE_MS": "500",
    }
)

from rynocrawl import api, base, fetch

# Public addresses to deny and allow. None is ever connected to: see Wired.
FIRST, SECOND, THIRD = "93.184.216.34", "93.184.216.35", "93.184.216.36"
MB = 1024 * 1024
CHUNK = b"<p>" + b"endless " * 8000 + b"</p>\n"


class Site:
    """The fixture: a bare HTTP server on 127.0.0.1.

    /endless streams a page for as long as it is read, with no Content-Length
    and no chunking, so only the connection closing ends the body. Any other
    path is a small page. ended counts the endless streams whose reader went away."""

    def __init__(self):
        self.port = 0
        self.ended = 0
        self.streams = 0

    async def start(self):
        server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]

    async def serve(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            path = head.split(b" ")[1].decode()
            if not path.startswith("/endless"):
                body = b"<html><head><title>Small</title></head><body><p>a small page</p></body></html>"
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
                    b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
                )
                await writer.drain()
                return
            self.streams += 1
            kind = b"application/pdf" if path.endswith(".pdf") else b"text/html"
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: " + kind + b"\r\nConnection: close\r\n\r\n")
            writer.write(b"%PDF-1.4\n" if path.endswith(".pdf") else b"<html><body><h1>Endless</h1>\n")
            try:
                while True:
                    writer.write(CHUNK)
                    await asyncio.wait_for(writer.drain(), 60)
            except (ConnectionError, TimeoutError):
                self.ended += 1
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


class Wired(guard.Guard):
    """A Guard whose connections all land on the fixture, whatever address was asked for.

    dialled holds the addresses the Guard decided to connect to."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.dialled = []

    async def dial(self, addr, port):
        self.dialled.append(str(addr))
        return await asyncio.open_connection("127.0.0.1", harness.SITE_PORT)


@contextlib.contextmanager
def own_check():
    """The Guard's own address check, in place of the harness's, while the block runs."""
    was = guard.address_allowed
    guard.address_allowed = OWN_CHECK
    try:
        yield
    finally:
        guard.address_allowed = was


@contextlib.asynccontextmanager
async def running(kind, **kwargs):
    """A started Guard of kind, and what it refused, as (host, why) pairs."""
    refused = []
    g = kind(lambda host, why: refused.append((host, why)), **kwargs)
    await g.start()
    try:
        yield g, refused
    finally:
        await g.close()


async def socks(g, host, port=80):
    """Ask the Guard for host:port as the browser does. Returns SOCKS5's reply code
    (0 connected, 2 refused by the rules) and the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", g.port)
    writer.write(b"\x05\x01\x00")
    expect(
        await reader.readexactly(2) == b"\x05\x00", "the Guard did not take a client with no authentication"
    )
    try:
        addr = ipaddress.ip_address(host)
        target = bytes([1 if addr.version == 4 else 4]) + addr.packed
    except ValueError:
        target = bytes([3, len(host)]) + host.encode()
    writer.write(b"\x05\x01\x00" + target + port.to_bytes(2, "big"))
    reply = await asyncio.wait_for(reader.readexactly(10), 30)
    return reply[1], reader, writer


async def reaches(g, host):
    """Whether a GET through the Guard to host brings the fixture's small page."""
    code, reader, writer = await socks(g, host)
    try:
        if code != 0:
            return False
        writer.write(b"GET /small HTTP/1.1\r\nHost: site.test\r\n\r\n")
        return b"a small page" in await asyncio.wait_for(reader.read(-1), 10)
    finally:
        writer.close()


class Lines(harness.Outcomes):
    """The service's log lines while a with block runs, as (level, text)."""

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))

    def holding(self, text, level=None):
        return [line for lv, line in self.lines if text in line and level in (None, lv)]


def replace_file(path, text):
    """Write the deny file as its keeper does: another file, renamed over it."""
    tmp = path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


@contextlib.contextmanager
def deny_file(text):
    """A deny file holding text, in force as DENY_ADDRS_FILE's would be. Yields it."""
    folder = tempfile.mkdtemp(prefix="deny-")
    path = os.path.join(folder, "deny-addrs")
    replace_file(path, text)
    was = guard.deny_file
    deny = guard.deny_file = guard.DenyFile(path)
    deny.load()
    try:
        yield deny
    finally:
        guard.deny_file = was
        shutil.rmtree(folder, ignore_errors=True)


async def next_look():
    """Long enough for the next connection to look at the deny file again."""
    await asyncio.sleep(guard.DENY_CHECK_S + 0.2)


def no_address(lines):
    for _, line in lines.lines:
        for addr in (FIRST, SECOND, THIRD, "999.1.1.1"):
            expect(addr not in line, "a log line carries an address from the deny file: %s" % line)


async def t_deny_file(http, fx):
    with own_check(), Lines() as lines, deny_file("# the exit\n%s/32\n\n" % FIRST) as deny:
        path = deny.path
        async with running(Wired) as (g, refused):
            expect(not await reaches(g, FIRST), "an address in the deny file was connected to")
            expect(refused and "denied" in refused[-1][1], "the refusal was not passed on: %s" % refused)
            expect(await reaches(g, SECOND), "an address outside the deny file was refused: %s" % refused)
            # As SESSION_DENY_ADDRS is applied: to the address inside a v6 form too.
            why, _ = await guard.vet("::ffff:" + FIRST, 80)
            expect(why, "the v4-mapped form of a denied address was allowed")
            expect(guard.literal_refusal("http://%s/" % FIRST), "a URL naming a denied address was let by")

            # Replaced, as its keeper does it: the next look takes the new list.
            looks = []
            look = deny.look

            def counted():
                looks.append(1)
                return look()

            deny.look = counted
            replace_file(path, "%s  # one, with a comment after it\n%s/31\n" % (SECOND, THIRD))
            await next_look()
            answers = await asyncio.gather(*[reaches(g, SECOND) for _ in range(20)])
            expect(not any(answers), "a newly denied address was connected to: %s" % answers)
            expect(len(looks) == 1, "20 connections at once looked at the file %d times" % len(looks))
            expect(not await reaches(g, THIRD), "a network in the new file was connected to")
            expect(await reaches(g, FIRST), "an address no longer in the file was still refused")
            expect(len(looks) == 1, "the file was looked at %d times within a second" % len(looks))
            expect(g.dialled == [SECOND, FIRST], "the Guard connected to %s" % g.dialled)

            # Many times over, with connections arriving as each look ends: none
            # is checked against the list the file no longer holds.
            deny.look = look
            was, guard.DENY_CHECK_S = guard.DENY_CHECK_S, 0.05
            try:
                for turn in range(40):
                    denied = (FIRST, SECOND)[turn % 2]
                    replace_file(path, denied + "\n")
                    await asyncio.sleep(0.07)
                    answers = await asyncio.gather(*[reaches(g, denied) for _ in range(20)])
                    expect(not any(answers), "%d of 20 connections used the old list" % sum(answers))
            finally:
                guard.DENY_CHECK_S = was
        expect(
            lines.holding("changed: 2 addresses and networks, was 1", logging.INFO),
            "the change was not logged as counts: %s" % lines.lines,
        )
        no_address(lines)


async def t_deny_lifted(http, fx):
    """A scrape of an address the deny file no longer holds is let by, with no other load between."""
    with own_check(), deny_file(FIRST + "\n") as deny:
        try:
            await fetch.check_target("http://%s/" % FIRST)
        except base.ApiError as exc:
            expect(exc.status == 403, "a denied address answered %s" % exc.status)
        else:
            raise harness.Fail("a denied address was let by")
        replace_file(deny.path, SECOND + "\n")
        await next_look()
        await fetch.check_target("http://%s/" % FIRST)


async def t_deny_bad(http, fx):
    with own_check(), Lines() as lines, deny_file(FIRST + "\n") as deny:
        path = deny.path
        async with running(Wired) as (g, _):
            # A bad line: the whole file is set aside, and the list before it stays.
            replace_file(path, "%s\n999.1.1.1\n" % SECOND)
            for _ in range(2):
                await next_look()
                expect(not await reaches(g, FIRST), "a bad file dropped the last good list")
                expect(await reaches(g, SECOND), "a file with a bad line was half taken")
            said = lines.holding("line 2 is not an address", logging.WARNING)
            expect(
                len(said) == 1, "a bad line was logged %d times, wanted once: %s" % (len(said), lines.lines)
            )
            expect("last good list of 1" in said[0], "the warning does not say what stays: %s" % said)

            # Gone: the same.
            os.remove(path)
            for _ in range(2):
                await next_look()
                expect(not await reaches(g, FIRST), "a missing file dropped the last good list")
            said = lines.holding("cannot be read", logging.WARNING)
            expect(len(said) == 1, "a missing file was logged %d times, wanted once" % len(said))

            # Back and good: it is taken again.
            replace_file(path, SECOND + "\n")
            await next_look()
            expect(not await reaches(g, SECOND), "a good file after a bad one was not taken")
            expect(await reaches(g, FIRST), "the old list outlived a good file")

            # Read while it is being replaced, over and over: every read is one
            # whole file or the other, and none is trouble.
            stop = threading.Event()

            def churn():
                while not stop.is_set():
                    replace_file(path, "%s\n%s\n" % (FIRST, SECOND))
                    replace_file(path, THIRD + "\n")

            before = len(lines.holding("", logging.WARNING))
            was, guard.DENY_CHECK_S = guard.DENY_CHECK_S, 0.0
            writer = threading.Thread(target=churn)
            writer.start()
            try:
                seen = set()
                until = time.monotonic() + 1.5
                while time.monotonic() < until:
                    await deny.refresh()
                    seen.add(tuple(str(n) for n in deny.nets))
            finally:
                stop.set()
                writer.join()
                guard.DENY_CHECK_S = was
            whole = {(FIRST + "/32", SECOND + "/32"), (THIRD + "/32",), (SECOND + "/32",)}
            expect(seen <= whole and len(seen) > 1, "reads during replaces gave %d lists" % len(seen))
            expect(deny.trouble is None, "a replace read as trouble: %s" % deny.trouble)
            expect(len(lines.holding("", logging.WARNING)) == before, "a replace was logged as trouble")
        no_address(lines)


async def start_with(deny_path):
    """Start the service's entry far enough to read its settings: (exit status, what it said)."""
    data = tempfile.mkdtemp(prefix="guard-start-")
    env = {**os.environ, "DATA_DIR": data}
    env.pop("DENY_ADDRS_FILE", None)
    if deny_path is not None:
        env["DENY_ADDRS_FILE"] = deny_path
    entry = os.environ.get("SERVICE_FILE", "/app/service.py")
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            entry,
            "--tls-pin",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 180)
    finally:
        shutil.rmtree(data, ignore_errors=True)
    return proc.returncode, out.decode("utf-8", "replace")


async def t_deny_start(http, fx):
    folder = tempfile.mkdtemp(prefix="deny-start-")
    try:
        # --tls-pin with no key yet gets as far as main() and stops there.
        past_settings = "There is no session key"
        missing = os.path.join(folder, "not-there")
        status, said = await start_with(missing)
        expect(status not in (0, None), "the service started with a deny file that is missing")
        expect(
            "DENY_ADDRS_FILE" in said and missing in said and past_settings not in said,
            "a missing deny file is not named: %s" % said[-400:],
        )
        expect("Traceback" not in said, "a missing deny file is a traceback: %s" % said[-400:])

        bad = os.path.join(folder, "bad")
        replace_file(bad, "%s\n# fine\n999.1.1.1\n" % FIRST)
        status, said = await start_with(bad)
        expect(status not in (0, None), "the service started with a deny file that has a bad line")
        expect(
            "DENY_ADDRS_FILE" in said and bad in said and "line 3" in said,
            "the bad line is not named: %s" % said,
        )
        expect(
            "999.1.1.1" not in said and FIRST not in said, "the exit message carries an address: %s" % said
        )

        good = os.path.join(folder, "good")
        replace_file(good, "# nothing yet\n")
        status, said = await start_with(good)
        expect(past_settings in said, "a good, empty deny file stopped the start: %s" % said[-400:])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class Resolver:
    """In place of socket.getaddrinfo while a with block runs: each name answers
    after its wait, with the next of its answers (the last one from then on)."""

    def __init__(self, wait=0.0, **answers):
        self.wait = wait
        self.answers = answers
        self.asked = {}
        self.threads = set()
        self.running = 0
        self.most = 0
        self.lock = threading.Lock()

    def __call__(self, host, port, *args, **kwargs):
        with self.lock:
            turn = self.asked[host] = self.asked.get(host, 0) + 1
            self.threads.add(threading.current_thread().name)
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            if host.startswith("slow"):
                time.sleep(self.wait)
            answers = self.answers.get(host.split(".")[0], [[FIRST]])
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port))
                for addr in answers[min(turn, len(answers)) - 1]
            ]
        finally:
            with self.lock:
                self.running -= 1

    def __enter__(self):
        self.was = socket.getaddrinfo
        socket.getaddrinfo = self
        return self

    def __exit__(self, *exc):
        socket.getaddrinfo = self.was


async def t_resolver(http, fx):
    with own_check():
        # More slow names than the loop's default pool has threads. The pool
        # must stay free for the work that belongs on it.
        with Resolver(wait=0.4) as names:
            turns = asyncio.Semaphore(guard.GUARD_LOOKUPS)
            lookups = [asyncio.create_task(guard.vet("slow%d.test" % i, 80, turns=turns)) for i in range(60)]
            await asyncio.sleep(0.1)
            started = time.monotonic()
            await asyncio.to_thread(sum, [1])
            waited = time.monotonic() - started
            await asyncio.sleep(0.5)
            for task in lookups:
                task.cancel()
            await asyncio.gather(*lookups, return_exceptions=True)
            expect(waited < 0.2, "the default pool waited %.2fs behind 60 slow lookups" % waited)
            expect(names.most <= 2, "%d lookups ran at once, wanted 2 at most" % names.most)
            expect(
                all(name.startswith("guard-dns") for name in names.threads),
                "lookups ran on %s" % sorted(names.threads),
            )
            await asyncio.sleep(0.5)  # the two under way end by themselves

        # One Guard's slow names do not hold up another Guard's.
        with Resolver(wait=1.5) as names:
            async with running(Wired) as (clogged, _), running(Wired) as (other, _):
                held = [asyncio.create_task(socks(clogged, "slow%d.test" % i)) for i in range(6)]
                await asyncio.sleep(0.1)
                started = time.monotonic()
                expect(await reaches(other, "quick.test"), "a name that resolves at once was not reached")
                waited = time.monotonic() - started
                for task in held:
                    task.cancel()
                await asyncio.gather(*held, return_exceptions=True)
                expect(waited < 1.0, "one Guard's lookup waited %.2fs behind another's" % waited)
                expect(names.most <= 3, "%d lookups ran at once, wanted 2 and the quick one" % names.most)

        # Resolved once, and connected to the address that was checked: a name
        # that answers with a private address the second time gets nowhere.
        with Resolver(rebind=[[FIRST], ["127.0.0.1"]], mixed=[[SECOND, "10.1.2.3"]]) as names:
            async with running(Wired) as (g, refused):
                expect(await reaches(g, "rebind.test"), "a name with a public address was not reached")
                expect(names.asked.get("rebind.test") == 1, "the name was resolved %s times" % names.asked)
                expect(
                    g.dialled == [FIRST], "the Guard connected to %s, not the address it checked" % g.dialled
                )
                # Every answer is checked: one private address among them refuses the name.
                expect(not await reaches(g, "mixed.test"), "a name with a private address among its answers")
                expect(g.dialled == [FIRST] and len(refused) == 1, "connected to %s" % g.dialled)


async def t_guards_capped(http, fx):
    """Loads whose names never answer hold at most RESOLVER_THREADS lookup threads between
    them, after their Guards have closed too, and a name waiting then is resolved
    once one of them ends."""
    was = guard.RESOLVER
    guard.RESOLVER = concurrent.futures.ThreadPoolExecutor(3, thread_name_prefix="guard-dns")
    try:
        with own_check(), Resolver(wait=2.0) as names:
            for load in range(4):
                async with running(Wired) as (g, _):
                    asks = [asyncio.create_task(socks(g, "slow%d-%d.test" % (load, i))) for i in range(3)]
                    until = time.monotonic() + 1
                    while names.running < min(2 * load + 2, 3) and time.monotonic() < until:
                        await asyncio.sleep(0.01)
                    for task in asks:
                        task.cancel()
                    await asyncio.gather(*asks, return_exceptions=True)
            expect(names.running == 3, "%d lookups outlive their Guards, wanted 3" % names.running)
            async with running(Wired) as (g, _):
                expect(await reaches(g, "quick.test"), "a name was not resolved once a thread was free")
            expect(names.most == 3, "%d lookups ran at once, wanted 3 at most" % names.most)
            # The closed Guards' queued names were dropped, never asked for.
            expect(len(names.asked) == 4, "names asked for: %s" % sorted(names.asked))
    finally:
        guard.RESOLVER.shutdown(wait=False)
        guard.RESOLVER = was


async def t_check_capped(http, fx):
    """Checks whose names never answer hold at most CHECK_LOOKUPS lookup threads, after
    the checks have given up too: a place comes back when its lookup ends."""
    was = fetch.check_lookups
    fetch.check_lookups = asyncio.Semaphore(3)
    try:
        with own_check(), Resolver(wait=2.0) as names:
            checks = [asyncio.create_task(fetch.check_target("http://slow%d.test/" % i)) for i in range(8)]
            await asyncio.sleep(0.3)
            for task in checks:
                task.cancel()
            await asyncio.gather(*checks, return_exceptions=True)
            # Their lookups go on, and the next checks wait for them.
            more = [asyncio.create_task(fetch.check_target("http://slow%d.test/" % i)) for i in range(8, 12)]
            await asyncio.sleep(0.3)
            expect(names.running <= 3, "%d lookups run, wanted 3 at most" % names.running)
            for task in more:
                task.cancel()
            await asyncio.gather(*more, return_exceptions=True)
            await asyncio.sleep(2.5)  # the three under way end by themselves
            expect(names.most <= 3, "%d lookups ran at once, wanted 3 at most" % names.most)
            for _ in range(3):
                await asyncio.wait_for(fetch.check_lookups.acquire(), 1)
            for _ in range(3):
                fetch.check_lookups.release()
    finally:
        fetch.check_lookups = was


async def t_check_alone(http, fx):
    # Six callers' names resolve slowly, more than the shared pool's two threads.
    # Each check has its own thread, so a name that resolves at once waits for none.
    with own_check(), Resolver(wait=1.5) as names:
        held = [asyncio.create_task(fetch.check_target("http://slow%d.test/" % i)) for i in range(6)]
        try:
            await asyncio.sleep(0.1)
            started = time.monotonic()
            why = await fetch.check_target("http://quick.test/")
            waited = time.monotonic() - started
            expect(why is None, "a name with a public address was refused: %s" % why)
            expect(waited < 1.0, "a check waited %.2fs behind other callers' slow lookups" % waited)
            expect(await asyncio.gather(*held) == [None] * 6, "a slow check failed")
        finally:
            # A check still waiting when the test fails would meet the harness's address check.
            for task in held:
                task.cancel()
            await asyncio.gather(*held, return_exceptions=True)
        expect(
            all(name.startswith("check-dns") for name in names.threads),
            "checks resolved on %s" % sorted(names.threads),
        )


async def drink(g, most):
    """GET /endless through the Guard. Returns the bytes that came and how it ended:
    "reset", "closed" for an orderly end, or "running" once more than most have come."""
    code, reader, writer = await socks(g, "127.0.0.1", harness.SITE_PORT)
    expect(code == 0, "the Guard did not connect to the fixture (SOCKS5 reply %d)" % code)
    writer.write(b"GET /endless HTTP/1.1\r\nHost: site.test\r\n\r\n")
    came = 0
    try:
        while came <= most:
            data = await asyncio.wait_for(reader.read(65536), 20)
            if not data:
                return came, "closed"
            came += len(data)
        return came, "running"
    except ConnectionResetError:
        return came, "reset"
    finally:
        writer.close()


async def t_endless(http, fx):
    # The harness lets the fixture's own port through, so this is the Guard's own dial().
    async with running(guard.Guard) as (g, refused):
        g.max_bytes = 2 * MB
        was = fx.ended
        came, ended = await drink(g, 6 * MB)
        expect(ended == "reset", "an endless body %s after %d bytes, wanted a reset" % (ended, came))
        expect(came <= 2 * MB, "%d bytes came through a budget of %d" % (came, 2 * MB))
        expect(
            len(refused) == 1 and "more than 2 MB" in refused[0][1],
            "the cut was not passed to on_refuse: %s" % refused,
        )
        for _ in range(50):
            if fx.ended > was:
                break
            await asyncio.sleep(0.1)
        expect(fx.ended > was, "the site's side of a cut connection was left open")
        expect(not g.tasks, "a cut connection left %d of the Guard's tasks running" % len(g.tasks))
        expect(await reaches(g, "127.0.0.1") is False, "port 80 on 127.0.0.1 was let through")

    # 0 is no budget.
    async with running(guard.Guard) as (g, refused):
        g.max_bytes = 0
        came, ended = await drink(g, 6 * MB)
        expect(ended == "running" and not refused, "with no budget the body %s: %s" % (ended, refused))
    expect(
        guard.Guard(print).max_bytes == guard.LOAD_MAX_BYTES == 200 * MB,
        "the budget is not 200 MB by default",
    )


async def t_endless_browser(http, fx):
    was, guard.LOAD_MAX_BYTES = guard.LOAD_MAX_BYTES, 2 * MB
    try:
        for path in ("/endless", "/endless.pdf"):
            streams, ended = fx.streams, fx.ended
            started = time.monotonic()
            async with http.post(
                harness.API + "/v2/scrape", json={"url": harness.site(path), "timeout": 20000}
            ) as r:
                status, body = r.status, await r.json(content_type=None)
            took = time.monotonic() - started
            said = str(body)
            expect(fx.streams > streams, "the browser never asked for %s" % path)
            expect(
                body.get("success") is False and "sent more than 2 MB" in said,
                "%s past the budget answered %s: %s" % (path, status, said[:400]),
            )
            expect(took < 12, "%s past the budget took %.1fs to fail" % (path, took))
            expect(fx.ended > ended, "the site was still being read after %s failed" % path)
            await asyncio.sleep(0.5)  # the site's gap between loads
    finally:
        guard.LOAD_MAX_BYTES = was


async def t_deny_parsers_agree(http, fx):
    """The entrypoint's copy of the deny rules (egress.deny_networks) reads a file
    as the Guard does: the same networks, the same refusals, and a bad line named
    by its number alone."""
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "deny-addrs")
    good = [
        b"198.51.100.7/32\n203.0.113.0/24\n",
        b"# the exit\n198.51.100.7\n\n2001:db8::/32  # a network\n",
        b"",
    ]
    bad = [
        b"198.51.100.7 203.0.113.9\n",
        b"not-an-address\n",
        b"198.51.100.7\n10.0.0.0/33\n",
        b"1" * (1024 * 1024 + 1),
    ]
    for data in good:
        with open(path, "wb") as f:
            f.write(data)
        theirs = egress.deny_networks({"DENY_ADDRS_FILE": path})
        expect(tuple(theirs) == guard.parse_deny(data), "the two parsers differ on %r" % data[:40])
    for data in bad:
        with open(path, "wb") as f:
            f.write(data)
        try:
            guard.parse_deny(data)
            guard_ok = True
        except guard.DenyFileProblem:
            guard_ok = False
        try:
            egress.deny_networks({"DENY_ADDRS_FILE": path})
            egress_ok, said = True, ""
        except egress.RulesError as exc:
            egress_ok, said = False, str(exc)
        expect(not guard_ok and not egress_ok, "a bad file passed one parser: %r" % data[:40])
        quoted = "203.0.113.9" in said or "not-an-address" in said
        expect(not quoted, "the refusal quotes the entry: %s" % said)


async def main():
    fx = Site()
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("the deny file, replaced while the Guard runs", t_deny_file),
        ("an address taken out of the deny file", t_deny_lifted),
        ("a bad line, a missing file, and a read during a replace", t_deny_bad),
        ("a deny file that is missing or bad at start", t_deny_start),
        ("names resolve on threads kept for lookups, once", t_resolver),
        ("loads whose names never answer hold a few threads at most", t_guards_capped),
        ("a check's slow name holds up no other check", t_check_alone),
        ("names that never answer hold a few threads at most", t_check_capped),
        ("an endless body is cut at the budget", t_endless),
        ("an endless page in the browser fails, and says why", t_endless_browser),
        ("the entrypoint reads the deny file as the Guard does", t_deny_parsers_agree),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
