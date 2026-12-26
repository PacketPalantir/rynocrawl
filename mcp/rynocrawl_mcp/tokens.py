"""The session token: from the macOS keychain, or from a file with --token-file. Behind a
relay the client holds none. --login reads it from the vault once into the keychain."""

from __future__ import annotations

import os
import re
import subprocess
import sys

from .errors import ToolError
from .settings import KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, KEYCHAIN_TOOL, SESSION_TOKEN_REF, TOKEN_RE
from .state import PROFILE, _browser


def session_token():
    if _browser["token"]:
        return _browser["token"]
    if PROFILE["token_file"]:
        return file_token(PROFILE["token_file"])
    if not os.path.exists(KEYCHAIN_TOOL):
        raise ToolError(
            "This host has no macOS keychain to read the session token from. Tell the user: "
            "start the client with --token-file and a 0600 file holding the token."
        )
    try:
        res = subprocess.run(
            [
                KEYCHAIN_TOOL,
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ToolError(f"Could not read the keychain ({e}).") from None
    token = res.stdout.strip()
    if res.returncode != 0 or not token:
        raise ToolError(
            f"The browser session token is not in this host's keychain (service "
            f"{KEYCHAIN_SERVICE}). Tell the user: `server.py --login` puts it there, "
            "one op read; then browser_open works."
        )
    _browser["token"] = token
    return token


def file_token(path):
    """The token from a 0600 file, read again at each call, as the API key's file is. A new
    token needs no restart, and no call is spent on finding the old one refused."""
    try:
        with open(path, encoding="ascii") as f:
            token = f.read().strip()
    except (OSError, UnicodeError) as e:
        # This error names the option and never quotes its value, in case a token was given
        # in place of the path. An OSError's own text quotes the path, and is left out.
        why = getattr(e, "strerror", None) or type(e).__name__
        raise ToolError(
            f"Could not read the browser session token from the file --token-file names ({why}). "
            "Tell the user: it is written there when the token is made. If `connect` has saved "
            "another service since this client started, restart the client."
        ) from None
    if not TOKEN_RE.fullmatch(token):
        raise ToolError(f"{path} does not hold a session token (64 hex characters). Tell the user.")
    return token


def login(out=sys.stdout):
    """Read the session token from the vault once and keep it in the keychain."""
    try:
        # op from PATH, as every op call here; the reference was checked as op:// by main().
        res = subprocess.run(
            ["op", "read", SESSION_TOKEN_REF],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"FAIL  op read: {e}", file=out)
        return 1
    token = res.stdout.strip()
    if res.returncode != 0 or not re.fullmatch(r"[0-9a-f]{64}", token):
        print(f"FAIL  op read did not return the token: {res.stderr.strip()[:200]}", file=out)
        return 1
    # security -i reads its commands on stdin, so the token is never on argv. -T lets
    # /usr/bin/security read it back without a keychain dialog. KEYCHAIN_SERVICE was
    # checked against SETTINGS, so it cannot break the command line.
    cmd = (
        f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} "
        f"-l 'rynocrawl browser session ({KEYCHAIN_ACCOUNT})' -T {KEYCHAIN_TOOL} -w {token}\n"
    )
    res = subprocess.run([KEYCHAIN_TOOL, "-i"], input=cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        print(f"FAIL  security could not store it: {res.stderr.strip()[:200]}", file=out)
        return 1
    _browser["token"] = None
    if session_token() != token:
        print("FAIL  the keychain does not hold what was stored", file=out)
        return 1
    print(f"ok    token cached in the keychain ({len(token)} bytes)", file=out)
    return 0
