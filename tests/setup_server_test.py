"""setup_server.py, the command that lets an agent use the service, and the MCP client's
connect, against the real service. Run inside the image, as every service test is:

    tests/run.sh . tests/setup_server_test.py

The image has no Docker, so bin/docker stands in for it: compose_stand_in.py runs
service.py with the settings .env holds. It publishes no ports, so compose.agent.yaml is
only read here. The command runs from a copy of the checkout's files, with a home directory
of its own.
"""

import asyncio
import contextlib
import importlib.util
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parent
sys.path.insert(0, str(HERE))
from harness import Fail, expect

ENTRY = os.environ.get("SERVICE_FILE", "/app/service.py")


async def ended(command):
    """(exit status, output) of a process being started, once it ends."""
    proc = await command
    out, _ = await asyncio.wait_for(proc.communicate(), 120)
    return proc.returncode, out.decode()


class Machine:
    """A Docker host: a checkout whose path has a space, a home directory, and docker's
    stand-in on PATH."""

    def __init__(self, root):
        self.root = Path(root)
        self.checkout = self.root / "a checkout"
        self.home = self.root / "home"
        self.env_file = self.checkout / ".env"
        self.checkout.mkdir()
        self.home.mkdir()
        for name in ("setup_server.py", "compose.yaml", "compose.agent.yaml"):
            shutil.copy(CHECKOUT / name, self.checkout)
        shutil.copytree(CHECKOUT / "mcp", self.checkout / "mcp")
        env = {
            "PATH": "%s:/usr/local/bin:/usr/bin:/bin" % (HERE / "bin"),
            "HOME": str(self.home),
            "SERVICE_FILE": ENTRY,
            "SERVICE_HOME": os.environ.get("HOME", "/tmp"),
            "STAND_IN_DIR": str(self.root),
        }
        self.how: dict[str, Any] = {
            "cwd": self.checkout,
            "env": env,
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }

    async def setup(self, *options):
        """(exit status, what it printed) of setup_server.py with options."""
        command = asyncio.create_subprocess_exec(
            sys.executable, "-I", "setup_server.py", *options, **self.how
        )
        return await ended(command)

    async def compose(self, *args):
        """(exit status, what it printed) of docker compose with args."""
        return await ended(asyncio.create_subprocess_exec("docker", "compose", *args, **self.how))

    def settings(self):
        lines = self.env_file.read_text().splitlines()
        return dict(line.split("=", 1) for line in lines if not line.startswith("#"))


@contextlib.asynccontextmanager
async def machine():
    with tempfile.TemporaryDirectory() as root:
        m = Machine(root)
        try:
            yield m
        finally:
            await m.compose("down")


def module(m):
    """setup_server.py from m's checkout, imported with m's home directory."""
    spec = importlib.util.spec_from_file_location("setup_server", m.checkout / "setup_server.py")
    if spec is None or spec.loader is None:
        raise Fail("setup_server.py cannot be imported")
    loaded: Any = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"HOME": str(m.home)}):
        spec.loader.exec_module(loaded)
    return loaded


async def client(m, *args, said=b""):
    """(exit status, output) of the MCP client in m's home directory, with no settings."""
    how = {**m.how, "env": {"HOME": str(m.home), "PATH": "/usr/bin:/bin"}, "stdin": asyncio.subprocess.PIPE}
    server = str(m.checkout / "mcp" / "server.py")
    proc = await asyncio.create_subprocess_exec(sys.executable, "-I", server, *args, **how)
    out, _ = await asyncio.wait_for(proc.communicate(said), 90)
    return proc.returncode, out.decode()


async def t_loopback():
    """From nothing to a handoff link: the server's command prints a string, connect takes it,
    and the client then needs no settings. A second run keeps the token."""
    async with machine() as m:
        m.env_file.write_text("CAMOUFOX_TIMEZONE=Europe/London")  # no newline at its end
        rc, said = await m.setup()
        expect(rc == 0, "exit %s: %s" % (rc, said))
        string = re.search(r"rynocrawl:127\.0\.0\.1:3010:\S+", said)
        if string is None:
            raise Fail("it printed no string: %s" % said)
        run = re.search(r"python3 -I .* connect", said)
        command = ["python3", "-I", str(m.checkout / "mcp" / "server.py"), "connect"]
        expect(run and shlex.split(run[0]) == command, "a shell cannot run its command: %s" % said)
        token = string[0].rpartition(":")[2]
        expect(token not in m.env_file.read_text(), "the token was saved on the server")
        got = m.settings()
        expect(got["CAMOUFOX_TIMEZONE"] == "Europe/London", "the user's own setting changed: %s" % got)
        expect(got["SESSION_SOURCES"] == got["HANDOFF_SOURCES"] == "127.0.0.1", "sources: %s" % got)
        expect(got["COMPOSE_FILE"] == "compose.yaml:compose.agent.yaml", "COMPOSE_FILE: %s" % got)

        rc, out = await client(m, "connect", said=string[0].encode() + b"\n")
        expect(rc == 0 and token not in out, "connect: exit %s: %s" % (rc, out))
        saved = m.home / ".config" / "rynocrawl"
        modes = {f.name: "%o" % stat.S_IMODE(f.stat().st_mode) for f in saved.iterdir()}
        expect(
            len(modes) == 3
            and set(modes.values()) == {"600"}
            and {"settings", "handoff-ca.pem"} < set(modes),
            "connect saved %s" % modes,
        )
        ca = (saved / "handoff-ca.pem").read_text()
        expect(ca == (m.root / "data/handoff-tls/ca.pem").read_text(), "another certificate was saved")
        _, cert = await m.compose("exec", "rynocrawl", "--handoff-cert")
        fingerprint = re.search(r"\b(?:[0-9A-F]{2}:){31}[0-9A-F]{2}\b", cert)
        expect(fingerprint and fingerprint[0] in out, "the fingerprint is not the service's: %s" % out)

        replies = await conversation(m)
        expect("https://127.0.0.1:3011/h/" in replies["browser_handoff"], "no link: %s" % replies)
        # The image's network has no way out. The service took the call and says so.
        expect("did not answer the service" in replies["scrape"], "the scrape: %s" % replies["scrape"])

        rc, again = await m.setup()
        expect(rc == 0 and "rynocrawl:127" not in again, "a second run: exit %s: %s" % (rc, again))
        expect(m.settings() == got, "a second run changed the settings: %s" % m.settings())
        rc, again = await m.setup("--new-token")
        expect(rc == 0 and "rynocrawl:127" in again, "a new token: exit %s: %s" % (rc, again))
        rc, out = await client(m, "connect", said=string[0].encode() + b"\n")
        expect(rc == 1 and "does not know this token" in out, "the old token: exit %s: %s" % (rc, out))


async def conversation(m):
    """What each tool says to a client that has only the saved connection."""
    calls = [
        ("scrape", {"url": "http://93.184.215.14/"}),
        ("browser_open", {}),
        ("browser_handoff", {"reason": "a test"}),
        ("browser_close", {}),
    ]
    how = {**m.how, "env": {"HOME": str(m.home), "PATH": "/usr/bin:/bin"}, "stdin": asyncio.subprocess.PIPE}
    how["stderr"] = asyncio.subprocess.DEVNULL
    server = str(m.checkout / "mcp" / "server.py")
    proc = await asyncio.create_subprocess_exec(sys.executable, "-I", server, **how)
    if proc.stdin is None or proc.stdout is None:
        raise Fail("the client has no pipes")
    said = {}
    for n, (name, args) in enumerate(calls):
        call = {
            "jsonrpc": "2.0",
            "id": n,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
        proc.stdin.write(json.dumps(call).encode() + b"\n")
        line = await asyncio.wait_for(proc.stdout.readline(), 60)
        if not line:
            raise Fail("the client ended before it answered %s" % name)
        said[name] = json.loads(line)["result"]["content"][0]["text"]
    proc.stdin.close()
    await asyncio.wait_for(proc.wait(), 30)
    return said


async def t_refused_by_the_service():
    """A setting the service refuses beside the new ones: the reason is shown, .env is as it
    was, and the service runs."""
    async with machine() as m:
        before = "UNATTENDED_CALLERS=127.0.0.0/8\n"
        m.env_file.write_text(before)
        rc, said = await m.setup()
        expect(rc == 1, "exit %s: %s" % (rc, said))
        expect("HANDOFF_SOURCES holds 127.0.0.1/32 and UNATTENDED_CALLERS" in said, "no reason: %s" % said)
        expect(m.env_file.read_text() == before, ".env was left as %s" % m.env_file.read_text())
        rc, out = await m.compose("exec", "rynocrawl", "--health")
        expect(rc == 0, "the service was not started again: %s" % out)


async def t_interrupted():
    """Ctrl-C: the command says so, .env is as it was, and the service is started with it."""
    async with machine() as m:
        setup = module(m)
        m.env_file.write_text("A=1\n")
        said = io.StringIO()
        with (
            mock.patch.object(setup, "service", side_effect=KeyboardInterrupt),
            mock.patch.object(setup, "start") as start,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(said),
        ):
            rc = setup.main([])
        expect(rc == 1 and "Interrupted." in said.getvalue(), "exit %s: %s" % (rc, said.getvalue()))
        expect(m.env_file.read_text() == "A=1\n", ".env was left as %s" % m.env_file.read_text())
        expect(start.call_count == 2, "the service was started %d times" % start.call_count)


async def t_lan():
    """An address on the network: each list holds what was given for it, and the agent's machine
    fetches the client with uvx. Where Docker hides addresses, nothing is turned on."""
    async with machine() as m:
        setup = module(m)
        pin = "sha256//" + "A" * 43 + "="
        base = ["--address", "192.0.2.10", "--from", "192.0.2.30", "198.51.100.7/24"]
        with (
            mock.patch.object(setup, "start"),
            mock.patch.object(setup, "service", return_value=pin),
            mock.patch.object(setup, "address_seen") as seen,
        ):
            seen.return_value = ipaddress.ip_address("192.0.2.10")
            given = setup.options(base)
            setup.turn_on("", given, "d" * 64, None)
            got = m.settings()
            expect(got["RYNOCRAWL_ADDRESS"] == "192.0.2.10", "address: %s" % got)
            expect(got["HANDOFF_URL"] == "https://192.0.2.10:3011", "HANDOFF_URL: %s" % got)
            expect(got["API_CALLERS"] == got["HANDOFF_CALLERS"] == "agent", "the grants: %s" % got)
            for name in ("SESSION_SOURCES", "HANDOFF_SOURCES"):
                expect(got[name] == "192.0.2.30/32 198.51.100.0/24", "%s: %s" % (name, got))
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                setup.report(given, pin, "e" * 64)
            string = "rynocrawl:192.0.2.10:3010:%s:%s" % ("A" * 43, "e" * 64)
            expect(string in printed.getvalue(), "the string: %s" % printed.getvalue())
            expect("uvx --from" in printed.getvalue(), "no uvx command: %s" % printed.getvalue())

            setup.turn_on("", setup.options([*base, "--links-from", "192.0.2.40"]), "d" * 64, None)
            expect(m.settings()["HANDOFF_SOURCES"] == "192.0.2.40/32", "--links-from: %s" % m.settings())

            # On a terminal, each list is asked for, and Enter gives the second one the first's.
            for devices, want in (("192.0.2.41", "192.0.2.41/32"), ("", "192.0.2.30/32")):
                with (
                    mock.patch.object(setup.sys.stdin, "isatty", return_value=True),
                    mock.patch("builtins.input", side_effect=["192.0.2.30", devices]),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    setup.turn_on("", setup.options(["--address", "192.0.2.10"]), "d" * 64, None)
                got = m.settings()
                expect(got["SESSION_SOURCES"] == "192.0.2.30/32", "the machines typed: %s" % got)
                expect(got["HANDOFF_SOURCES"] == want, "the devices typed as %r: %s" % (devices, got))

            seen.return_value = ipaddress.ip_address("172.17.0.1")
            try:
                setup.turn_on("", given, "d" * 64, None)
            except setup.Failed as exc:
                expect("172.17.0.1" in str(exc), "the refusal does not name the address: %s" % exc)
            else:
                raise Fail("it was turned on where Docker hides addresses")
            expect("HANDOFF_PORT" not in m.settings(), "the handoff's settings were written")
        text = m.env_file.read_text()
        expect(setup.token_kept(text, "192.0.2.10") == "d" * 64, "the same address lost its token")
        expect(setup.token_kept(text, "192.0.2.11") is None, "another address kept the token")


async def t_env_file():
    """The block replaces an earlier one and leaves the user's lines alone. A setting of the
    block's outside it stops the command, and so does half a block."""
    async with machine() as m:
        setup = module(m)
        setup.write_env("A=1\n", {"SESSION_PORT": 1})
        m.env_file.write_text(m.env_file.read_text() + "B=2\n")
        expect(setup.outside_block(m.env_file.read_text()) == "A=1\nB=2\n", "the user's lines changed")
        for text in ("SESSION_PORT=3010\n", "export HANDOFF_URL = x\n", setup.BEGIN + "\nA=1\n"):
            try:
                setup.outside_block(text)
            except setup.Failed:
                continue
            raise Fail("%r was accepted" % text)
        setup.outside_block("# SESSION_PORT=3010\nMY_SESSION_PORT=1\n")
        (m.checkout / "compose.override.yaml").write_text("services: {}\n")
        expect(setup.compose_files().endswith("compose.override.yaml"), "the user's override file is ignored")


async def t_ports():
    """compose.agent.yaml publishes the ports the command writes, on loopback by default."""
    async with machine() as m:
        setup = module(m)
        published = re.findall(r'- "(.*)"', (m.checkout / "compose.agent.yaml").read_text())
        want = [
            "${RYNOCRAWL_ADDRESS:-127.0.0.1}:%d:%d" % (p, p) for p in (setup.SESSION_PORT, setup.HANDOFF_PORT)
        ]
        expect(published == want, "it publishes %s" % published)


TESTS = [
    ("loopback, from the first run to a link", t_loopback),
    ("a setting the service refuses", t_refused_by_the_service),
    ("Ctrl-C", t_interrupted),
    ("an address on the network", t_lan),
    (".env and its block", t_env_file),
    ("the ports", t_ports),
]


async def main():
    only = os.environ.get("ONLY")
    tests = [t for t in TESTS if not only or only in t[0]]
    failed = 0
    for name, test in tests:
        try:
            await test()
            print("ok    %s" % name, flush=True)
        except Exception as exc:
            failed += 1
            print("FAIL  %s: %s" % (name, exc), flush=True)
            if not isinstance(exc, Fail):
                traceback.print_exc()
    print("%d of %d failed" % (failed, len(tests)) if failed else "all %d passed" % len(tests))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
