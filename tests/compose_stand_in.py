"""docker compose, as far as setup_server.py uses it, for tests/setup_server_test.py.

It runs service.py (SERVICE_FILE) with the settings in the working directory's .env, and
keeps the service's data, log and pid in STAND_IN_DIR. `up` replaces the running service
and returns once --health passes, or fails when the service exits first. Ports are not
published: the service listens on this machine itself.
"""

import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
from pathlib import Path

HOME = Path(os.environ["STAND_IN_DIR"])
DATA, LOG, PID = HOME / "data", HOME / "log", HOME / "pid"
SERVICE = [sys.executable, "-I", os.environ["SERVICE_FILE"]]
STOP_S = 30


def settings():
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["SERVICE_HOME"],
        "DATA_DIR": str(DATA),
        "API_PORT": "3002",
        "EGRESS_RULES": "off",
    }
    if os.path.exists(".env"):
        for line in Path(".env").read_text(encoding="utf-8").splitlines():
            name, equals, value = line.partition("=")
            if equals and not line.startswith("#"):
                env[name] = value
    return env


def down():
    """Stop the service and wait until it has exited. Its parent, the `up` that started it,
    is gone, and a container without an init leaves it a zombie. A pidfd reports the exit
    of a zombie too."""
    if not PID.exists():
        return
    pid = int(PID.read_text())
    PID.unlink()
    try:
        exited = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    os.kill(pid, signal.SIGTERM)
    if not select.select([exited], [], [], STOP_S)[0]:
        sys.exit("the service did not stop in %d s" % STOP_S)
    os.close(exited)


def up():
    down()
    with LOG.open("w") as log:
        service = subprocess.Popen(SERVICE, env=settings(), stdout=log, stderr=log, start_new_session=True)
    while subprocess.run([*SERVICE, "--health"], env=settings(), capture_output=True, check=False).returncode:
        with contextlib.suppress(subprocess.TimeoutExpired):
            service.wait(0.2)
            return 1
    PID.write_text(str(service.pid))
    return 0


def main(verb, args):
    if verb == "up":
        return up()
    if verb == "down":
        down()
    elif verb == "exec":
        return subprocess.run([*SERVICE, args[-1]], env=settings(), check=False).returncode
    elif verb == "cp":
        shutil.copyfile(DATA / args[0].removeprefix("rynocrawl:/data/"), args[1])
    elif verb == "logs":
        print(LOG.read_text().splitlines()[-1])
    else:
        sys.exit("the stand-in has no %s" % verb)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[2], sys.argv[3:]))
