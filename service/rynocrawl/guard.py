"""The Guard: the SOCKS5 proxy a session's and the API's loads go through, which
refuses private and denied addresses.
"""

import asyncio
import concurrent.futures
import contextlib
import ipaddress
import socket
import os
import re
import struct
import sys
import time
from urllib.parse import urlsplit

from .base import log, megabytes, network_list, whole


# One DNS label: letters, digits and hyphens, neither first nor last a hyphen. A
# name is checked label by label (is_hostname): one pattern for a whole name
# nests a repetition inside another, which backtracks badly on a long near-miss.
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", re.I)


NAT64 = ipaddress.ip_network("64:ff9b::/96")


def networks(text):
    return [ipaddress.ip_network(x, strict=False) for x in text.split()]


def deny_domains(text):
    """SESSION_DENY_DOMAINS: bare domain names, separated by spaces. Any other entry stops
    the service at start, since an entry that never matches leaves its domain open."""
    names = []
    for entry in text.split():
        name = entry.lower().strip(".")
        if not name or not all(LABEL.fullmatch(label) for label in name.split(".")):
            sys.exit(
                "SESSION_DENY_DOMAINS holds %r, which is not a domain name. It takes bare names "
                "such as example.com, separated by spaces, and each covers its subdomains. A "
                "name with letters outside ASCII goes in its xn-- form." % entry
            )
        names.append(name)
    return tuple(names)


DENY_DOMAINS = deny_domains(os.environ.get("SESSION_DENY_DOMAINS", ""))


DENY_ADDRS = network_list("SESSION_DENY_ADDRS")


# More addresses to deny, in a file that something outside the service keeps:
# one address or network a line, with # comments. It is for an address that
# changes while the service runs, such as the public address its own loads
# leave from. The Guard reads it again when it changes (DenyFile).
DENY_ADDRS_FILE = os.environ.get("DENY_ADDRS_FILE", "")


# How often the deny file is looked at, at most; how long a connection waits
# for a look before the list in force decides; and the most the file may hold.
DENY_CHECK_S = 1.0
DENY_WAIT_S = 2.0
DENY_FILE_MAX = 1024 * 1024


# The most one connection may carry from a site to the browser, 0 for no limit.
# A page or response that states no length has no other cap while it arrives: the
# checks made after a load have already taken the whole body in. A download is
# also cancelled at FILE_MAX_BYTES (loading.Watch).
LOAD_MAX_BYTES = whole("LOAD_MAX_BYTES", 200 * 1024 * 1024, 0, 2**40)


# Names are resolved on threads kept for lookups, never on the loop's default
# pool. Each Guard has GUARD_LOOKUPS under way at once, and check_target
# (fetch.py) brings each check a thread of its own. A name that resolves slowly
# holds up its own load alone. PDF parsing, another load's names and another
# caller's check go on without it.
#
# A lookup whose nameserver never answers holds its thread until the system
# resolver gives up, after its load has ended too. All Guards share RESOLVER, so
# loads one after another, each naming hosts that never answer, hold at most
# RESOLVER_THREADS. With all of them held, a name waits for one to end.
GUARD_LOOKUPS = 2
RESOLVER_THREADS = 64
RESOLVER = concurrent.futures.ThreadPoolExecutor(RESOLVER_THREADS, thread_name_prefix="guard-dns")
FILES = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="guard-deny")


class DenyFileProblem(Exception):
    """Why the deny file cannot be used. The text never holds a line of the file."""

    def __init__(self, what, signature=None):
        super().__init__(what)
        self.signature = signature  # of the file that was read, when one was


def deny_signature(st):
    # The inode too: a file replaced by a rename can keep its size and its time.
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def parse_deny(data):
    """The networks in a deny file's bytes. A bad line is named by its number
    alone, since the file may hold an address its owner keeps to themselves."""
    if len(data) > DENY_FILE_MAX:
        raise DenyFileProblem("is over %d KB" % (DENY_FILE_MAX >> 10))
    nets = []
    for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            raise DenyFileProblem("line %d is not an address or a network" % number) from None
    return tuple(nets)


class DenyFile:
    """DENY_ADDRS_FILE's networks, read again when the file changes.

    Whoever keeps the file replaces it by writing another and renaming that
    over it, so the name is opened afresh each time and what is compared is the
    inode, time and size of the file that was read. A file that has gone,
    cannot be read or holds a bad line leaves the last good list in force, and
    is logged once until it changes. The log carries counts, never an address.
    """

    def __init__(self, path):
        self.path = path
        self.nets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
        self.good = None  # the signature of the file nets came from
        self.bad = None  # the signature of a file that could not be used
        self.trouble = None  # what is wrong now, already logged
        self.checked = 0.0  # when the file was last looked at, monotonic
        self.pending = None  # a look in flight
        self.announced = False

    def read(self):
        """(signature, networks) of the file as it is now. Raises OSError or DenyFileProblem."""
        with open(self.path, "rb") as f:
            signature = deny_signature(os.fstat(f.fileno()))
            data = f.read(DENY_FILE_MAX + 1)
        try:
            return signature, parse_deny(data)
        except DenyFileProblem as exc:
            raise DenyFileProblem(str(exc), signature) from None

    def load(self):
        """The first read, at start. Raises DenyFileProblem."""
        try:
            self.good, self.nets = self.read()
        except OSError as exc:
            raise DenyFileProblem("cannot be read (%s)" % (exc.strerror or type(exc).__name__)) from None
        self.checked = time.monotonic()

    def announce(self):
        """Log the list's size once the log is set up, which it is not when the file is first read."""
        if not self.announced:
            self.announced = True
            log.info("the deny file %s holds %d addresses and networks", self.path, len(self.nets))

    def look(self):
        """On a thread: None when the file is as it was last seen, else
        (signature, networks) or (signature or None, what is wrong)."""
        try:
            now = deny_signature(os.stat(self.path))
            if now == self.bad or (now == self.good and self.trouble is None):
                return None
            return self.read()
        except OSError as exc:
            return None, "cannot be read (%s)" % (exc.strerror or type(exc).__name__)
        except DenyFileProblem as exc:
            return exc.signature, str(exc)
        except Exception as exc:
            return None, "could not be checked (%s)" % type(exc).__name__

    def take(self, future: asyncio.Future):
        """On the loop: put what look() found in force. Whoever sees the look
        done first calls this, and a second call for the same look does nothing."""
        if future is not self.pending:
            return
        self.pending = None
        found = None if future.cancelled() else future.result()
        if found is None:
            return
        signature, what = found
        if isinstance(what, str):
            self.bad = signature
            if what != self.trouble:
                self.trouble = what
                log.warning(
                    "the deny file %s %s; the last good list of %d stays in force",
                    self.path,
                    what,
                    len(self.nets),
                )
            return
        if signature != self.good or what != self.nets:
            log.info(
                "the deny file %s changed: %d addresses and networks, was %d",
                self.path,
                len(what),
                len(self.nets),
            )
        elif self.trouble:
            log.info("the deny file %s can be read again, unchanged", self.path)
        self.good, self.nets, self.bad, self.trouble = signature, what, None, None

    async def refresh(self):
        """Look at the file if it has not been looked at for DENY_CHECK_S, and wait for the look.

        The stat and the read run on a thread, so a slow disk never holds the
        loop. Every connection that arrives while a look is in flight waits for
        the same one, DENY_WAIT_S at most from its start: past that the list in
        force decides, and the look takes effect when it ends."""
        now = time.monotonic()
        pending = self.pending
        if pending is None:
            if now - self.checked < DENY_CHECK_S:
                return
            self.checked = now
            pending = self.pending = asyncio.get_running_loop().run_in_executor(FILES, self.look)
            pending.add_done_callback(self.take)
        left = self.checked + DENY_WAIT_S - now
        try:
            if not pending.done() and left > 0:
                await asyncio.wait_for(asyncio.shield(pending), left)
            # A finished look's callback has not always run yet: a connection
            # that arrives in between must not be checked against the old list.
            if pending.done():
                self.take(pending)
        except TimeoutError:
            if self.trouble is None:
                self.trouble = "has not answered"
                log.warning(
                    "the deny file %s has not answered in %ds; the last good list of %d stays in force",
                    self.path,
                    DENY_WAIT_S,
                    len(self.nets),
                )


def open_deny_file(path):
    """The deny file at path, read. The service does not start without one it was told to use."""
    found = DenyFile(path)
    try:
        found.load()
    except DenyFileProblem as exc:
        sys.exit(
            "DENY_ADDRS_FILE is set to %s, which %s. It holds one address or network a line, "
            "with # comments, and may be empty. Unset it to start without one." % (path, exc)
        )
    return found


# Set by main() past the health check, from open_deny_file(DENY_ADDRS_FILE): a
# file that goes missing while the service runs leaves the last good list in
# force, and must not turn the health check, a fresh process, unhealthy.
deny_file: "DenyFile | None" = None


def is_hostname(name):
    """A name of two or more labels, with at most one trailing dot."""
    labels = (name[:-1] if name.endswith(".") else name).split(".")
    return len(labels) >= 2 and all(LABEL.fullmatch(label) for label in labels)


def address_allowed(addr, port):
    """Whether a session may connect to addr: a public address in neither
    SESSION_DENY_ADDRS nor the deny file.

    The port is unused; the tests replace this to admit their own server.
    """
    if addr.version == 6:
        embedded = addr.ipv4_mapped or addr.sixtofour
        if embedded is None and addr in NAT64:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if embedded is not None and not address_allowed(embedded, port):
            return False
    if any(addr in net for net in DENY_ADDRS):
        return False
    if deny_file is not None and any(addr in net for net in deny_file.nets):
        return False
    return addr.is_global and not (addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def name_denied(host):
    host = host.lower().rstrip(".")
    return (
        host == "localhost"
        or host.endswith(".localhost")
        or any(host == d or host.endswith("." + d) for d in DENY_DOMAINS)
    )


async def vet(host, port, resolver=None, turns=None):
    """(None, addresses to use) if a session may reach host:port, else (why not, []).

    A name is resolved once, on resolver's threads (RESOLVER's when it is None),
    and every answer is checked. turns, when given, is a semaphore the lookup
    waits for. The caller connects to an address returned here and never
    resolves the name again."""
    host = (host or "").lower().rstrip(".")
    await deny_file_read()
    if not host:
        return "a request with no host", []
    if name_denied(host):
        return "%s is on the deny list" % host, []
    try:
        addrs = [ipaddress.ip_address(host.strip("[]").split("%")[0])]
    except ValueError:
        try:
            async with turns or contextlib.nullcontext():
                infos = await asyncio.get_running_loop().run_in_executor(
                    resolver or RESOLVER, socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM
                )
        except OSError as exc:
            return "%s does not resolve (%s)" % (host, exc.strerror or exc), []
        addrs = []
        for info in infos:
            addr = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            if addr not in addrs:
                addrs.append(addr)
    if not addrs or not all(address_allowed(a, port) for a in addrs):
        # The address is left out: a caller could map a private network by name, and
        # the deny file may hold one its owner keeps to themselves.
        return "%s is a private, denied or non-routable address" % host, []
    return None, addrs


async def deny_file_read():
    """Read the deny file again when it is due, for a check made before vet()."""
    if deny_file is not None:
        await deny_file.refresh()


def literal_refusal(url):
    """Why a request is refused without resolving anything, or None to let the Guard decide."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "a URL that does not parse"
    if parts.scheme not in ("http", "https", "ws", "wss"):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if name_denied(host):
        return "%s is on the deny list" % host
    try:
        addr = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return None
    if not address_allowed(addr, port or (443 if parts.scheme in ("https", "wss") else 80)):
        return "%s is a private, denied or non-routable address" % host
    return None


async def target_host(read, kind):
    """The host of a SOCKS5 request, read by its address type, or None for a type it does not know."""
    if kind == 1:
        return str(ipaddress.IPv4Address(await read(4)))
    if kind == 3:
        return (await read((await read(1))[0])).decode("ascii", "replace")
    if kind == 4:
        return str(ipaddress.IPv6Address(await read(16)))
    return None


async def relay(reader, writer, budget=0):
    """Copy reader to writer until it ends. With a budget, stop once more than
    that many bytes have come and return True, leaving the writer as it is for
    the caller to reset."""
    carried = 0
    over = False
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            carried += len(data)
            if budget and carried > budget:
                over = True
                break
            writer.write(data)
            await writer.drain()
    finally:
        try:
            if not over and writer.can_write_eof() and not writer.is_closing():
                writer.write_eof()
        except OSError:
            pass
    return over


def reset(writer):
    """Close a connection with a TCP reset, dropping what it has not yet sent.

    An orderly close is how a body with no stated length ends, so the browser
    would take a body cut that way for a whole one. A reset is a failed load."""
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


class Guard:
    """A SOCKS5 proxy on 127.0.0.1, one per session or API load, and its context's only way out.

    Navigations, redirects, subresources and websockets all come through it. It
    resolves each name itself, refuses unless every address is public and not
    denied, and connects to the address it checked, so a name cannot
    answer one way for the check and another for the connection. Each refusal
    is passed to on_refuse(host, why).

    A connection that brings more than max_bytes from its site is reset and
    passed to on_refuse too. max_bytes is LOAD_MAX_BYTES unless given, and 0 is
    no limit.
    """

    def __init__(self, on_refuse, max_bytes=None):
        self.on_refuse = on_refuse
        self.max_bytes = LOAD_MAX_BYTES if max_bytes is None else max_bytes
        self.server = None
        self.port = 0  # set by start()
        self.tasks = set()
        self.lookups = asyncio.Semaphore(GUARD_LOOKUPS)

    async def start(self):
        if deny_file is not None:
            deny_file.announce()
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server is not None:
            self.server.close()
        # Drops the lookups still queued. One under way ends by itself.
        for task in list(self.tasks):
            task.cancel()

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        upstream = None
        try:
            host, upstream = await self.negotiate(reader, writer)
            if upstream is not None:
                await asyncio.gather(
                    relay(reader, upstream[1]), self.bring(host, upstream, writer), return_exceptions=True
                )
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.tasks.discard(task)
            for w in (writer, upstream[1] if upstream else None):
                if w is not None:
                    w.close()

    async def bring(self, host, upstream, writer):
        """Relay the site's bytes to the browser, and end the connection both ways past the budget."""
        if await relay(upstream[0], writer, self.max_bytes):
            self.on_refuse(
                host,
                "%s sent more than %s on one connection, which was closed"
                % (host, megabytes(self.max_bytes)),
            )
            # Resetting the browser's side also ends the other relay, which
            # would otherwise wait for a browser that is still reading.
            reset(writer)
            upstream[1].close()

    async def negotiate(self, reader, writer):
        """The SOCKS5 handshake: no authentication, CONNECT only. Returns the host asked
        for and the upstream (reader, writer), or None for the upstream once it has
        answered with a refusal."""

        async def read(n):
            return await asyncio.wait_for(reader.readexactly(n), 10)

        async def reply(code):
            writer.write(bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()

        version, count = await read(2)
        if version != 5:
            return None, None
        if 0 not in await read(count):
            writer.write(b"\x05\xff")
            return None, None
        writer.write(b"\x05\x00")
        await writer.drain()
        _, command, _, kind = await read(4)
        host = await target_host(read, kind)
        if host is None:
            await reply(8)
            return None, None
        port = int.from_bytes(await read(2), "big")
        if command != 1:  # CONNECT only: no BIND, no UDP
            await reply(7)
            return host, None
        return host, await self.connect(host, port, reply)

    async def connect(self, host, port, reply):
        """Connect to an address vet() allows for host, answering the client either way."""
        why, addrs = await vet(host, port, turns=self.lookups)
        if why:
            self.on_refuse(host, why)
            await reply(2)
            return None
        for addr in addrs:
            try:
                upstream = await asyncio.wait_for(self.dial(addr, port), 15)
            except (TimeoutError, OSError):
                continue
            await reply(0)
            return upstream
        await reply(5)
        return None

    async def dial(self, addr, port):
        """Open the connection to an address vet() returned: the address, never the name again."""
        return await asyncio.open_connection(str(addr), port)
