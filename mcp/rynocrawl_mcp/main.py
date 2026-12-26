"""rynocrawl's MCP client: search, scrape, map and crawl, and a browser session.

It uses only the standard library and requires Python 3.11 or later. It
speaks MCP over stdio as newline-delimited JSON-RPC 2.0 and calls the
service's /v2 API with an allowlist of fields for each endpoint. The browser_*
tools drive a session on the service's session API, over TLS pinned to its
key. Each process holds its own session, and a token may hold several.
README.md in this directory covers every mode and setting.

With --browser-only it acts as a browser client for another agent and offers
only the browser_* tools. It reads the token from a file, or runs without one
behind a loopback relay that adds it.

Usage:
  ./mcp/server.py connect       # once: save the connection setup_server.py printed. No arguments then uses it
  ./mcp/server.py               # MCP server on stdio, every tool, the token in the macOS keychain
  ./mcp/server.py --token-file ~/.config/rynocrawl-session.token   # every tool, the token from a file
  ./mcp/server.py --self-test   # after a change to the service's API: every field still accepted?
  ./mcp/server.py --login       # cache the session token in the keychain, one op read
  ./mcp/server.py --browser-only --token-file ~/.config/rynocrawl-session.token
  ./mcp/server.py --browser-only --relay http://127.0.0.1:3011

Settings come from the environment. A mode that is missing a required setting
exits with an error that names it, and no addresses are built in. A client started with no
arguments and neither of the first two set takes them from the connection `connect` saved.
  RYNOCRAWL_API_URL            the /v2 API                     the server, --self-test; unset, the
                                                               server sends /v2 calls to the
                                                               session API
  RYNOCRAWL_SESSION_URL        the session API, https          --browser-only; for the server,
                                                               optional, and unset, no browser tools
  RYNOCRAWL_SESSION_PIN        its key's pin, sha256//...      with RYNOCRAWL_SESSION_URL
  RYNOCRAWL_SESSION_TOKEN_REF  op:// reference of the token    --login
  RYNOCRAWL_KEYCHAIN_SERVICE   the token's keychain entry      optional, rynocrawl-session
  RYNOCRAWL_SECRET_VAULT       the vault browser_type_secret   optional; unset, the tool is off
                               reads, and no other
  RYNOCRAWL_ORIGIN             the origin field of /v2 calls,  optional, rynocrawl-mcp
                               for the service's logs
  RYNOCRAWL_API_KEY_FILE       a file holding the /v2 API's    optional; unset, no key is sent
                               key, for a service with API_KEYS
  RYNOCRAWL_HANDOFF            on offers browser_handoff and   optional, off; never offered
                               browser_handoff_wait            behind a relay

The server reads GET / on the API once when it starts. It reports the
service's limits, and whether it offers search: a service with no search
backend gets no search tool. How long a scrape, map, crawl or session call waits
comes from those limits and a session reply's own, or from copies of the service's
defaults until it has reported them. A search waits 60 seconds.

The service's API refuses a host name its API_HOSTS does not list, so
RYNOCRAWL_API_URL names the service by its address.
"""

from __future__ import annotations

import io
import signal
import sys

from .errors import ToolError
from .handoff import close_at_exit
from .modes import mode_of, profile, self_test
from .service_api import read_service
from .settings import setting_errors
from .state import PROFILE
from .stdio import serve
from .tokens import login


def main(argv):
    mode = mode_of(argv[1:])
    if mode is None:
        print(__doc__, file=sys.stderr)
        return 2
    errors = setting_errors(mode)
    if errors:
        for e in errors:
            print(f"rynocrawl-mcp: {e}", file=sys.stderr)
        if mode == "server":
            print("rynocrawl-mcp: run it once with connect to save a connection instead.", file=sys.stderr)
        return 2
    if mode == "login":
        return login()
    if mode == "self-test":
        try:
            return self_test()
        except ToolError as e:
            print(f"FAIL  {e}")
            return 1
    profile(mode, argv[-1])
    if not PROFILE["browser_only"]:
        read_service()
    # A byte of stdin that is not UTF-8 is carried through as a lone surrogate, which
    # serve() answers as a parse error for its line; decoded strictly, it ends the process.
    if isinstance(sys.stdin, io.TextIOWrapper):
        sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape")
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    # A host that stops the process with SIGTERM gets the same close as one that ends stdin.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve(sys.stdin, sys.stdout)
    finally:
        close_at_exit()
    return 0
