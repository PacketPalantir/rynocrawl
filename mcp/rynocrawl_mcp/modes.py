"""The modes main() runs: which one the arguments ask for, the profile each serves with,
and rule 2's --self-test, which proves the service still takes every allowlisted field."""

from __future__ import annotations

import json
import os
import re
import sys

from .service_api import api, gate_refusal, key_refusal, v2_port
from .settings import HANDOFF, LOG, PATHS, SECRET_VAULT, SELF_TEST, SESSION_API
from .state import PROFILE


def browser_only(token_file=None, relay=None):
    """Run as another agent's browser client: its tools, and its token file or relay."""
    PROFILE.update(browser_only=True)
    if relay:
        PROFILE.update(relay=relay.rstrip("/"), resolve=False)
    else:
        PROFILE.update(token_file=os.path.expanduser(token_file))


# --- rule 2: the self-test ---------------------------------------------------


def self_test(out=sys.stdout):
    """Send each endpoint every allowlisted field plus one invalid value; nothing runs."""
    ok = True
    for endpoint, (body, invalid) in SELF_TEST.items():
        status, data = api("POST", PATHS[endpoint], body, timeout=30, port=v2_port())
        gate = gate_refusal(status, data, "RYNOCRAWL_API_URL") or key_refusal(status, data)
        if gate:  # every endpoint would be refused the same way
            print(f"FAIL  {endpoint}: {gate}", file=out)
            return 1
        details = data.get("details") if isinstance(data.get("details"), list) else []
        unknown = [k for d in details if d.get("code") == "unrecognized_keys" for k in d.get("keys", [])]
        other = [
            d
            for d in details
            if d.get("code") != "unrecognized_keys" and (d.get("path") or [None])[0] != invalid
        ]
        caught = any((d.get("path") or [None])[0] == invalid for d in details)
        if status == 400 and caught and not unknown and not other:
            print(f"ok    {endpoint}: {', '.join(k for k in body if k != invalid)} accepted", file=out)
            continue
        ok = False
        if unknown:
            print(f"FAIL  {endpoint}: rynocrawl no longer accepts {', '.join(unknown)}", file=out)
        for d in other:
            print(
                f"FAIL  {endpoint}: {'.'.join(map(str, d.get('path') or []))}: {d.get('message')}", file=out
            )
        if not caught:
            print(
                f"FAIL  {endpoint}: the invalid {invalid} was not reported (HTTP {status}: "
                f"{json.dumps(data)[:200]})",
                file=out,
            )
    print("All fields accepted." if ok else "Update ALLOW and SELF_TEST to match the service.", file=out)
    return 0 if ok else 1


# Each mode's arguments: the fixed ones, and whether a value follows them.
MODES = {
    "server": ((), False),
    "login": (("--login",), False),
    "self-test": (("--self-test",), False),
    "server-file": (("--token-file",), True),
    "token-file": (("--browser-only", "--token-file"), True),
    "relay": (("--browser-only", "--relay"), True),
}


def mode_of(args):
    """The mode the arguments ask for, or None for a usage error."""
    for mode, (fixed, valued) in MODES.items():
        if tuple(args[: len(fixed)]) == fixed and len(args) == len(fixed) + valued:
            if mode == "relay" and not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}/?", args[-1]):
                return None
            return mode
    return None


def profile(mode, value):
    """Set PROFILE for a serving mode, and say which tools are off."""
    if mode == "token-file":
        browser_only(token_file=value)
        return
    if mode == "relay":
        browser_only(relay=value)
        if HANDOFF:
            print(
                "rynocrawl-mcp: the handoff tools are never offered behind a relay, whatever "
                "RYNOCRAWL_HANDOFF says",
                file=LOG,
                flush=True,
            )
        return
    if mode == "server-file":
        PROFILE.update(token_file=os.path.expanduser(value))
    if not SESSION_API:
        off = "the browser tools are off: RYNOCRAWL_SESSION_URL is not set"
    elif not SECRET_VAULT:
        off = "browser_type_secret is off: RYNOCRAWL_SECRET_VAULT is not set"
    else:
        return
    print(f"rynocrawl-mcp: {off}", file=LOG, flush=True)
