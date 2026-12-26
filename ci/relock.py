"""Writes service/requirements.txt, the service's locked wheels, from service/requirements.in.

    python3 ci/relock.py                    # after a change to requirements.in
    python3 ci/relock.py --upgrade          # move the packages it does not name, too
    python3 ci/relock.py --upgrade NAME...  # move these alone
    python3 ci/relock.py --check            # is requirements.txt in step? changes nothing

Each package is pinned to one version, and by sha256 to the wheels pip installs on the
Dockerfile's base image: the amd64 one and the arm64 one. A pure-Python wheel
installs on both and has one hash. uv resolves the versions and keeps those
requirements.txt has already, but for what --upgrade names. Then pip downloads the
wheels in the base image itself, once for each architecture, so pip picks the
wheels it would install.

It needs uv and Docker. Docker runs the other architecture's container under
emulation, which OrbStack and Docker Desktop provide. A Linux host needs QEMU's
binfmt handlers. A version with no wheel for one of the two fails the download:
hold that package at a version that has both, with a line in requirements.in.

--check needs neither, and is the gate's. It exits 0 when requirements.txt holds each
version requirements.in names, 1 when it does not, and 2 on a usage error. The
last line says which.
"""

import argparse
import concurrent.futures
import hashlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WANTED = ROOT / "service" / "requirements.in"
LOCK = ROOT / "service" / "requirements.txt"
PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)")


def canonical(name: str) -> str:
    """A package's name as a wheel's file name and requirements.txt both spell it here."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(text: str) -> dict[str, str]:
    """The version of each package a requirements file pins. Exits naming a line it cannot read."""
    found = {}
    for number, line in enumerate(text.splitlines(), 1):
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        pin = PIN.fullmatch(entry.split(" --hash=", 1)[0].strip())
        if pin is None:
            sys.exit("line %d is not name==version: %s" % (number, entry))
        found[canonical(pin[1])] = pin[2]
    return found


def check() -> int:
    wanted, locked = pins(WANTED.read_text()), pins(LOCK.read_text())
    behind = [
        "%s: requirements.in has %s, requirements.txt has %s" % (name, version, locked.get(name, "none"))
        for name, version in wanted.items()
        if locked.get(name) != version
    ]
    if behind:
        print("Run python3 ci/relock.py and commit service/requirements.txt.\n" + "\n".join(behind))
        print("requirements.txt is behind requirements.in")
        return 1
    print("requirements.txt holds the %d versions requirements.in names" % len(wanted))
    return 0


def resolve(upgrade: list[str] | None, folder: Path) -> dict[str, str]:
    """Every package and version the service needs, from uv."""
    out = folder / "versions.txt"
    # uv keeps the versions of the file it is about to write.
    out.write_text("".join("%s==%s\n" % pin for pin in pins(LOCK.read_text()).items()))
    moves = [] if upgrade is None else ["--upgrade"]
    if upgrade:
        moves = [arg for name in upgrade for arg in ("--upgrade-package", name)]
    platform = ["--python-version", "3.13", "--python-platform", "x86_64-manylinux_2_36"]
    quiet = ["--quiet", "--no-header", "--no-annotate", "--only-binary", ":all:"]
    subprocess.run(["uv", "pip", "compile", *platform, *quiet, *moves, "-o", out, WANTED], check=True)
    return pins(out.read_text())


def wheels(arch: str, base: str, folder: Path) -> dict[str, str]:
    """The sha256 of the wheel pip installs for each package, on one architecture."""
    into = folder / arch
    into.mkdir()
    command = ["docker", "run", "--rm", "--platform", "linux/" + arch]
    mounts = ["-v", "%s:/versions.txt:ro" % (folder / "versions.txt"), "-v", "%s:/wheels" % into]
    pip = ["pip", "download", "--only-binary=:all:", "--no-deps", "-q", "-d/wheels", "-r/versions.txt"]
    subprocess.run([*command, *mounts, base, *pip], check=True)
    return {
        canonical(wheel.name.split("-", 1)[0]): hashlib.sha256(wheel.read_bytes()).hexdigest()
        for wheel in into.glob("*.whl")
    }


def relock(upgrade: list[str] | None) -> int:
    dockerfile = (ROOT / "service" / "Dockerfile").read_text()
    base = next(line.split()[1] for line in dockerfile.splitlines() if line.startswith("FROM "))
    before = pins(LOCK.read_text())
    with tempfile.TemporaryDirectory(dir=ROOT) as name:
        folder = Path(name)
        versions = resolve(upgrade, folder)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            amd64, arm64 = pool.map(lambda arch: wheels(arch, base, folder), ("amd64", "arm64"))
    lines = []
    for package, version in sorted(versions.items()):
        # dict.fromkeys keeps one of two hashes that are the same.
        hashes = dict.fromkeys((amd64[package], arm64[package]))
        lines.append("%s==%s %s\n" % (package, version, " ".join("--hash=sha256:" + h for h in hashes)))
    LOCK.write_text("".join(lines))
    for package in sorted(before.keys() | versions.keys()):
        old, new = before.get(package, "none"), versions.get(package, "none")
        if old != new:
            print("%s: %s to %s" % (package, old, new))
    print("wrote %d packages to service/requirements.txt" % len(lines))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Lock the service's wheels.")
    parser.add_argument("--check", action="store_true", help="only say whether the lock is in step")
    parser.add_argument("--upgrade", nargs="*", metavar="NAME", help="move these packages, or all of them")
    asked = parser.parse_args()
    if asked.check:
        return check()
    return relock(asked.upgrade)


if __name__ == "__main__":
    sys.exit(main())
