#!/usr/bin/env python3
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
  ./mcp/server.py               # MCP server on stdio, every tool, the token in the macOS keychain
  ./mcp/server.py --token-file ~/.config/rynocrawl-session.token   # every tool, the token from a file
  ./mcp/server.py --self-test   # after a change to the service's API: every field still accepted?
  ./mcp/server.py --login       # cache the session token in the keychain, one op read
  ./mcp/server.py --browser-only --token-file ~/.config/rynocrawl-session.token
  ./mcp/server.py --browser-only --relay http://127.0.0.1:3011

Settings come from the environment. A mode that is missing a required setting
exits with an error that names it, and no addresses are built in.
  RYNOCRAWL_API_URL            the /v2 API                     the server, --self-test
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
backend gets no search tool. How long a call waits comes from those limits,
and a session reply's own. No wait here copies a service setting.

The service's API refuses a host name its API_HOSTS does not list, so
RYNOCRAWL_API_URL names the service by its address.
"""

from __future__ import annotations

import importlib.util
import io
import signal
import sys
from pathlib import Path

# The client's code is the rynocrawl_mcp directory beside this file. A deploy copies
# the two together, and may give this file another name. python3 -I leaves this file's
# directory off sys.path, so the package is loaded by its own path, found from this
# file's real one. Its modules are found in the package's directory alone. Nothing in
# the working directory or on sys.path can stand in for any of them.
PACKAGE = "rynocrawl_mcp"


def package():
    """The rynocrawl_mcp package from the directory beside this file, and from no other."""
    where = Path(__file__).resolve().parent / PACKAGE
    loaded = sys.modules.get(PACKAGE)
    if loaded is not None:
        if getattr(loaded, "__path__", None) != [str(where)]:
            sys.exit(f"rynocrawl-mcp: {PACKAGE} is already loaded from somewhere other than {where}.")
        return loaded
    init = where / "__init__.py"
    spec = importlib.util.spec_from_file_location(PACKAGE, init, submodule_search_locations=[str(where)])
    if not init.is_file() or spec is None or spec.loader is None:
        sys.exit(
            f"rynocrawl-mcp: {where} is missing. The client is this file and that directory, copied together."
        )
    # The one file never wrote bytecode, and a run writes none beside the package either,
    # so a deploy finds only the files it copied.
    sys.dont_write_bytecode = True
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


package()

from rynocrawl_mcp.errors import ToolError
from rynocrawl_mcp.handoff import close_at_exit
from rynocrawl_mcp.modes import mode_of, profile, self_test
from rynocrawl_mcp.service_api import read_service
from rynocrawl_mcp.settings import SELF_TEST, setting_errors
from rynocrawl_mcp.state import PROFILE
from rynocrawl_mcp.stdio import serve
from rynocrawl_mcp.tokens import login

# tests/api_test.py reads the --self-test bodies from this file, as `from server import SELF_TEST`.
__all__ = ["SELF_TEST", "main"]


def main(argv):
    mode = mode_of(argv[1:])
    if mode is None:
        print(__doc__, file=sys.stderr)
        return 2
    errors = setting_errors(mode)
    if errors:
        for e in errors:
            print(f"rynocrawl-mcp: {e}", file=sys.stderr)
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


if __name__ == "__main__":
    sys.exit(main(sys.argv))
