"""`connect`: take the string setup_server.py printed, check that the service answers to it,
save it for later starts, and add this client to Claude Code."""

from __future__ import annotations

import getpass
import importlib.metadata
import json
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import connection
from .pinning import NoRedirect, PinMismatch, PinnedHTTPSHandler
from .settings import VERSION

NAME = "rynocrawl"
DOCS = "https://github.com/PacketPalantir/rynocrawl/blob/main/docs/configuration.md#the-ports-certificate"


class Failed(Exception):
    """A step that failed, with what to tell the user."""


def ask(url, pin, path, token=None):
    """(status, reply) of a GET on the session port. The key is checked against pin first, so
    nothing else ever gets the token."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(), PinnedHTTPSHandler(pin)
    )
    request = urllib.request.Request(url + path)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with opener.open(request, timeout=20) as reply:
            status, raw = reply.status, reply.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, PinMismatch):
            raise Failed(
                f"{url} answered with another key than the string names, and nothing was sent to it. "
                "Either the server made a new key, and setup_server.py prints a new string, or "
                "something else is answering in its place."
            ) from None
        raise Failed(f"{url} did not answer: {exc.reason}.") from None
    except OSError as exc:
        raise Failed(f"{url} did not answer: {exc}.") from None
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    return status, body if isinstance(body, dict) else {}


def check(to):
    """Stop unless the service at to takes its token, for the API and for sessions."""
    status, body = ask(to.url, to.pin, "/", to.token)
    if status == 200 and body.get("service") == "rynocrawl":
        return
    said = body.get("error") or f"HTTP {status}"
    if status == 401:
        raise Failed(
            "The server does not know this token. Run setup_server.py --new-token there, and use the "
            "string it prints."
        )
    if status == 403:
        raise Failed(
            f"The server refused: {said}. If that is this machine's address, run setup_server.py there "
            "again and give it the address too. Then run connect here again with the same string."
        )
    raise Failed(f"{to.url} answered, and not as rynocrawl {VERSION} does: {said}")


def start_command():
    """The command that starts this client again: uvx with the source it was installed from,
    or python3 with a checkout's server.py. rynocrawl publishes to no package index, so uvx is
    never given the name alone. It would run whatever package an index has under that name."""
    try:
        installed = importlib.metadata.distribution("rynocrawl-mcp")
    except importlib.metadata.PackageNotFoundError:
        return ["python3", "-I", str(Path(__file__).resolve().parent.parent / "server.py")]
    source = json.loads(installed.read_text("direct_url.json") or "{}")
    if not source.get("url"):
        raise Failed(
            "This client was installed by its name alone, and rynocrawl publishes to no package index. "
            "Nothing was saved. Run the command that setup_server.py printed, which names its source."
        )
    folder = f"#subdirectory={source['subdirectory']}" if source.get("subdirectory") else ""
    git = source.get("vcs_info")
    if git:
        at = git.get("requested_revision") or git["commit_id"]
        origin = f"git+{source['url']}@{at}{folder}"
    else:
        origin = f"rynocrawl-mcp @ {source['url']}{folder}"
    return ["uvx", "--from", origin, "rynocrawl-mcp"]


def add_to_claude(command):
    """Add the client to Claude Code, if it is here and the user says so. Whether it was added."""
    if not shutil.which("claude") or not sys.stdin.isatty():
        return False
    if input("Add it to Claude Code, for every project? [Y/n] ").strip().lower() not in ("", "y", "yes"):
        return False
    add = ["claude", "mcp", "add", "--scope", "user", NAME, "--", *command]
    if subprocess.run(add, check=False).returncode == 0:
        return True
    print(f"If {NAME} is there already, remove it with: claude mcp remove --scope user {NAME}")
    return False


def save_authority(to):
    """Save the certificate handoff links need, and say how to trust it."""
    status, body = ask(to.url, to.pin, "/session/handoff/authority", to.token)
    if status != 200 or not body.get("certificate"):
        return
    connection.write_private(connection.AUTHORITY_FILE, body["certificate"])
    print(f"""
To open handoff links, your browser must trust the server's certificate. It is valid for
{to.host} alone. Do this once on each device you open links on, then restart its browser.
  Certificate: {connection.AUTHORITY_FILE}
  SHA-256:     {body["fingerprint"]}""")
    if sys.platform == "darwin":
        keychain = "/Library/Keychains/System.keychain"
        print("On this Mac:")
        print(
            f"  sudo security add-trusted-cert -d -r trustRoot -k {keychain} "
            f"{shlex.quote(str(connection.AUTHORITY_FILE))}"
        )
    else:
        print(f"How: {DOCS}")


def connect():
    """Exit status 0 once the connection is saved."""
    try:
        if sys.stdin.isatty():
            text = getpass.getpass("Paste the string that setup_server.py printed (it stays hidden): ")
        else:
            text = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt):
        print("\nNothing was saved.")
        return 1
    to = connection.parse(text)
    if to is None:
        print("That is not a whole connection string. It starts with rynocrawl: and has no spaces.")
        return 1
    try:
        command = start_command()
        check(to)
        connection.save(to)
        print(f"Connected to {to.url}. The connection is saved in {connection.FOLDER}.")
        if not add_to_claude(command):
            print(f"To add it to an MCP client, give it this command:\n  {shlex.join(command)}")
        save_authority(to)
    except Failed as exc:
        print(exc)
        return 1
    return 0
