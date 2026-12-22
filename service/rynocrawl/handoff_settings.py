"""The handoff's settings, read from the environment as the service starts.

A bad value, or two settings that cannot go together, stops the service at
start, naming the setting. So do a setting HANDOFF_PORT needs and lacks,
HANDOFF_SOURCES and UNATTENDED_CALLERS with an address in common, and
HANDOFF_VNC on in an image without the VNC view's parts.
"""

import ipaddress
import json
import os
import re
import shutil
import sys
from typing import NamedTuple
from urllib.parse import urlsplit

from camoufox.pkgman import camoufox_path

from .base import _raw, flag, network_list, whole


# A token's name, as SESSION_CALLERS writes it (session_port.NAME).
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


# One DNS label, as the Guard reads a host (guard.LABEL).
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


# Where the -vnc image keeps noVNC's library (install.sh).
NOVNC_DIR = "/usr/local/share/novnc"


# The browser policies the -vnc image adds, beside this package: /app in the
# image, service/ in a checkout.
SERVICE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VNC_POLICIES_FILE = os.path.join(SERVICE_DIR, "vnc-policies.json")


class Origin(NamedTuple):
    """Where the person's browser opens the handoff page.

    origin is what the browser sends as Origin, and host what it sends as Host:
    lower case, with the port only when it is not the scheme's own."""

    origin: str
    host: str


DEFAULT_PORTS = {"http": 80, "https": 443}


def handoff_url(name):
    """HANDOFF_URL as an Origin, or None when unset."""
    raw = _raw(name)
    if raw is None:
        return None
    origin = parse_origin(raw)
    if origin is None:
        sys.exit(
            "%s is %r: it takes the address the person's browser opens the handoff page at, http "
            "or https with a host and a port, such as https://192.0.2.74:3011, and no path." % (name, raw)
        )
    return origin


def parse_origin(raw):
    """raw as an Origin: http or https, a host, and a port if not the scheme's own.
    None for anything else, a path, query, fragment or user included."""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:  # a port that is no number, or out of range
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if (
        scheme not in DEFAULT_PORTS
        or not host
        or port == 0
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or raw.endswith(("?", "#"))
        or not plain_host(host)
    ):
        return None
    shown = "[%s]" % host if ":" in host else host
    if port is not None and port != DEFAULT_PORTS[scheme]:
        shown += ":%d" % port
    return Origin("%s://%s" % (scheme, shown), shown)


def plain_host(host):
    """Whether host is an IP address, or a DNS name in ASCII whose last label is not a number."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        return len(host) <= 253 and all(LABEL.fullmatch(x) for x in labels) and not labels[-1].isdigit()
    return True


def caller_names(name):
    """A space-separated list of token names, as SESSION_CALLERS names them."""
    names = []
    for entry in (_raw(name) or "").split():
        if not NAME.fullmatch(entry):
            sys.exit(
                "%s holds %r, which is not a token's name. It takes the names SESSION_CALLERS gives "
                "its tokens, such as claude-code, separated by spaces." % (name, entry)
            )
        names.append(entry)
    return tuple(dict.fromkeys(names))


def vnc_missing():
    """What the VNC view needs that this image lacks, in words; empty in the -vnc image."""
    missing = []
    if shutil.which("Xtigervnc") is None:
        missing.append("Xtigervnc")
    if not os.path.isfile(os.path.join(NOVNC_DIR, "core", "rfb.js")):
        missing.append("noVNC in %s" % NOVNC_DIR)
    if not policies_held():
        missing.append("the browser policies of %s" % os.path.basename(VNC_POLICIES_FILE))
    return missing


def policies_held():
    """Whether the browser's policies.json holds every policy vnc-policies.json names."""
    try:
        with open(VNC_POLICIES_FILE, encoding="utf-8") as f:
            want = json.load(f)["policies"]
        path = camoufox_path(download_if_missing=False) / "distribution" / "policies.json"
        with open(path, encoding="utf-8") as f:
            held = json.load(f)["policies"]
    except Exception:  # a file missing or unreadable: the policies are not in force
        return False
    return all(held.get(k) == v for k, v in want.items())


# The port the person's browser reaches the handoff on: the page, the claim and
# each view's WebSocket. 0 turns the handoff off.
HANDOFF_PORT = whole("HANDOFF_PORT", 0, 0, 65535)


# The address the link points at, which every request's Host and Origin must
# match. Required with HANDOFF_PORT.
HANDOFF_URL = handoff_url("HANDOFF_URL")


# The addresses a person's browser may reach the handoff port from. Required
# with HANDOFF_PORT.
HANDOFF_SOURCES = network_list("HANDOFF_SOURCES")


# The tokens that may open a handoff, by name. A grant per token, since an
# address cannot say whether a person is there. Required with HANDOFF_PORT.
HANDOFF_CALLERS = caller_names("HANDOFF_CALLERS")


# The VNC view, in the -vnc image only.
HANDOFF_VNC = flag("HANDOFF_VNC", False)


# While a person holds a handoff of a browse session, their own form posts go
# through. The agent's stay refused, and browse mode returns when it ends.
HANDOFF_BROWSE_POSTS = flag("HANDOFF_BROWSE_POSTS", False)


def pem_file(name):
    """A setting that names a PEM file, or None when unset. One the service cannot
    read stops it at start."""
    raw = _raw(name)
    if raw is None:
        return None
    if not os.path.isfile(raw) or not os.access(raw, os.R_OK):
        sys.exit("%s is %r: it takes the path of a PEM file the service can read." % (name, raw))
    return raw


# The handoff port speaks TLS. Off is for a TLS proxy on the same host alone:
# the port then speaks plain HTTP, and the start log says so.
HANDOFF_TLS = flag("HANDOFF_TLS", True)


# The certificate and key the port serves, for a deployment that has its own.
# Unset, the service makes a certificate for HANDOFF_URL's host, and an
# authority that can sign for that host alone, and keeps both certificates in
# DATA_DIR/handoff-tls (tls.py).
HANDOFF_TLS_CERT = pem_file("HANDOFF_TLS_CERT")


HANDOFF_TLS_KEY = pem_file("HANDOFF_TLS_KEY")


# How long a link waits to be opened, in seconds.
HANDOFF_OPEN_S = whole("HANDOFF_OPEN_S", 600, 10, 86400)


# How long an opened handoff lasts with no click, key or move from the person.
HANDOFF_IDLE_S = whole("HANDOFF_IDLE_S", 180, 10, 86400)


# How long a handoff lasts in all, from the agent's request to its end.
HANDOFF_TTL_S = whole("HANDOFF_TTL_S", 900, 30, 86400)


# How many VNC handoffs run at once. Each is an X server and a headed browser
# of its own, about half a gigabyte.
HANDOFF_VNC_MAX = whole("HANDOFF_VNC_MAX", 1, 1, 4)


if (HANDOFF_TLS_CERT is None) != (HANDOFF_TLS_KEY is None):
    _set, _unset = (
        ("HANDOFF_TLS_CERT", "HANDOFF_TLS_KEY")
        if HANDOFF_TLS_CERT
        else ("HANDOFF_TLS_KEY", "HANDOFF_TLS_CERT")
    )
    sys.exit(
        "%s is set, and %s is not. They take a certificate and its key, both or neither: with "
        "neither, the service makes its own certificate." % (_set, _unset)
    )


if not HANDOFF_TLS and HANDOFF_TLS_CERT:
    sys.exit(
        "HANDOFF_TLS is off, and HANDOFF_TLS_CERT is set. Off, the handoff port speaks plain HTTP "
        "to a TLS proxy on the same host and serves no certificate. Unset one of them."
    )


if not HANDOFF_TLS and HANDOFF_BROWSE_POSTS:
    sys.exit(
        "HANDOFF_TLS is off, and HANDOFF_BROWSE_POSTS is on. Behind a TLS proxy every claim comes "
        "from the proxy's address, so the service cannot tell a person's claim from that of the "
        "agent that asked for the link, and a browse token's agent could claim its own link and "
        "post as the person. Turn one of them the other way."
    )


if HANDOFF_PORT and HANDOFF_URL and not HANDOFF_URL.origin.startswith("https://"):
    sys.exit(
        "HANDOFF_URL is %s: it takes an https address. The handoff's cookie is Secure, and a "
        "browser sends one over https alone. With HANDOFF_TLS=off, give the https address of the "
        "TLS proxy in front." % HANDOFF_URL.origin
    )


# What each setting HANDOFF_PORT needs takes, for the line that stops the
# service when one is missing.
TAKES = {
    "HANDOFF_URL": "the address the person's browser opens the page at, such as https://192.0.2.74:3011",
    "HANDOFF_SOURCES": "the addresses a person's browser may come from, such as 192.0.2.0/24",
    "HANDOFF_CALLERS": "the names of the tokens that may open a handoff, such as claude-code",
}


if HANDOFF_PORT:
    for _name, _value in (
        ("HANDOFF_URL", HANDOFF_URL),
        ("HANDOFF_SOURCES", HANDOFF_SOURCES),
        ("HANDOFF_CALLERS", HANDOFF_CALLERS),
    ):
        if not _value:
            sys.exit("HANDOFF_PORT is set, and %s is not. It takes %s." % (_name, TAKES[_name]))


# The callers nobody watches (callers.UNATTENDED_CALLERS), read here as the API reads
# them. A handoff's link is for a person, and an agent that runs unattended
# reads its own link, so no address may be both.
UNATTENDED = network_list("UNATTENDED_CALLERS")


def shared(sources, unattended):
    """The first network of sources and the first of unattended that hold an address
    in common, or None."""
    for source in sources:
        for caller in unattended:
            if source.version == caller.version and source.overlaps(caller):
                return source, caller
    return None


if HANDOFF_PORT and (_both := shared(HANDOFF_SOURCES, UNATTENDED)):
    sys.exit(
        "HANDOFF_SOURCES holds %s and UNATTENDED_CALLERS holds %s, which overlap. HANDOFF_SOURCES "
        "names the devices people open a handoff link on, and UNATTENDED_CALLERS the agents nobody "
        "watches: an address in both lets such an agent open its own link. Take it out of one." % _both
    )


def words(items):
    """a, b and c."""
    return " and ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


if HANDOFF_VNC and (_missing := vnc_missing()):
    sys.exit(
        "HANDOFF_VNC is on, and this image lacks %s. The VNC view is in the -vnc image alone, built "
        "with --build-arg VNC=on, and the default image has the live view only. Set HANDOFF_VNC=off "
        "to run this one." % words(_missing)
    )
