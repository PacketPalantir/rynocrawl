"""The saved connection to a service: the string setup_server.py prints, the files `connect`
keeps it in, and a start that reads them.

launch.py calls use() before any module reads the settings from the environment, so this
module imports none of the others.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
from pathlib import Path
from typing import NamedTuple

FOLDER = Path.home() / ".config" / "rynocrawl"
# RYNOCRAWL_* settings, one NAME=value a line. A user may add others, such as
# RYNOCRAWL_SECRET_VAULT.
SETTINGS_FILE = FOLDER / "settings"
# The certificate the user's browser must trust to open a handoff link.
AUTHORITY_FILE = FOLDER / "handoff-ca.pem"

# Each of these names a service, so a client given one never reads the saved connection.
ADDRESSES = ("RYNOCRAWL_API_URL", "RYNOCRAWL_SESSION_URL")

STRING = re.compile(r"rynocrawl:([0-9a-z.-]{1,253}):([0-9]{1,5}):([A-Za-z0-9_-]{43}):([0-9a-f]{64})")


class Connection(NamedTuple):
    """Where a service's session port is, the pin of its key, and a token it takes."""

    host: str
    port: int
    pin: str  # sha256// and base64, as RYNOCRAWL_SESSION_PIN takes it
    token: str

    @property
    def url(self) -> str:
        return f"https://{self.host}:{self.port}"

    def string(self) -> str:
        """The connection as one string to paste. It holds the token."""
        key = self.pin.removeprefix("sha256//").rstrip("=").replace("+", "-").replace("/", "_")
        return f"rynocrawl:{self.host}:{self.port}:{key}:{self.token}"


def parse(text: str) -> Connection | None:
    """The connection a pasted string names, or None when it is not one whole string."""
    found = STRING.fullmatch(text.strip())
    if not found:
        return None
    host, port, key, token = found.groups()
    try:
        pin = base64.b64encode(base64.urlsafe_b64decode(key + "=")).decode("ascii")
    except binascii.Error:
        return None
    return Connection(host, int(port), "sha256//" + pin, token) if 0 < int(port) < 65536 else None


def token_file(url: str, pin: str) -> Path:
    """The file that holds the token for the service at url with the key pin names. A running
    client keeps its url and pin and reads the token again at each call. A name shared between
    services would have it send one service's token to another."""
    return FOLDER / f"token-{hashlib.sha256(f'{url} {pin}'.encode()).hexdigest()[:16]}"


def write_private(path: Path, text: str) -> None:
    """Write a file that only its owner can read, in one step, so that a client starting
    meanwhile reads the old file or the new one."""
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    new.replace(path)


def save(connection: Connection) -> None:
    """Keep the connection for later starts, and delete the token of the one it replaces.
    Settings a user added to the file stay."""
    FOLDER.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = {
        "RYNOCRAWL_SESSION_URL": connection.url,
        "RYNOCRAWL_SESSION_PIN": connection.pin,
        # A person ran connect, so a person can open a handoff's link.
        "RYNOCRAWL_HANDOFF": "on",
    }
    lines = SETTINGS_FILE.read_text(encoding="utf-8").splitlines() if SETTINGS_FILE.exists() else []
    kept = [line for line in lines if line.partition("=")[0].strip() not in settings]
    token = token_file(connection.url, connection.pin)
    # The token is there before the settings lead a client to it.
    write_private(token, connection.token + "\n")
    write_private(SETTINGS_FILE, "\n".join([*(f"{k}={v}" for k, v in settings.items()), *kept]) + "\n")
    for old in FOLDER.glob("token-" + "[0-9a-f]" * 16):
        if old != token:
            old.unlink(missing_ok=True)


def use(argv: list[str]) -> list[str]:
    """The arguments to run with. A client started with none, and with no service named in its
    environment, takes both from the saved connection. The environment wins over the file."""
    if len(argv) > 1 or any(os.environ.get(name) for name in ADDRESSES) or not SETTINGS_FILE.exists():
        return argv
    saved = {}
    for line in SETTINGS_FILE.read_text(encoding="utf-8").splitlines():
        name, equals, value = line.partition("=")
        if equals and name.strip().startswith("RYNOCRAWL_"):
            saved[name.strip()] = value.strip()
    for name, value in saved.items():
        os.environ.setdefault(name, value)
    token = token_file(saved.get("RYNOCRAWL_SESSION_URL", ""), saved.get("RYNOCRAWL_SESSION_PIN", ""))
    return [*argv, "--token-file", str(token)]
