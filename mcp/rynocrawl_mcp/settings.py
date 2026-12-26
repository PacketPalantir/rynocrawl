"""Every setting, read from the environment once at import, and the constants the rest
of the client shares.

main() checks the settings its mode needs with setting_errors() before anything runs.
ALLOW and SELF_TEST are rules 1 and 2: the only fields each /v2 endpoint is sent, and
the request --self-test sends to prove the service still takes them all. LOG is where
the client logs.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from collections.abc import Callable
from urllib.parse import urlsplit


# rynocrawl's version, as service/rynocrawl/__init__.py sets it. The client is
# copied alone onto other hosts, so it carries the number itself, and
# test_server.py fails when the two differ.
VERSION = "0.3.2"
# Every setting that names a deployment, from the environment. main() checks the
# ones its mode needs before anything runs (NEEDS); an unset one is empty here.
API = os.environ.get("RYNOCRAWL_API_URL", "").rstrip("/")
# The name this client gives in each request's origin field, which the service
# writes in its log lines beside the caller's address.
ORIGIN = os.environ.get("RYNOCRAWL_ORIGIN", "rynocrawl-mcp")
# The file that holds the /v2 API's key, for a service with API_KEYS set. Unset,
# the client sends no key. The key goes on /v2 calls alone, as Authorization:
# Bearer, and is never on argv or in a log line.
API_KEY_FILE = os.environ.get("RYNOCRAWL_API_KEY_FILE", "")
# What a key may hold: RFC 6750's b64token, which is safe in a header as it is.
API_KEY_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")
API_KEY_MAX = 4096
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

# Rule 1: the only fields each endpoint is ever sent. post() refuses anything else.
ALLOW = {
    "search": ("query", "limit", "origin"),
    "scrape": ("url", "formats", "onlyMainContent", "waitFor", "timeout", "origin"),
    "map": ("url", "limit", "search", "origin"),
    "crawl": ("url", "limit", "includePaths", "excludePaths", "maxDiscoveryDepth", "origin"),
}
PATHS = {"search": "/v2/search", "scrape": "/v2/scrape", "map": "/v2/map", "crawl": "/v2/crawl"}

# Rule 2: every allowlisted field with a value of the right type, and one
# deliberately invalid field so that validation fails before anything runs.
# The service reports every issue at once, an unrecognised key included.
SELF_TEST = {
    "search": ({"query": "self-test", "limit": 0, "origin": ORIGIN}, "limit"),
    "scrape": (
        {
            "url": "http://invalid",
            "formats": ["markdown", "html", "rawHtml", "links"],
            "onlyMainContent": True,
            "waitFor": 1000,
            "timeout": 30000,
            "origin": ORIGIN,
        },
        "url",
    ),
    "map": ({"url": "http://invalid", "limit": 5, "search": "docs", "origin": ORIGIN}, "url"),
    "crawl": (
        {
            "url": "http://invalid",
            "limit": 2,
            "includePaths": ["^/docs/"],
            "excludePaths": ["^/blog/"],
            "maxDiscoveryDepth": 1,
            "origin": ORIGIN,
        },
        "url",
    ),
}

DEFAULT_MAX_CHARS = 50_000
SNAPSHOT_CHARS = 30_000
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.?$")
NAT64 = ipaddress.ip_network("64:ff9b::/96")

# The service's browser session API. Its token is read from the vault once by
# --login and kept in the keychain, so no tool call runs op to get it.
SESSION_API = os.environ.get("RYNOCRAWL_SESSION_URL", "").rstrip("/")
KEYCHAIN_SERVICE = os.environ.get("RYNOCRAWL_KEYCHAIN_SERVICE", "rynocrawl-session")
KEYCHAIN_ACCOUNT = "claude-code"
# macOS's keychain command. A host without it gives the token with --token-file.
KEYCHAIN_TOOL = "/usr/bin/security"
SESSION_TOKEN_REF = os.environ.get("RYNOCRAWL_SESSION_TOKEN_REF", "")
TOKEN_RE = re.compile(r"[0-9a-f]{64}")
# The session port speaks TLS 1.3 with a self-signed key the service made on its
# first start. This is that key's pin, in curl's --pinnedpubkey form, and the only
# thing checked about its certificate. A new data volume makes a new key: read
# its pin with the service's --tls-pin, never off the network.
SESSION_PIN = os.environ.get("RYNOCRAWL_SESSION_PIN", "")
PIN_RE = re.compile(r"sha256//[A-Za-z0-9+/]{43}=")

# browser_type_secret reads one item from this vault, and from no other. Unset,
# the tool is not offered. Each call is one op process; a login is one to three.
SECRET_VAULT = os.environ.get("RYNOCRAWL_SECRET_VAULT", "")
ITEM_RE = re.compile(r"[a-z0-9]{26}")
OP_TIMEOUT = 90  # long enough for a Touch ID prompt to be answered
# The service's SECRET_MIN, which is a constant there and no setting: it refuses a shorter
# concealed value, because masking one masks ordinary text. test_server.py fails when the
# two differ.
SECRET_MIN = 4

# Whether to offer the handoff tools, which give the user a link to finish a session's
# page in their own browser. On for a client a person attends. Never behind a relay,
# whatever this says (handoff_on): a relay serves an agent that runs alone.
HANDOFF = os.environ.get("RYNOCRAWL_HANDOFF", "")


# A keychain service or an origin: a short name that is safe in a command line and a log line.
NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def api_url_ok(url):
    """http or https, with a host."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def session_url_ok(url):
    """https, except a relay or a test server on loopback."""
    parts = urlsplit(url)
    return bool(parts.hostname) and (
        parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1")
    )


def op_ref_ok(ref):
    return ref.startswith("op://")


def on_or_off(value):
    return value in ("on", "off")


def absolute_path(value):
    """An absolute path, after ~ is expanded. A relative one would depend on the
    directory the MCP host starts the client in."""
    return os.path.isabs(os.path.expanduser(value))


# What each setting is, and how a value is checked, for the errors main() prints.
SETTINGS: dict[str, tuple[str, Callable[[str], object]]] = {
    "RYNOCRAWL_API_URL": ("the service's /v2 API, such as http://rynocrawl.example:3002", api_url_ok),
    "RYNOCRAWL_SESSION_URL": (
        "the service's session API, https, such as https://rynocrawl.example:3010",
        session_url_ok,
    ),
    "RYNOCRAWL_SESSION_PIN": (
        "the session key's pin, sha256// and 44 characters of base64, as the service's --tls-pin prints it",
        PIN_RE.fullmatch,
    ),
    "RYNOCRAWL_SESSION_TOKEN_REF": ("the op:// reference of this client's session token", op_ref_ok),
    "RYNOCRAWL_KEYCHAIN_SERVICE": (
        "the keychain service the token is kept under: letters, digits, dots, hyphens and underscores",
        NAME_RE.fullmatch,
    ),
    "RYNOCRAWL_ORIGIN": (
        "the name this client gives the service for its logs: up to 64 letters, digits, dots, "
        "hyphens and underscores",
        NAME_RE.fullmatch,
    ),
    "RYNOCRAWL_HANDOFF": (
        "on or off: on offers the tools that hand a session's page to the user",
        on_or_off,
    ),
    "RYNOCRAWL_API_KEY_FILE": (
        "the absolute path of a file that holds the /v2 API's key",
        absolute_path,
    ),
}
# The settings each mode needs. The keychain service and the origin have
# defaults, so they are only checked; the vault is optional. The server's
# session settings are optional together (SESSION_PAIR): with neither, it offers
# no browser tools.
NEEDS = {
    "server": ("RYNOCRAWL_API_URL", "RYNOCRAWL_KEYCHAIN_SERVICE", "RYNOCRAWL_ORIGIN"),
    "server-file": ("RYNOCRAWL_API_URL", "RYNOCRAWL_ORIGIN"),
    "self-test": ("RYNOCRAWL_API_URL", "RYNOCRAWL_ORIGIN"),
    "login": ("RYNOCRAWL_SESSION_TOKEN_REF", "RYNOCRAWL_KEYCHAIN_SERVICE"),
    "token-file": ("RYNOCRAWL_SESSION_URL", "RYNOCRAWL_SESSION_PIN"),
    "relay": (),
}


def setting_errors(mode):
    """One line for each setting the mode needs that is unset or malformed."""
    values = {
        "RYNOCRAWL_API_URL": API,
        "RYNOCRAWL_SESSION_URL": SESSION_API,
        "RYNOCRAWL_SESSION_PIN": SESSION_PIN,
        "RYNOCRAWL_SESSION_TOKEN_REF": SESSION_TOKEN_REF,
        "RYNOCRAWL_KEYCHAIN_SERVICE": KEYCHAIN_SERVICE,
        "RYNOCRAWL_ORIGIN": ORIGIN,
        "RYNOCRAWL_HANDOFF": HANDOFF,
        "RYNOCRAWL_API_KEY_FILE": API_KEY_FILE,
    }
    errors = []
    needed = list(NEEDS[mode])
    if mode in ("server", "server-file") and SESSION_API and not API:
        needed.remove("RYNOCRAWL_API_URL")  # /v2 calls go to the session API (service_api.v2_port)
    if mode in ("server", "server-file") and (SESSION_API or SESSION_PIN):
        needed += SESSION_PAIR
    # Optional: the modes that call /v2 check it when it is set.
    if mode in ("server", "server-file", "self-test") and API_KEY_FILE:
        needed.append("RYNOCRAWL_API_KEY_FILE")
    # Optional, and off when unset. A relay never offers the handoff, so it reads no value.
    if mode in ("server", "server-file", "token-file") and HANDOFF:
        needed.append("RYNOCRAWL_HANDOFF")
    for name in needed:
        what, ok = SETTINGS[name]
        if not values[name]:
            errors.append(f"{name} is not set: it is {what}.")
        elif not ok(values[name]) and name in UNQUOTED:
            errors.append(f"{name} is not {what}. Its value is not shown.")
        elif not ok(values[name]):
            errors.append(f"{name} is {values[name]!r}, which is not {what}.")
    return errors


# Settings whose value an error never quotes. A key pasted where its file's path
# goes would otherwise reach the MCP host's log.
UNQUOTED = ("RYNOCRAWL_API_KEY_FILE",)


SESSION_PAIR = ("RYNOCRAWL_SESSION_URL", "RYNOCRAWL_SESSION_PIN")


LOG = sys.stderr  # an MCP client keeps a server's stderr in its logs
