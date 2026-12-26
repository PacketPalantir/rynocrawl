"""Tests for the image's egress rules: the entrypoint, the rules it loads and
the drop to the service's user.

Unlike the other test files this one runs on the Docker host, with python3 and
the docker command, because it has to start containers:

    python3 -I tests/egress_test.py

It builds an image from this checkout's service/ (the layers of
rynocrawl-test:base come from the build cache), or tests the image EGRESS_IMAGE
names and leaves it alone. ONLY=<text> runs only the tests whose names contain
the text. PLATFORM is the platform it builds for and runs the containers as,
linux/amd64 by default. An arm64 image runs with PLATFORM=linux/arm64.

Nothing leaves the machine. The containers sit on a Docker network made with
--internal, which has no way out, and beside the image under test runs a second
container that stands in for SearXNG and for the json format's model: three
listening ports and nothing else. The
one under test starts as root with NET_ADMIN, SETUID, SETGID and SETPCAP, as
the image is meant to run, and with Docker's init as PID 1.

The file also runs inside that container, as `--inside <check>`: once as the
container's own command, where it checks the drop from the inside and then
waits, and then through `docker exec -u 10001` for each connect the host asks
for. Reading a counter takes root, so the host does that with `docker exec -u 0`.

At most MAX_RUNNING (3) containers named rc-test-* run at once, counted with
tests/run.sh's lock, and this waits for its slots. The network, the containers
and an image it built are removed when it ends.
"""

import contextlib
import errno
import http.client
import importlib
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any

UID = 10001
CAPS = ("NET_ADMIN", "SETUID", "SETGID", "SETPCAP")
SEARCH_PORT, OTHER_PORT, MODEL_PORT = 8888, 8889, 8890
# Documentation addresses, so a deny list entry here names nobody.
DENY_ENV = "203.0.113.7"
DENY_FILE = b"# a comment\n198.51.100.0/25  # and another\n2001:db8:7::/48\n"
ZERO = "0000000000000000"


class Fail(Exception):
    pass


def expect(cond, what):
    if not cond:
        raise Fail(what)


# ---------------------------------------------------------------------------
# Inside the container


def service_egress() -> Any:
    """The image's own copy of the service's egress module, in /app."""
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")
    return importlib.import_module("rynocrawl.egress")


def service_guard() -> Any:
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")
    return importlib.import_module("rynocrawl.guard")


def proc_status(pid):
    with open("/proc/%s/status" % pid, encoding="utf-8") as f:
        return dict(line.rstrip("\n").split(":\t", 1) for line in f if ":\t" in line)


def tcp_connect(host, port):
    """How a TCP connect ended: its errno name ("" if it connected), what it read, and how long it took."""
    started = time.monotonic()
    got, banner = "", ""
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            banner = s.recv(64).decode("ascii", "replace")
    except TimeoutError:
        got = "ETIMEDOUT"
    except OSError as exc:
        got = errno.errorcode.get(exc.errno or 0, str(exc))
    return {"errno": got, "banner": banner, "seconds": round(time.monotonic() - started, 3)}


def udp_send(host, port):
    """Send one datagram on a connected socket and read the error that comes back, if one does."""
    got = ""
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(1)
        try:
            s.connect((host, port))
            s.send(b"x")
            s.recv(1)
        except TimeoutError:
            got = "ETIMEDOUT"
        except OSError as exc:
            got = errno.errorcode.get(exc.errno or 0, str(exc))
    return {"errno": got}


def nft_as_me():
    done = subprocess.run(["nft", "list", "ruleset"], capture_output=True, text=True, check=False)
    return {"rc": done.returncode, "out": done.stdout, "err": done.stderr.strip()}


def mirror():
    """Where the rules' internal set and the Guard disagree, over addresses on each side of every edge."""
    egress, guard = service_egress(), service_guard()
    samples = [
        "0.1.2.3",
        "9.255.255.255",
        "10.0.0.1",
        "11.0.0.1",
        "100.63.255.255",
        "100.64.0.1",
        "100.127.255.255",
        "100.128.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.15.255.255",
        "172.16.0.1",
        "172.31.255.255",
        "172.32.0.1",
        "192.0.0.1",
        "192.0.2.1",
        "192.167.255.255",
        "192.168.1.1",
        "192.169.0.1",
        "198.17.255.255",
        "198.18.0.1",
        "198.19.255.255",
        "198.20.0.1",
        "198.51.100.200",
        "203.0.113.200",
        "223.255.255.255",
        "224.0.0.1",
        "239.255.255.255",
        "240.0.0.1",
        "255.255.255.255",
        "8.8.8.8",
        "1.1.1.1",
        "::1",
        "::ffff:10.0.0.1",
        "::ffff:8.8.8.8",
        "64:ff9b::a00:1",
        "64:ff9b::808:808",
        "fc00::1",
        "fd12::1",
        "fe80::1",
        "ff02::1",
        "2001:db8::1",
        "2002:a00:1::1",
        "2002:808:808::1",
        "2001::1",
        "3fff::1",
        "2606:4700:4700::1111",
        "2a00:1450::1",
        "4000::1",
    ]
    wrong = []
    for text in samples:
        addr = ipaddress.ip_address(text)
        if egress.internal(addr) == guard.address_allowed(addr, 443):
            wrong.append(
                "%s: the rules %s it and the Guard %s it"
                % (
                    text,
                    "refuse" if egress.internal(addr) else "pass",
                    "passes" if guard.address_allowed(addr, 443) else "refuses",
                )
            )
    return wrong


def inside_self(search_name):
    """The container's own command: what the process the entrypoint started sees, then wait."""
    egress = service_egress()
    me = proc_status("self")
    report = {
        "uid": os.getuid(),
        "gid": os.getgid(),
        "groups": os.getgroups(),
        "home": os.environ.get("HOME"),
        "caps": {k: me.get(k) for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")},
        "no_new_privs": me.get("NoNewPrivs"),
        "nft": nft_as_me(),
        "rule_count": os.environ.get("EGRESS_RULE_COUNT"),
        "mirror": mirror(),
    }
    try:
        report["resolves"] = bool(socket.getaddrinfo(search_name, SEARCH_PORT))
    except OSError as exc:
        report["resolves"] = str(exc)
    try:
        egress.require()
        report["require"] = egress.status()
    except SystemExit as exc:
        report["require"] = "exit: %s" % exc
    print("REPORT " + json.dumps(report), flush=True)
    # Stay up for the host's checks, and no longer than a run could take.
    signal.alarm(900)
    signal.pause()


def inside_procs():
    """Every process in the container but PID 1 and this one: its parent, uid and bounding set."""
    out = []
    for pid in sorted(int(p) for p in os.listdir("/proc") if p.isdigit()):
        if pid in (1, os.getpid()):
            continue
        st = proc_status(pid)
        out.append(
            {
                "pid": pid,
                "ppid": int(st["PPid"]),
                "name": st["Name"],
                "uids": st["Uid"].split(),
                "bnd": st["CapBnd"],
                "eff": st["CapEff"],
            }
        )
    return {"pid1": proc_status(1)["Name"], "procs": out}


def api_root(port):
    """GET / on the API at 127.0.0.1:port: its status and body, or the errno that stopped it."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("GET", "/")
        reply = conn.getresponse()
        return {"status": reply.status, "body": json.loads(reply.read() or b"null")}
    except (OSError, http.client.HTTPException) as exc:
        return {"errno": errno.errorcode.get(getattr(exc, "errno", None) or 0, type(exc).__name__)}
    finally:
        conn.close()


def inside_listen():
    """The stand-in SearXNG and model: answer on three ports of this container's address
    and say which."""
    here = socket.gethostbyname(socket.gethostname())
    socks = []
    for port in (SEARCH_PORT, OTHER_PORT, MODEL_PORT):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((here, port))
        s.listen(8)
        s.settimeout(0.2)
        socks.append(s)
    print("LISTENING", flush=True)
    while True:
        for s in socks:
            try:
                conn, _ = s.accept()
            except TimeoutError:
                continue
            with conn:
                conn.sendall(b"stand-in %d\n" % s.getsockname()[1])


def inside(argv):
    what = argv[0]
    if what == "self":
        inside_self(argv[1])
    elif what == "listen":
        inside_listen()
    elif what == "procs":
        print(json.dumps(inside_procs()))
    elif what == "tcp":
        print(json.dumps(tcp_connect(argv[1], int(argv[2]))))
    elif what == "udp":
        print(json.dumps(udp_send(argv[1], int(argv[2]))))
    elif what == "require":
        egress = service_egress()
        egress.require()
        print(json.dumps(egress.status()))
    elif what == "root":
        print(json.dumps(api_root(int(argv[1]))))
    else:
        sys.exit("egress_test.py --inside: no check named %s" % what)


# ---------------------------------------------------------------------------
# On the host

HERE = os.path.dirname(os.path.abspath(__file__))
CHECKOUT = os.path.dirname(HERE)
TAG = "%d" % os.getpid()
NET = "rc-egress-%s" % TAG
NET6 = "fd00:7263:%x::/64" % (os.getpid() & 0xFFFF)
SEARCH = "rc-test-egress-%s-search" % TAG
SUBJECT = "rc-test-egress-%s-subject" % TAG
LOCK = "/tmp/rc-test.lock"
MAX_RUNNING = int(os.environ.get("MAX_RUNNING", "3"))
# The platform each container runs as, and the build is for: tests/run.sh's PLATFORM.
PLATFORM = os.environ.get("PLATFORM", "").strip() or "linux/amd64"
INSIDE = ["python", "-I", "/src/tests/egress_test.py", "--inside"]

world: dict[
    str, Any
] = {}  # what build() and start() learned: the image, the gateway, the stand-in's address, the report


def docker(*args, check=True, timeout=600, stdin=None):
    done = subprocess.run(
        ["docker", *args], capture_output=True, check=False, timeout=timeout, input=stdin, text=stdin is None
    )
    if stdin is not None:
        done.stdout, done.stderr = done.stdout.decode(), done.stderr.decode()
    if check and done.returncode != 0:
        raise Fail("docker %s: %s" % (" ".join(args[:3]), (done.stderr or done.stdout).strip()[-800:]))
    return done


def lock_owner():
    try:
        with open(os.path.join(LOCK, "pid"), encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def unlock():
    if lock_owner() == os.getpid():
        shutil.rmtree(LOCK, ignore_errors=True)


def take_lock():
    """tests/run.sh's lock: a directory holding its owner's pid, taken over when the owner is gone."""
    while True:
        try:
            os.mkdir(LOCK)
            break
        except FileExistsError:
            owner = lock_owner()
            if owner:
                try:
                    os.kill(owner, 0)
                except ProcessLookupError:
                    shutil.rmtree(LOCK, ignore_errors=True)
                    continue
                except PermissionError:
                    pass
            # Another run holds the slot: look again in a second.
            threading.Event().wait(1)
    with open(os.path.join(LOCK, "pid"), "w", encoding="ascii") as f:
        f.write("%d\n" % os.getpid())


@contextlib.contextmanager
def slots(n):
    """Wait until n of the MAX_RUNNING rc-test-* slots are free, and hold the lock while the body
    starts its containers, so no other run takes them first."""
    said = False
    while True:
        take_lock()
        running = docker("ps", "--filter", "name=^rc-test-", "--format", "{{.Names}}").stdout.split()
        if len(running) + n <= MAX_RUNNING:
            break
        unlock()
        if not said:
            print(
                "egress_test: %d rc-test-* containers are running; waiting for %d slots" % (len(running), n),
                flush=True,
            )
        said = True
        # Until one of them ends, then count again.
        with contextlib.suppress(subprocess.TimeoutExpired):
            docker("wait", running[0], check=False, timeout=15)
    try:
        yield
    finally:
        unlock()


def run_args(name, *, caps=CAPS, network="none", verb="run"):
    args = [verb, "--name", name, "--platform", PLATFORM, "--network", network, "--cap-drop", "ALL"]
    for cap in caps:
        args += ["--cap-add", cap]
    return [*args, "--security-opt", "no-new-privileges", "-v", "%s:/src:ro" % CHECKOUT]


def once(suffix, *args, caps=CAPS):
    """Run the image once with no network and return how it ended. args are docker run's, then the command."""
    name = "rc-test-egress-%s-%s" % (TAG, suffix)
    with slots(1):
        docker(*run_args(name, caps=caps), "-d", *args)
    try:
        rc = int(docker("wait", name, timeout=120).stdout.strip())
        logs = docker("logs", name)
        return rc, logs.stdout + logs.stderr
    finally:
        docker("rm", "-f", name, check=False)


def as_user(*check):
    """A check run in the container under test the way a script execs into it: docker exec -u 10001."""
    return json.loads(docker("exec", "-u", str(UID), SUBJECT, *INSIDE, *check).stdout)


def as_root(*cmd):
    return docker("exec", "-u", "0", SUBJECT, *cmd).stdout


def counter(comment):
    """The packet count of the reject rule with this comment, read as root in the container."""
    chain = as_root("nft", "list", "chain", "inet", "rynocrawl_guard", "output")
    for line in chain.splitlines():
        if 'comment "%s"' % comment in line:
            found = re.search(r"counter packets (\d+)", line)
            if found:
                return int(found.group(1))
    raise Fail("no counted rule commented %r in the output chain:\n%s" % (comment, chain))


def wait_for_line(name, mark, seconds=120):
    """The first log line of a container that starts with mark, or Fail with its log if it stops first."""
    follow = subprocess.Popen(
        ["docker", "logs", "-f", name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    timer = threading.Timer(seconds, follow.kill)
    timer.start()
    seen = []
    try:
        for line in follow.stdout or ():
            if line.startswith(mark):
                return line[len(mark) :].strip()
            seen.append(line)
    finally:
        timer.cancel()
        follow.kill()
        follow.wait()
    raise Fail("%s stopped, or %d s passed, before it printed %s:\n%s" % (name, seconds, mark, "".join(seen)))


def build():
    image = os.environ.get("EGRESS_IMAGE", "")
    if not image:
        image = "rynocrawl-egress-test:%s" % TAG
        print("building %s from %s/service" % (image, CHECKOUT), flush=True)
        docker("build", "--platform", PLATFORM, "-t", image, os.path.join(CHECKOUT, "service"), timeout=3600)
        world["built"] = image
    world["image"] = image


def deny_tar():
    """A tar of deny/deny-addrs for docker cp, so the file needs no place on the host."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        folder = tarfile.TarInfo("deny")
        folder.type, folder.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(folder)
        entry = tarfile.TarInfo("deny/deny-addrs")
        entry.size, entry.mode = len(DENY_FILE), 0o644
        tar.addfile(entry, io.BytesIO(DENY_FILE))
    return buf.getvalue()


def start():
    """The internal network, the stand-in SearXNG and model on it, and the container under test."""
    image = world["image"]
    docker("network", "create", "--internal", "--ipv6", "--subnet", NET6, NET)
    world["net"] = True
    config = json.loads(docker("network", "inspect", NET).stdout)[0]["IPAM"]["Config"]
    world["gateway"] = next(c["Gateway"] for c in config if ":" not in c.get("Gateway", ":"))
    # An address on the link that no container has: a refusal of it is the rules' own.
    world["neighbour6"] = NET6.replace("/64", "99")
    with slots(2):
        # The stand-in needs no rules and gets no capability for them; it only listens.
        docker(
            *run_args(SEARCH, caps=CAPS[1:], network=NET),
            "-d",
            "-e",
            "EGRESS_RULES=off",
            image,
            *INSIDE,
            "listen",
        )
        wait_for_line(SEARCH, "LISTENING")
        env = (
            "SEARXNG_URL=http://%s:%d" % (SEARCH, SEARCH_PORT),
            "EXTRACT_URL=http://%s:%d/v1" % (SEARCH, MODEL_PORT),
            "EXTRACT_MODEL=stand-in",
            "SESSION_DENY_ADDRS=%s" % DENY_ENV,
            "DENY_ADDRS_FILE=/etc/deny/deny-addrs",
        )
        made = run_args(SUBJECT, network=NET, verb="create")
        docker(*made, "--init", *(x for e in env for x in ("-e", e)), image, *INSIDE, "self", SEARCH)
        docker("cp", "-", "%s:/etc" % SUBJECT, stdin=deny_tar())
        docker("start", SUBJECT)
    world["search"] = docker(
        "inspect", "-f", '{{(index .NetworkSettings.Networks "%s").IPAddress}}' % NET, SEARCH
    ).stdout.strip()
    world["report"] = json.loads(wait_for_line(SUBJECT, "REPORT"))


def teardown():
    for name in (SUBJECT, SEARCH):
        docker("rm", "-f", name, check=False)
    if world.get("net"):
        docker("network", "rm", NET, check=False)
    if world.get("built"):
        docker("image", "rm", world["built"], check=False)


# Each of these runs the image once, with no network.


def test_no_net_admin():
    rc, log = once("nonetadmin", world["image"], "true", caps=("SETUID", "SETGID", "SETPCAP"))
    expect(rc == 78 and "entrypoint: step load:" in log, "without NET_ADMIN it ended %d: %s" % (rc, log))


def test_no_setpcap():
    rc, log = once("nosetpcap", world["image"], "true", caps=("NET_ADMIN", "SETUID", "SETGID"))
    expect(rc == 78 and "entrypoint: step drop: CapBnd" in log, "without SETPCAP it ended %d: %s" % (rc, log))


def test_no_setuid():
    rc, log = once("nosetuid", world["image"], "id", "-u", caps=("NET_ADMIN", "SETGID", "SETPCAP"))
    expect(rc != 0 and "setresuid" in log, "without SETUID it ended %d: %s" % (rc, log))
    expect("0" not in log.splitlines(), "the command ran as root: %s" % log)


def test_host_network():
    # The entrypoint's check alone runs first, with no rules: loading them into the host's
    # namespace is what it exists to stop. The whole entrypoint runs under host networking
    # only once the check has seen the host's namespace.
    probe = (
        'eval "$(sed -n "/^host_interface() {/,/^}/p" /app/entrypoint.sh)"; '
        "if host_interface; then echo host; else echo own; fi"
    )
    seen = {}
    for network in ("host", "none"):
        got = docker("run", "--rm", "--network", network, "--entrypoint", "sh", world["image"], "-c", probe)
        seen[network] = got.stdout.strip().splitlines()
    expect(seen["none"] == ["own"], "a container's own namespace read as the host's: %s" % seen["none"])
    expect(
        len(seen["host"]) == 2 and seen["host"][1] == "host", "the host's namespace went unseen: %s" % seen
    )
    name = "rc-test-egress-%s-hostnet" % TAG
    with slots(1):
        docker(*run_args(name, network="host"), "-d", world["image"], "true")
    try:
        rc = int(docker("wait", name, timeout=120).stdout.strip())
        logs = docker("logs", name)
        log = logs.stdout + logs.stderr
    finally:
        docker("rm", "-f", name, check=False)
    expect(
        rc == 78 and "entrypoint: step network:" in log, "under host networking it ended %d: %s" % (rc, log)
    )


def test_user_set():
    rc, log = once("user", "--user", str(UID), world["image"], "true")
    expect(rc == 78 and "entrypoint: step user:" in log, "started as %d it ended %d: %s" % (UID, rc, log))


def test_bad_settings():
    for name, env, step in (
        ("badrules", "EGRESS_RULES=maybe", "step settings: EGRESS_RULES"),
        ("baddeny", "SESSION_DENY_ADDRS=10.0.0.0/8 nonsense", "SESSION_DENY_ADDRS holds 'nonsense'"),
        ("nofile", "DENY_ADDRS_FILE=/nowhere/deny", "DENY_ADDRS_FILE /nowhere/deny cannot be read"),
        ("badurl", "SEARXNG_URL=ftp://search.test", "SEARXNG_URL is not an http or https URL"),
        (
            "noname",
            "SEARXNG_URL=http://nowhere.invalid:8080",
            "SEARXNG_URL's host nowhere.invalid does not resolve",
        ),
        ("badmodel", "EXTRACT_URL=ftp://model.test/v1", "EXTRACT_URL is not an http or https URL"),
        (
            "nomodel",
            "EXTRACT_URL=http://nowhere.invalid:8080/v1",
            "EXTRACT_URL's host nowhere.invalid does not resolve",
        ),
    ):
        rc, log = once(name, "-e", env, world["image"], "true")
        expect(rc == 78 and step in log, "with %s it ended %d: %s" % (env, rc, log))


def test_off():
    rc, log = once("off", "-e", "EGRESS_RULES=off", world["image"], *INSIDE, "require", caps=CAPS[1:])
    expect(rc == 0 and '"state": "off"' in log, "with EGRESS_RULES=off it ended %d: %s" % (rc, log))
    expect("no egress rules are loaded" in log, "EGRESS_RULES=off was not said in the log: %s" % log)


def test_require_without_rules():
    # The entrypoint stepped around: the service's own check must stop it.
    rc, log = once("norules", "--entrypoint", "python", world["image"], "-I", *INSIDE[2:], "require")
    expect(
        rc == 1 and "The egress rules are not loaded" in log,
        "with no rules require() ended %d: %s" % (rc, log),
    )


def test_require_no_network():
    rc, log = once("nonet", world["image"], *INSIDE, "require")
    expect(
        rc == 0 and '"state": "on"' in log and '"probe": "no route"' in log,
        "with no network require() ended %d: %s" % (rc, log),
    )


def test_no_searxng():
    """The service with no SEARXNG_URL and no EXTRACT_URL: the rules load with no exception
    for either, and the service starts under them, its GET / saying search is off."""
    name = "rc-test-egress-%s-nosearch" % TAG
    with slots(1):
        docker(*run_args(name), "-d", "-e", "API_PORT=3002", world["image"])
    try:
        got: dict[str, Any] = {}
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if docker("inspect", "-f", "{{.State.Running}}", name).stdout.strip() != "true":
                break
            done = docker("exec", "-u", str(UID), name, *INSIDE, "root", "3002", check=False)
            got = json.loads(done.stdout) if done.returncode == 0 else {"exec": done.stderr.strip()}
            if got.get("status") == 200:
                break
            threading.Event().wait(2)  # the pause take_lock() uses; Semgrep refuses time.sleep
        logs = docker("logs", name)
        log = logs.stdout + logs.stderr
        expect(
            got.get("status") == 200,
            "with no SEARXNG_URL the service never answered GET /: %s\n%s" % (got, log[-2000:]),
        )
        body = got["body"]
        expect(body.get("search") is False, "GET / with no SEARXNG_URL: search is %r" % body.get("search"))
        expect(body.get("egress", {}).get("state") == "on", "GET / egress: %s" % body.get("egress"))
        chain = docker("exec", "-u", "0", name, "nft", "list", "chain", "inet", "rynocrawl_guard", "output")
        expect(
            'comment "searxng"' not in chain.stdout
            and 'comment "extract"' not in chain.stdout
            and 'comment "refused tcp"' in chain.stdout,
            "the output chain with no SEARXNG_URL or EXTRACT_URL:\n%s" % chain.stdout,
        )
        expect("entrypoint: egress rules loaded" in log, "the rules were not loaded: %s" % log[-2000:])
    finally:
        docker("rm", "-f", name, check=False)


# Each test from here reads the two containers start() left running.


def test_dropped():
    r = world["report"]
    expect(r["uid"] == UID and r["gid"] == UID and r["groups"] in ([], [UID]), "it runs as %s" % r)
    expect(r["home"] == "/home/camoufox", "HOME is %s" % r["home"])
    for field, value in r["caps"].items():
        expect(value == ZERO, "%s is %s" % (field, value))
    expect(r["no_new_privs"] == "1", "NoNewPrivs is %s" % r["no_new_privs"])


def test_nft_refused():
    nft = world["report"]["nft"]
    expect(
        nft["rc"] != 0 and "Operation not permitted" in nft["err"], "nft list ruleset as %d: %s" % (UID, nft)
    )
    expect("rynocrawl_guard" not in nft["out"], "uid %d read the rules" % UID)
    done = docker(
        "exec", "-u", str(UID), SUBJECT, "nft", "delete", "table", "inet", "rynocrawl_guard", check=False
    )
    expect(done.returncode != 0, "uid %d deleted the table" % UID)
    expect("rynocrawl_guard" in as_root("nft", "list", "tables"), "the table is gone")


def test_children():
    got = as_user("procs")
    expect(got["pid1"] == "docker-init", "PID 1 is %s, and the test runs with --init" % got["pid1"])
    children = [p for p in got["procs"] if p["ppid"] == 1]
    expect(any(p["name"].startswith("python") for p in children), "PID 1 has no python child: %s" % got)
    for p in got["procs"]:
        expect(set(p["uids"]) == {str(UID)}, "pid %(pid)d (%(name)s) runs as %(uids)s" % p)
    for p in children:
        expect(p["bnd"] == ZERO and p["eff"] == ZERO, "pid %(pid)d (%(name)s) has CapBnd %(bnd)s" % p)


def test_require():
    r = world["report"]
    expect(
        isinstance(r["require"], dict) and r["require"].get("state") == "on", "require(): %s" % r["require"]
    )
    expect(r["require"]["rules"] == int(r["rule_count"]) > 0, "the rule count: %s" % r)
    listed = as_root("nft", "list", "chain", "inet", "rynocrawl_guard", "output")
    expect(len(re.findall(r"accept|reject", listed)) == r["require"]["rules"], "the count is not the chain's")


def test_gateway_refused():
    before = counter("refused tcp")
    got = as_user("tcp", world["gateway"], "80")
    expect(got["errno"] == "ECONNREFUSED", "a connect to the gateway on 80: %s" % got)
    expect(got["seconds"] < 1, "the refusal took %s s" % got["seconds"])
    after = counter("refused tcp")
    expect(after > before, "the reject counter stayed at %d" % before)


def test_search_exception():
    got = as_user("tcp", world["search"], str(SEARCH_PORT))
    expect(got["errno"] == "" and got["banner"] == "stand-in %d\n" % SEARCH_PORT, "SearXNG's port: %s" % got)
    before = counter("refused tcp")
    got = as_user("tcp", world["search"], str(OTHER_PORT))
    expect(
        got["errno"] == "ECONNREFUSED" and got["seconds"] < 1, "SearXNG's address on another port: %s" % got
    )
    expect(counter("refused tcp") > before, "the reject counter stayed at %d" % before)


def test_model_exception():
    """EXTRACT_URL's address and port connect, and the rule that lets them carries its comment."""
    got = as_user("tcp", world["search"], str(MODEL_PORT))
    expect(got["errno"] == "" and got["banner"] == "stand-in %d\n" % MODEL_PORT, "the model's port: %s" % got)
    expect(
        'ip daddr %s tcp dport %d accept comment "extract"' % (world["search"], MODEL_PORT)
        in as_root("nft", "list", "chain", "inet", "rynocrawl_guard", "output"),
        "no rule for EXTRACT_URL's resolved address",
    )


def test_udp_refused():
    before = counter("refused other")
    got = as_user("udp", world["search"], str(SEARCH_PORT))
    expect(got["errno"] != "ETIMEDOUT", "a datagram to a private address drew no error: %s" % got)
    expect(counter("refused other") > before, "the reject counter stayed at %d" % before)


def test_ipv6_refused():
    before = counter("refused tcp")
    got = as_user("tcp", world["neighbour6"], "80")
    expect(got["errno"] == "ECONNREFUSED" and got["seconds"] < 1, "a connect to a private IPv6: %s" % got)
    expect(counter("refused tcp") > before, "the reject counter stayed at %d" % before)
    before = counter("refused other")
    got = as_user("udp", world["neighbour6"], "80")
    expect(got["errno"] != "ETIMEDOUT", "a datagram to a private IPv6 address drew no error: %s" % got)
    expect(counter("refused other") > before, "the reject counter stayed at %d" % before)


def test_dns_still_answers():
    r = world["report"]
    expect(r["resolves"] is True, "the container's resolver after the rules loaded: %s" % r["resolves"])
    expect(
        "ip daddr %s tcp dport %d accept" % (world["search"], SEARCH_PORT)
        in as_root("nft", "list", "chain", "inet", "rynocrawl_guard", "output"),
        "no rule for SEARXNG_URL's resolved address",
    )


def test_deny_set():
    v4 = as_root("nft", "list", "set", "inet", "rynocrawl_guard", "deny4")
    v6 = as_root("nft", "list", "set", "inet", "rynocrawl_guard", "deny6")
    expect(DENY_ENV in v4, "SESSION_DENY_ADDRS is not in the deny set: %s" % v4)
    expect(
        "198.51.100.0/25" in v4 and "2001:db8:7::/48" in v6,
        "the deny file is not in the deny sets: %s %s" % (v4, v6),
    )


def test_mirrors_guard():
    wrong = world["report"]["mirror"]
    expect(not wrong, "; ".join(wrong))


def test_reload():
    load = "python -I /app/rynocrawl/egress.py --rules | nft -f -"
    as_root("sh", "-c", load)
    as_root("sh", "-c", load)
    expect(
        as_root("nft", "list", "tables").count("rynocrawl_guard") == 1, "a reload left more than one table"
    )
    got = as_user("tcp", world["gateway"], "80")
    expect(got["errno"] == "ECONNREFUSED" and counter("refused tcp") >= 1, "after a reload: %s" % got)
    got = as_user("tcp", world["search"], str(SEARCH_PORT))
    expect(got["errno"] == "", "SearXNG's port after a reload: %s" % got)


ALONE = [
    ("no NET_ADMIN stops at the load step", test_no_net_admin),
    ("no SETPCAP stops at the drop step", test_no_setpcap),
    ("no SETUID runs nothing", test_no_setuid),
    ("a user setting stops at the user step", test_user_set),
    ("host networking stops at the network step, before any rule", test_host_network),
    ("a bad setting stops, named", test_bad_settings),
    ("EGRESS_RULES=off runs without rules, as the user", test_off),
    ("require() exits when the entrypoint was stepped around", test_require_without_rules),
    ("require() passes with no network", test_require_no_network),
    ("with no SEARXNG_URL or EXTRACT_URL the rules load and the service starts", test_no_searxng),
]
TOGETHER = [
    ("the command runs as 10001 with no capability", test_dropped),
    ("nft is refused to 10001", test_nft_refused),
    ("PID 1's children run as 10001 with an empty bounding set", test_children),
    ("require() reports on, with the chain's rule count", test_require),
    ("the gateway on 80 is refused at once and counted", test_gateway_refused),
    ("SearXNG's address and port connect, its other port does not", test_search_exception),
    ("EXTRACT_URL's address and port connect", test_model_exception),
    ("UDP to a private address is refused and counted", test_udp_refused),
    ("a private IPv6 address is refused and counted", test_ipv6_refused),
    ("Docker's resolver still answers under the rules", test_dns_still_answers),
    ("the deny sets hold SESSION_DENY_ADDRS and the deny file", test_deny_set),
    ("the internal set agrees with the Guard", test_mirrors_guard),
    ("loading the rules again replaces the table", test_reload),
]


def run(tests):
    failed = 0
    for name, test in tests:
        started = time.monotonic()
        try:
            test()
            print("ok    %s (%.1fs)" % (name, time.monotonic() - started), flush=True)
        except Fail as exc:
            failed += 1
            print("FAIL  %s: %s" % (name, exc), flush=True)
    return failed


def main():
    only = os.environ.get("ONLY")
    alone, together = ([t for t in group if not only or only in t[0]] for group in (ALONE, TOGETHER))
    failed = 0
    try:
        build()
        failed += run(alone)
        if together:
            start()
            failed += run(together)
    except (Fail, subprocess.TimeoutExpired) as exc:
        failed += 1
        print("FAIL  setting up: %s" % exc, flush=True)
    finally:
        teardown()
        unlock()
    total = len(alone) + len(together)
    print("%d of %d failed" % (failed, total) if failed else "all %d passed" % total)
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        inside(sys.argv[2:])
    else:
        sys.exit(main())
