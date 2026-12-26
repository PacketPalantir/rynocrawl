"""Rule 5: every URL the client sends the service is checked here first. One that could
reach an internal or non-routable address is refused."""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlsplit

from .errors import ToolError
from .settings import HOST_RE, NAT64
from .state import PROFILE


# --- rule 5: no internal targets --------------------------------------------


def check_target(raw):
    """Return the URL to send, or raise ToolError if it could reach an internal address.

    The host is resolved here, unless the client is behind a relay, and every address
    must be globally routable. The service resolves names itself, so this stops mistakes
    and simple injection,
    not DNS rebinding. Anything the two URL parsers could read differently is
    refused outright: backslashes, whitespace, userinfo, non-ASCII hosts.
    """
    url, host, port = parse_target(raw)
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        if not HOST_RE.match(host):
            raise ToolError("Refused: the host is not plain ASCII. Give its punycode (xn--) form.") from None
        if not PROFILE["resolve"]:
            return url  # behind a relay with no DNS: the service checks every address it connects to
        try:
            infos = resolve(host, port or 443)
        except (socket.gaierror, UnicodeError, OSError) as e:
            raise ToolError(
                f"Refused: {host} does not resolve on this host ({e}), so it "
                "cannot be checked for an internal address."
            ) from None
        addrs = {ipaddress.ip_address(str(i[4][0]).split("%")[0]) for i in infos}
    for a in addrs:
        if internal(a):
            raise ToolError(
                f"Refused: {host} is {a}, an internal or non-routable address. This client "
                "never sends the service to one. Read internal pages with curl."
            )
    return url


def parse_target(raw):
    """(url, host, port) of an http or https URL with a host and no userinfo, which the
    two parsers cannot read differently; ToolError otherwise. A bare host gets http://."""
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError("`url` must be a non-empty string.")
    url = raw.strip()
    if "\\" in url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise ToolError("Refused: the URL contains a backslash, whitespace or a control character.")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "http://" + url  # the service refuses a URL with no scheme
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise ToolError(f"Refused: the URL does not parse ({e}).") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ToolError(f"Refused: only http and https URLs, not {parts.scheme}.")
    if "@" in parts.netloc:
        raise ToolError("Refused: the URL carries a username or password.")
    host = (parts.hostname or "").lower()
    if not host:
        raise ToolError("Refused: the URL has no host.")
    return url, host, port


def resolve(host, port):
    return socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)


def internal(a):
    if a.version == 6:
        embedded = (
            a.ipv4_mapped
            or a.sixtofour
            or (ipaddress.IPv4Address(int(a) & 0xFFFFFFFF) if a in NAT64 else None)
        )
        if embedded is not None and internal(embedded):
            return True
    return not a.is_global or a.is_multicast or a.is_reserved or a.is_unspecified
