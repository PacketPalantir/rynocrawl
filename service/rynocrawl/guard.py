"""The Guard: the SOCKS5 proxy a session's and the API's loads go through, which
refuses private and denied addresses.
"""

import asyncio
import ipaddress
import socket
import os
import re
from urllib.parse import urlsplit


# One DNS label: letters, digits and hyphens, neither first nor last a hyphen. A
# name is checked label by label (is_hostname): one pattern for a whole name
# nests a repetition inside another, which backtracks badly on a long near-miss.
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", re.I)


NAT64 = ipaddress.ip_network("64:ff9b::/96")


def networks(text):
    return [ipaddress.ip_network(x, strict=False) for x in text.split()]


DENY_DOMAINS = tuple(d.lower().strip(".") for d in os.environ.get("SESSION_DENY_DOMAINS", "").split())


DENY_ADDRS = networks(os.environ.get("SESSION_DENY_ADDRS", ""))


def is_hostname(name):
    """A name of two or more labels, with at most one trailing dot."""
    labels = (name[:-1] if name.endswith(".") else name).split(".")
    return len(labels) >= 2 and all(LABEL.fullmatch(label) for label in labels)


def address_allowed(addr, port):
    """Whether a session may connect to addr: a public address not in SESSION_DENY_ADDRS.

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
    return addr.is_global and not (addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def name_denied(host):
    host = host.lower().rstrip(".")
    return (
        host == "localhost"
        or host.endswith(".localhost")
        or any(host == d or host.endswith("." + d) for d in DENY_DOMAINS)
    )


async def vet(host, port):
    """(None, addresses to use) if a session may reach host:port, else (why not, [])."""
    host = (host or "").lower().rstrip(".")
    if not host:
        return "a request with no host", []
    if name_denied(host):
        return "%s is on the deny list" % host, []
    try:
        addrs = [ipaddress.ip_address(host.strip("[]").split("%")[0])]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            return "%s does not resolve (%s)" % (host, exc.strerror or exc), []
        addrs = []
        for info in infos:
            addr = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            if addr not in addrs:
                addrs.append(addr)
    bad = [str(a) for a in addrs if not address_allowed(a, port)]
    if bad or not addrs:
        what = host if bad == [host] else "%s, at %s," % (host, ", ".join(bad) or "nothing")
        return "%s is a private, denied or non-routable address" % what, []
    return None, addrs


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


async def relay(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    finally:
        try:
            if writer.can_write_eof() and not writer.is_closing():
                writer.write_eof()
        except OSError:
            pass


class Guard:
    """A SOCKS5 proxy on 127.0.0.1, one per session or API load, and its context's only way out.

    Navigations, redirects, subresources and websockets all come through it. It
    resolves each name itself, refuses unless every address is public and not
    denied, and connects to the address it checked, so a name cannot
    answer one way for the check and another for the connection. Each refusal
    is passed to on_refuse(host, why).
    """

    def __init__(self, on_refuse):
        self.on_refuse = on_refuse
        self.server = None
        self.port = 0  # set by start()
        self.tasks = set()

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server is not None:
            self.server.close()
        for task in list(self.tasks):
            task.cancel()

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        upstream = None
        try:
            upstream = await self.negotiate(reader, writer)
            if upstream is not None:
                await asyncio.gather(
                    relay(reader, upstream[1]), relay(upstream[0], writer), return_exceptions=True
                )
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.tasks.discard(task)
            for w in (writer, upstream[1] if upstream else None):
                if w is not None:
                    w.close()

    async def negotiate(self, reader, writer):
        """The SOCKS5 handshake: no authentication, CONNECT only. Returns the upstream
        (reader, writer), or None once it has answered with a refusal."""

        async def read(n):
            return await asyncio.wait_for(reader.readexactly(n), 10)

        async def reply(code):
            writer.write(bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()

        version, count = await read(2)
        if version != 5:
            return None
        if 0 not in await read(count):
            writer.write(b"\x05\xff")
            return None
        writer.write(b"\x05\x00")
        await writer.drain()
        _, command, _, kind = await read(4)
        host = await target_host(read, kind)
        if host is None:
            await reply(8)
            return None
        port = int.from_bytes(await read(2), "big")
        if command != 1:  # CONNECT only: no BIND, no UDP
            await reply(7)
            return None
        return await self.connect(host, port, reply)

    async def connect(self, host, port, reply):
        """Connect to an address vet() allows for host, answering the client either way."""
        why, addrs = await vet(host, port)
        if why:
            self.on_refuse(host, why)
            await reply(2)
            return None
        for addr in addrs:
            try:
                upstream = await asyncio.wait_for(asyncio.open_connection(str(addr), port), 15)
            except (TimeoutError, OSError):
                continue
            await reply(0)
            return upstream
        await reply(5)
        return None
