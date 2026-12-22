"""The handoff's settings and its View interface (service/rynocrawl/handoff_settings.py
and handoff_view.py). A handoff's life and its door are in tests/handoff_door_test.py.

Each case imports the module in a child, python -I with the case's settings as
its whole environment, since a bad setting stops the service at import. Run
inside the image, as every service test is:

    tests/run.sh . tests/handoff_test.py
    IMAGE=rynocrawl-test:h0-vnc tests/run.sh . tests/handoff_test.py

HANDOFF_VNC=on starts in the -vnc image and stops in the default one, naming
the variant. Each image proves its own half.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import ssl
import sys
import traceback

ENTRY = os.environ.get("SERVICE_FILE", "/app/service.py")
SERVICE_DIR = os.path.dirname(os.path.abspath(ENTRY))
sys.path.insert(0, SERVICE_DIR)

# Read with this test's own settings, which set no HANDOFF_*.
from rynocrawl import handoff, handoff_view

# The child prints the settings as the module parsed them.
READ = """
import json, sys
sys.path.insert(0, sys.argv[1])
from rynocrawl import handoff as h
print(json.dumps({
    "port": h.HANDOFF_PORT,
    "url": list(h.HANDOFF_URL) if h.HANDOFF_URL else None,
    "sources": [str(n) for n in h.HANDOFF_SOURCES],
    "callers": list(h.HANDOFF_CALLERS),
    "vnc": h.HANDOFF_VNC,
    "browse_posts": h.HANDOFF_BROWSE_POSTS,
    "tls": [h.HANDOFF_TLS, h.HANDOFF_TLS_CERT, h.HANDOFF_TLS_KEY],
    "lifetimes": [h.HANDOFF_OPEN_S, h.HANDOFF_IDLE_S, h.HANDOFF_TTL_S],
    "vnc_max": h.HANDOFF_VNC_MAX,
}))
"""

# The settings a port needs, all good.
GOOD = {
    "HANDOFF_PORT": "3011",
    "HANDOFF_URL": "https://192.0.2.74:3011",
    "HANDOFF_SOURCES": "192.0.2.0/24 198.51.100.30",
    "HANDOFF_CALLERS": "claude-code hermes",
}


class Fail(Exception):
    pass


def expect(cond, what):
    if not cond:
        raise Fail(what)


async def child(settings):
    """(exit status, the settings read or None, stderr) of an import under settings."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}
    env.update(settings)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        READ,
        SERVICE_DIR,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    read = json.loads(out) if proc.returncode == 0 else None
    return proc.returncode, read, err.decode()


async def started(settings):
    code, read, err = await child(settings)
    expect(code == 0, "%s stopped the import (exit %s): %s" % (settings, code, err.strip()[-500:]))
    return read


async def stopped(settings, *words):
    """The import stopped, and its last line holds each of words."""
    code, _, err = await child(settings)
    last = (err.strip().splitlines() or [""])[-1]
    expect(code == 1, "%s: exit %s, wanted 1: %s" % (settings, code, err.strip()[-500:]))
    for word in words:
        expect(word in last, "%s: the line does not say %r: %s" % (settings, word, last))


async def t_unset(_):
    read = await started({})
    want: dict[str, object] = {
        "port": 0,
        "url": None,
        "sources": [],
        "callers": [],
        "vnc": False,
        "browse_posts": False,
        "tls": [True, None, None],
        # The plan's lifetimes: 600 s unopened, 180 s idle, 900 s in all.
        "lifetimes": [600, 180, 900],
        "vnc_max": 1,
    }
    expect(read == want, "with nothing set: %s" % read)


async def t_good(_):
    read = await started({**GOOD, "HANDOFF_BROWSE_POSTS": "on"})
    expect(read["port"] == 3011, "port: %s" % read)
    expect(read["url"] == ["https://192.0.2.74:3011", "192.0.2.74:3011"], "url: %s" % read)
    expect(read["sources"] == ["192.0.2.0/24", "198.51.100.30/32"], "sources: %s" % read)
    expect(read["callers"] == ["claude-code", "hermes"], "callers: %s" % read)
    expect(read["browse_posts"] is True, "browse posts: %s" % read)


async def t_port(_):
    for bad in ("abc", "-1", "65536", "3011.5"):
        await stopped({**GOOD, "HANDOFF_PORT": bad}, "HANDOFF_PORT", repr(bad))


async def t_required(_):
    for name in ("HANDOFF_URL", "HANDOFF_SOURCES", "HANDOFF_CALLERS"):
        for gone in ("", " "):
            await stopped({**GOOD, name: gone}, "HANDOFF_PORT is set", name)
    # Without the port they are not needed, and each is still checked.
    await started({"HANDOFF_CALLERS": "hermes"})
    await stopped({"HANDOFF_CALLERS": "Hermes"}, "HANDOFF_CALLERS", "'Hermes'")


async def t_url_forms(_):
    cases = {
        "https://192.0.2.74:3011/": ["https://192.0.2.74:3011", "192.0.2.74:3011"],
        "HTTPS://Handoff.Example:443": ["https://handoff.example", "handoff.example"],
        "http://handoff.example:80": ["http://handoff.example", "handoff.example"],
        "http://handoff.example:3011": ["http://handoff.example:3011", "handoff.example:3011"],
        "https://[FD00::74]:3011": ["https://[fd00::74]:3011", "[fd00::74]:3011"],
    }
    for raw, want in cases.items():
        # An http address is read, and is no address for the port: see t_tls.
        settings = {**GOOD, "HANDOFF_URL": raw} if raw.lower().startswith("https") else {"HANDOFF_URL": raw}
        read = await started(settings)
        expect(read["url"] == want, "%s read as %s, wanted %s" % (raw, read["url"], want))


async def t_url_refused(_):
    for bad in (
        "192.0.2.74:3011",
        "ftp://192.0.2.74",
        "https://",
        "https://192.0.2.74:3011/h",
        "https://192.0.2.74:3011?x=1",
        "https://192.0.2.74:3011?",
        "https://192.0.2.74:3011#t",
        "https://user:pw@192.0.2.74:3011",
        "https://192.0.2.74:0",
        "https://192.0.2.74:65536",
        "https://192.0.2.74:x",
        "https://192.0.2.256",
        "https://bad_host.example",
        "https://händoff.example",
        "https://handoff.example.",
    ):
        await stopped({**GOOD, "HANDOFF_URL": bad}, "HANDOFF_URL", repr(bad))


async def t_sources(_):
    for bad in ("192.0.2.0/24,203.0.113.0/24", "192.0.2.0/33", "lan"):
        await stopped({**GOOD, "HANDOFF_SOURCES": bad}, "HANDOFF_SOURCES")


async def t_proxy_posts(_):
    """Behind a TLS proxy no claim's address says who claims, so the person's posts on a
    browse session are refused there, naming both settings."""
    both = {**GOOD, "HANDOFF_TLS": "off", "HANDOFF_BROWSE_POSTS": "on"}
    await stopped(both, "HANDOFF_TLS is off", "HANDOFF_BROWSE_POSTS is on", "proxy")
    read = await started({**GOOD, "HANDOFF_TLS": "off"})
    expect(read["tls"][0] is False and read["browse_posts"] is False, "TLS off alone: %s" % read)
    read = await started({**GOOD, "HANDOFF_BROWSE_POSTS": "on"})
    expect(read["tls"][0] is True and read["browse_posts"] is True, "the posts alone: %s" % read)


async def t_unattended(_):
    """HANDOFF_SOURCES names people's devices, so the service stops when it overlaps
    UNATTENDED_CALLERS, naming both."""
    words = ("HANDOFF_SOURCES", "UNATTENDED_CALLERS", "overlap")
    await stopped({**GOOD, "UNATTENDED_CALLERS": "192.0.2.75"}, *words, "192.0.2.0/24", "192.0.2.75/32")
    await stopped({**GOOD, "UNATTENDED_CALLERS": "203.0.113.1 192.0.2.0/23"}, *words)
    await stopped({**GOOD, "UNATTENDED_CALLERS": "198.51.100.30"}, *words)
    both = {**GOOD, "HANDOFF_SOURCES": "fd00:1::/64", "UNATTENDED_CALLERS": "fd00::/8"}
    await stopped(both, *words)
    await started({**GOOD, "UNATTENDED_CALLERS": "203.0.113.5 fd00::/8"})
    # With no handoff port there is nobody to claim anything.
    await started({"HANDOFF_SOURCES": "192.0.2.0/24", "UNATTENDED_CALLERS": "192.0.2.75"})


async def t_callers(_):
    read = await started({**GOOD, "HANDOFF_CALLERS": "hermes claude-code hermes"})
    expect(read["callers"] == ["hermes", "claude-code"], "a repeated name: %s" % read)
    for bad in ("claude_code", "-hermes", "a" * 33, "hermes,claude-code"):
        await stopped({**GOOD, "HANDOFF_CALLERS": bad}, "HANDOFF_CALLERS", repr(bad))


async def t_flags(_):
    for name in ("HANDOFF_VNC", "HANDOFF_BROWSE_POSTS"):
        await stopped({name: "maybe"}, name, "'maybe'")
        read = await started({name: "off"})
        expect(read["vnc"] is False and read["browse_posts"] is False, "%s=off: %s" % (name, read))


async def t_tls(_):
    """TLS is on unless turned off, takes a certificate and its key together, and the
    link is https either way."""
    pem = os.path.join(os.environ.get("TMPDIR", "/tmp"), "handoff-test.pem")
    with open(pem, "w", encoding="ascii") as f:
        f.write("-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n")
    read = await started({**GOOD, "HANDOFF_TLS_CERT": pem, "HANDOFF_TLS_KEY": pem})
    expect(read["tls"] == [True, pem, pem], "a certificate and its key: %s" % read)
    read = await started({**GOOD, "HANDOFF_TLS": "off"})
    expect(read["tls"] == [False, None, None], "HANDOFF_TLS=off: %s" % read)
    await stopped({**GOOD, "HANDOFF_TLS": "maybe"}, "HANDOFF_TLS", "'maybe'")
    await stopped({**GOOD, "HANDOFF_TLS_CERT": pem}, "HANDOFF_TLS_CERT is set", "HANDOFF_TLS_KEY is not")
    await stopped({**GOOD, "HANDOFF_TLS_KEY": pem}, "HANDOFF_TLS_KEY is set", "HANDOFF_TLS_CERT is not")
    for name in ("HANDOFF_TLS_CERT", "HANDOFF_TLS_KEY"):
        await stopped({**GOOD, name: "/nonexistent/x.pem"}, name, "'/nonexistent/x.pem'")
    off = {**GOOD, "HANDOFF_TLS": "off", "HANDOFF_TLS_CERT": pem, "HANDOFF_TLS_KEY": pem}
    await stopped(off, "HANDOFF_TLS is off", "HANDOFF_TLS_CERT")
    # The cookie is Secure, so the address a browser opens is https, behind a proxy too.
    for tls in ({}, {"HANDOFF_TLS": "off"}):
        await stopped({**GOOD, **tls, "HANDOFF_URL": "http://192.0.2.74:3011"}, "HANDOFF_URL", "https")


async def t_lifetimes(_):
    read = await started(
        {
            **GOOD,
            "HANDOFF_OPEN_S": "60",
            "HANDOFF_IDLE_S": "30",
            "HANDOFF_TTL_S": "120",
            "HANDOFF_VNC_MAX": "2",
        }
    )
    expect(read["lifetimes"] == [60, 30, 120] and read["vnc_max"] == 2, "lifetimes: %s" % read)
    for name in ("HANDOFF_OPEN_S", "HANDOFF_IDLE_S", "HANDOFF_TTL_S", "HANDOFF_VNC_MAX"):
        for bad in ("0", "-5", "soon", "86401"):
            await stopped({**GOOD, name: bad}, name, repr(bad))


def child_env(settings):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}
    env.update(settings)
    return env


async def cli(settings, *args):
    """(exit status, stdout, stderr) of the service's entry run with args under settings."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        ENTRY,
        *args,
        env=child_env(settings),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), 120)
    return proc.returncode, out.decode(), err.decode()


START_LOG = """
import asyncio, logging, sys
sys.path.insert(0, sys.argv[1])
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
from rynocrawl import main
asyncio.run(main.ready_handoff())
"""


async def start_log(settings):
    """What the service's start says of the handoff under settings."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        START_LOG,
        SERVICE_DIR,
        env=child_env(settings),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    said, err = await asyncio.wait_for(proc.communicate(), 120)
    expect(proc.returncode == 0, "the start log: exit %s: %s" % (proc.returncode, err.decode()[-300:]))
    return said.decode()


async def t_cert_command(_):
    """--handoff-cert prints the certificate's fingerprint and nothing else, makes the
    certificate when there is none, and the start log says how the port is served."""
    data = os.path.join(os.environ.get("TMPDIR", "/tmp"), "handoff-cert-test")
    shutil.rmtree(data, ignore_errors=True)
    os.makedirs(data)
    settings = {**GOOD, "DATA_DIR": data}
    code, out, err = await cli(settings, "--handoff-cert")
    expect(code == 0, "--handoff-cert: exit %s: %s" % (code, err.strip()[-300:]))
    expect(re.fullmatch("([0-9A-F]{2}:){31}[0-9A-F]{2}", out.strip()), "--handoff-cert printed %r" % out)
    key = os.path.join(data, "handoff-tls", "key.pem")
    expect(os.stat(key).st_mode & 0o777 == 0o600, "the key is mode %o" % (os.stat(key).st_mode & 0o777))
    # What it printed is the authority's fingerprint, and it says so beside it.
    expect("certificate authority" in err and "192.0.2.74 alone" in err, "--handoff-cert said %r" % err)
    held = sorted(os.listdir(os.path.dirname(key)))
    expect(held == ["ca.pem", "cert.pem", "key.pem"], "handoff-tls holds %s" % held)
    with open(os.path.join(data, "handoff-tls", "ca.pem"), encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    printed = hashlib.sha256(der).hexdigest().upper()
    expect(out.strip().replace(":", "") == printed, "it printed %s, and ca.pem is %s" % (out, printed))
    code, again, err = await cli(settings, "--handoff-cert")
    expect(code == 0 and again == out, "a second run printed %r, the first %r" % (again, out))
    code, _, err = await cli({"DATA_DIR": data}, "--handoff-cert")
    expect(code == 1 and "HANDOFF_URL is not set" in err, "with no HANDOFF_URL: %s %s" % (code, err))
    code, _, err = await cli({**settings, "HANDOFF_TLS": "off"}, "--handoff-cert")
    expect(code == 1 and "HANDOFF_TLS is off" in err, "with HANDOFF_TLS=off: %s %s" % (code, err))
    # The handoff needs the session port, and a port of its own.
    code, _, err = await cli({**settings, "API_PORT": "3002"})
    expect(code == 1 and "SESSION_PORT is not" in err, "with no SESSION_PORT: %s %s" % (code, err[-300:]))
    code, _, err = await cli({**settings, "SESSION_PORT": "3011"})
    expect(code == 1 and "a port of its own" in err, "the session port's number: %s %s" % (code, err[-300:]))
    said = await start_log(settings)
    expect("over TLS" in said and out.strip() in said, "the start log with TLS: %s" % said)
    expect("its authority's fingerprint" in said, "the start log does not say whose fingerprint: %s" % said)
    said = await start_log({**settings, "HANDOFF_TLS": "off"})
    expect(
        "WARNING HANDOFF_TLS is off" in said and "plain HTTP" in said, "the start log with TLS off: %s" % said
    )
    said = await start_log({**settings, "HANDOFF_CALLERS": "nobody-known"})
    expect("nobody-known, which SESSION_CALLERS does not" in said, "a caller no token has: %s" % said)


async def t_vnc_variant(_):
    """HANDOFF_VNC=on starts in the -vnc image, and stops in the default one, naming it."""
    if shutil.which("Xtigervnc"):
        read = await started({"HANDOFF_VNC": "on"})
        expect(read["vnc"] is True, "the -vnc image read HANDOFF_VNC=on as %s" % read)
    else:
        words = ("HANDOFF_VNC is on", "-vnc image", "--build-arg VNC=on", "Xtigervnc")
        await stopped({"HANDOFF_VNC": "on"}, *words)


async def t_view(_):
    """View is an interface: it cannot be made, and a view that implements it can."""
    try:
        handoff.View(None, None)  # type: ignore[abstract, arg-type]
    except TypeError:
        pass
    else:
        raise Fail("View itself could be made")

    class Done(handoff.View):
        name = "done"

        async def open(self):
            return None

        async def serve(self, ws):
            return None

        async def close(self, end):
            return None

        def url(self):
            return None

    async def sweep():
        return None

    view = Done(None, sweep)  # type: ignore[arg-type]
    expect(view.refusal() is None and view.url() is None, "a view that implements every method")
    expect(set(handoff_view.ENDS) == {"completed", "abandoned", "expired", "cancelled", "failed"}, "ENDS")


TESTS = [
    ("settings unset", t_unset),
    ("settings good", t_good),
    ("HANDOFF_PORT refused", t_port),
    ("settings required with the port", t_required),
    ("HANDOFF_URL forms", t_url_forms),
    ("HANDOFF_URL refused", t_url_refused),
    ("HANDOFF_SOURCES refused", t_sources),
    ("HANDOFF_SOURCES apart from UNATTENDED_CALLERS", t_unattended),
    ("HANDOFF_BROWSE_POSTS refused behind a proxy", t_proxy_posts),
    ("HANDOFF_CALLERS", t_callers),
    ("flags", t_flags),
    ("TLS settings", t_tls),
    ("lifetimes", t_lifetimes),
    ("--handoff-cert and the start log", t_cert_command),
    ("HANDOFF_VNC and the image variant", t_vnc_variant),
    ("View interface", t_view),
]


async def main():
    only = os.environ.get("ONLY")
    tests = [t for t in TESTS if not only or only in t[0]]
    failed = 0
    for name, test in tests:
        try:
            await test(None)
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
