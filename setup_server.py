#!/usr/bin/env python3
"""Let agents on this machine or another one use the service that compose.yaml runs.

    python3 -I setup_server.py [--address IP] [--from NET ...] [--links-from NET ...] [--new-token]

Run it from the checkout, on the machine that runs Docker. It turns on browser sessions and
the handoff, lets one token use them and the API over TLS, writes the settings to a block of
its own in .env and restarts the service. It prints a string for the MCP client's `connect`,
which carries the address, the server's key and the token. On a terminal it asks for what
the options leave out.

SESSION_SOURCES and HANDOFF_SOURCES take addresses as the container sees them, and how
Docker presents a connection from this machine differs between installations. So the
service first starts with SESSION_SOURCES unset, which refuses every caller, and the
refusal names the address it saw.

If a step fails, .env is put back and the service starts with it again. Another run for the
same address keeps the token, so agents that are connected stay connected.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import ipaddress
import os
import re
import secrets
import shlex
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "mcp"))  # -I leaves the checkout off sys.path

from rynocrawl_mcp.connect import Failed, ask as ask_service
from rynocrawl_mcp.connection import Connection
from rynocrawl_mcp.settings import VERSION

ENV_FILE = ROOT / ".env"

AGENT = "agent"  # the token's name in SESSION_CALLERS, API_CALLERS and HANDOFF_CALLERS
SESSION_PORT, HANDOFF_PORT = 3010, 3011  # as compose.agent.yaml publishes them
CLIENT = f'"git+https://github.com/PacketPalantir/rynocrawl@v{VERSION}#subdirectory=mcp"'

BEGIN = "# setup_server.py wrote this block and replaces it when it runs again."
END = "# The end of setup_server.py's block."
SETTINGS = (
    "COMPOSE_FILE",
    "RYNOCRAWL_ADDRESS",
    "SESSION_PORT",
    "SESSION_CALLERS",
    "SESSION_SOURCES",
    "API_CALLERS",
    "HANDOFF_PORT",
    "HANDOFF_URL",
    "HANDOFF_SOURCES",
    "HANDOFF_CALLERS",
)


# -- what the user gives ------------------------------------------------------


def address(text):
    """An IPv4 address a client can connect to."""
    try:
        given = ipaddress.IPv4Address(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an IPv4 address") from None
    if given.is_unspecified or given.is_multicast:
        raise argparse.ArgumentTypeError(f"{text} is not an address to connect to")
    return given


def network(text):
    try:
        return ipaddress.ip_network(text, strict=False)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an address or a network") from None


def networks(text):
    if not text.split():
        raise argparse.ArgumentTypeError("give at least one address or network")
    return [network(entry) for entry in text.split()]


def ask(question, read, default=""):
    while True:
        try:
            return read(input(question).strip() or default)
        except argparse.ArgumentTypeError as exc:
            print(exc)


def options(argv):
    """The options, with a question on a terminal for each one that is needed and missing."""
    parser = argparse.ArgumentParser(description="Let agents on this machine or another one use rynocrawl.")
    parser.add_argument(
        "--address",
        type=address,
        help="this machine's address, as your agent's machine reaches it (127.0.0.1: this machine only)",
    )
    parser.add_argument(
        "--from",
        dest="machines",
        type=network,
        nargs="+",
        metavar="NET",
        help="the machines your agents run on, as addresses or networks; needed unless --address is loopback",
    )
    parser.add_argument(
        "--links-from",
        dest="devices",
        type=network,
        nargs="+",
        metavar="NET",
        help="the devices you open handoff links on, when they are not the machines of --from",
    )
    parser.add_argument(
        "--new-token", action="store_true", help="make a new token, which disconnects every agent"
    )
    given = parser.parse_args(argv)
    asking = sys.stdin.isatty()
    if given.address is None:
        given.address = address("127.0.0.1")
        if asking:
            print("Which address of this machine will your agent connect to?")
            print("Press Enter if your agent runs on this machine too.")
            given.address = ask("Address [127.0.0.1]: ", address, "127.0.0.1")
    if given.address.is_loopback:
        if given.machines or given.devices:
            parser.error(
                "only this machine can reach a loopback --address: leave out --from and --links-from"
            )
        return given
    if given.machines is None:
        if not asking:
            parser.error("--address is not loopback, so --from is needed: the machines your agents run on")
        print("Which machines do your agents run on? Give their addresses or networks, such as")
        print("192.0.2.30 or 192.0.2.0/24.")
        given.machines = ask("Machines: ", networks)
        if given.devices is None:
            print("Which devices do you open handoff links on? An agent that can open its own links can")
            print("take a handoff meant for you, so leave its machine out when it is not your own.")
            given.devices = ask(
                "Devices [the same machines]: ", lambda text: networks(text) if text else given.machines
            )
    return given


# -- .env ------------------------------------------------------------------


def outside_block(text):
    """.env's text without the block an earlier run wrote. Stops at a setting of the
    block's that is also set outside it, because the two would contradict each other."""
    if (BEGIN in text) != (END in text):
        raise Failed(f"{ENV_FILE} holds only one end of this command's block. Remove what is left of it.")
    text = re.sub(re.escape(BEGIN) + r"\n.*?" + re.escape(END) + r"\n?", "", text, flags=re.DOTALL)
    set_here = re.findall(r"^\s*(?:export\s+)?(\w+)\s*=", text, flags=re.MULTILINE)
    if taken := [name for name in SETTINGS if name in set_here]:
        raise Failed(
            f"{ENV_FILE} already sets {', '.join(taken)}, which this command writes. Remove those lines "
            "and run it again, or finish by hand with docs/browser-sessions.md."
        )
    return text


def write_env(own_lines, settings):
    if own_lines and not own_lines.endswith("\n"):
        own_lines += "\n"
    lines = [BEGIN, *(f"{name}={value}" for name, value in settings.items()), END]
    ENV_FILE.write_text(own_lines + "\n".join(lines) + "\n", encoding="utf-8")


def compose_files():
    """COMPOSE_FILE's value. Setting it turns off Compose's own search for an override
    file, so one that exists is named."""
    overrides = [n for n in ("compose.override.yaml", "compose.override.yml") if (ROOT / n).exists()]
    return os.pathsep.join(["compose.yaml", "compose.agent.yaml", *overrides])


def token_kept(text, at):
    """The hash of the token an earlier run made for this address, from its block in .env's
    text, or None. The token itself is kept nowhere on this machine."""
    before = re.search(rf"^SESSION_CALLERS={AGENT}:act:([0-9a-f]{{64}})$", text, flags=re.MULTILINE)
    same = re.search(rf"^RYNOCRAWL_ADDRESS={re.escape(str(at))}$", text, flags=re.MULTILINE)
    return before[1] if BEGIN in text and before and same else None


# -- the service --------------------------------------------------------------


def compose(*args, errors=None):
    """What docker compose prints for args. Its errors go to the terminal, or to errors."""
    done = subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, stdout=subprocess.PIPE, stderr=errors, text=True, check=False
    )
    if done.returncode:
        raise Failed(f"docker compose {args[0]} failed. {done.stderr or ''}".strip())
    return done.stdout.strip()


def start():
    """Start the service with .env as it is now, and wait until it is healthy."""
    try:
        compose("up", "-d", "--wait")
    except Failed as exc:
        last = ""
        with contextlib.suppress(Failed):  # Docker itself may be what failed
            last = compose("logs", "--no-log-prefix", "--tail", "1", "rynocrawl")
        raise Failed(f"{exc}\n{last}".strip()) from None


def service(option):
    """What service.py prints for option, run inside the container."""
    command = ("python", "-I", "/app/service.py", option)
    return compose("exec", "-T", "-u", "10001", "rynocrawl", *command, errors=subprocess.PIPE)


def session_port(at, pin, token=None):
    """(status, reply) of GET /sessions on the session port, from its pinned key alone."""
    try:
        return ask_service(f"https://{at}:{SESSION_PORT}", pin, "/sessions", token)
    except Failed as exc:
        raise Failed(
            f"The service is running, and its session port cannot be reached. {exc} "
            "Another program may be using the port."
        ) from None


def address_seen(at, pin):
    """The address a connection from this machine to at arrives from, which the service
    names when SESSION_SOURCES refuses it."""
    status, reply = session_port(at, pin)
    with contextlib.suppress(ValueError, IndexError):
        if status == 403:
            return ipaddress.ip_address(str(reply.get("error")).split()[0])
    raise Failed(f"The session port gave an answer this command does not know: {status} {reply}")


# -- the steps ----------------------------------------------------------------


def listed(nets):
    return " ".join(str(net) for net in nets)


def turn_on(own_lines, given, digest, token):
    """Start the service with everything on. The session key's pin."""
    settings = {
        "COMPOSE_FILE": compose_files(),
        "RYNOCRAWL_ADDRESS": given.address,
        "SESSION_PORT": SESSION_PORT,
        "SESSION_CALLERS": f"{AGENT}:act:{digest}",
    }
    print("Starting the service with its session port, to see how Docker presents this machine.")
    write_env(own_lines, settings)
    start()
    pin = service("--tls-pin")
    seen = address_seen(given.address, pin)
    if not given.address.is_loopback and seen != given.address:
        raise Failed(
            f"Docker hides the addresses that machines connect from: this one arrived as {seen}. "
            "SESSION_SOURCES and HANDOFF_SOURCES could not tell yours from any other on the network. "
            "Run this again with 127.0.0.1, or read docs/configuration.md#api before you set it up by hand."
        )
    settings |= {
        "SESSION_SOURCES": listed(given.machines or [seen]),
        "API_CALLERS": AGENT,
        "HANDOFF_PORT": HANDOFF_PORT,
        "HANDOFF_URL": f"https://{given.address}:{HANDOFF_PORT}",
        "HANDOFF_SOURCES": listed(given.devices or given.machines or [seen]),
        "HANDOFF_CALLERS": AGENT,
    }
    print("Starting it again with everything on.")
    write_env(own_lines, settings)
    start()
    if token and given.address.is_loopback:
        status, reply = session_port(given.address, pin, token)
        if status != 200:
            raise Failed(f"The service refused the token this command made: {status} {reply}")
    return pin


def report(given, pin, token):
    if given.address.is_loopback:
        server = shlex.quote(str(ROOT / "mcp" / "server.py"))
        where, client = "Run this here", f"python3 -I {server} connect"
    else:
        where, client = (
            "On the machine your agent runs on, with uv installed, run",
            f"uvx --from {CLIENT} rynocrawl-mcp connect",
        )
    if token is None:
        print("\nDone. Agents that were connected stay connected. To connect another one, use the string")
        print("from before, or make a new one with --new-token, which disconnects the others.")
        return
    string = Connection(str(given.address), SESSION_PORT, pin, token).string()
    print(f"""
Done. {where}:

  {client}

Paste this when it asks:

  {string}

Keep the string as you keep a password. Whoever has it, on a machine you allowed, can use
this browser as your agent does. It is not saved here.
""")


def main(argv):
    if sys.version_info < (3, 11):
        sys.exit("setup_server.py needs Python 3.11 or later, as the MCP client does.")
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)  # in order with what docker prints, in a pipe too
    given = options(argv)
    before = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else None
    try:
        own_lines = outside_block(before or "")
    except Failed as exc:
        sys.exit(str(exc))
    token = None
    digest = None if given.new_token else token_kept(before or "", given.address)
    if digest is None:
        token = secrets.token_hex(32)
        digest = sha256(token.encode()).hexdigest()
    try:
        pin = turn_on(own_lines, given, digest, token)
    except (Failed, OSError, KeyboardInterrupt) as exc:
        if before is None:
            ENV_FILE.unlink(missing_ok=True)
        else:
            ENV_FILE.write_text(before, encoding="utf-8")
        print(
            f"\n{str(exc) or 'Interrupted.'}\n\nPutting .env back and starting the service with it.",
            file=sys.stderr,
        )
        try:
            start()
        except (Failed, OSError) as again:
            print(again, file=sys.stderr)
        return 1
    report(given, pin, token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
