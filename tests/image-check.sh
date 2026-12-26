#!/usr/bin/env bash
# Checks a service image the way it is meant to run: the entrypoint's refusal
# of host networking and its drop to uid 10001, every test file under the
# image's own egress rules, and a scan of the image for known vulnerabilities
# that have a fix.
#
#   tests/image-check.sh                        build from service/, check, remove
#   tests/image-check.sh rynocrawl-test:base    check an image already built
#   STEPS=scan tests/image-check.sh rynocrawl-test:base
#   tests/image-check.sh --scan-only <image>    the scan alone, for a deployment
#   VNC=on tests/image-check.sh                 the -vnc image, built and checked
#   PLATFORM=linux/arm64 tests/image-check.sh   the arm64 image, on an arm64 host
#
# .github/workflows/image.yml runs it with no image, and again with VNC=on.
# .github/workflows/release.yml runs it against each image a release
# publishes, on a runner of the image's own architecture. It needs bash,
# docker and python3 on the host.
#
# PLATFORM is the platform the image is built for and run as: linux/amd64, the
# default, or linux/arm64. Each runs natively on a host of its architecture,
# and on another under emulation. With an image named, an unset PLATFORM is the
# image's own, as docker image inspect reports it, and a PLATFORM that differs
# from it is refused.
#
# VNC=on is for the -vnc image, built with --build-arg VNC=on. Its steps are
# proofs, tests and scan by default, and its tests step runs
# tests/vnc_test.py alone, with 3 GB of memory: every other test file runs the
# same in both images, and the VNC view starts a second browser.
#
# --scan-only runs the scan step alone against an image that exists, with the
# same pin and sha256 check, and the osv-scanner build for the image's
# platform. It needs bash and docker, and reaches github.com for osv-scanner
# and osv.dev for the advisories. It exits 0 when the image has no known
# vulnerability with a fix, 1 when it has one, 2 on a usage error, an image
# that does not exist or a PLATFORM that does not match it, and 3 when the scan
# did not run to the end: a failed docker save or download, a sha256 that does
# not match the pin, or osv-scanner's own failure. STEPS does not apply.
#
# The steps, in this order, or those STEPS names:
#   proofs  under host networking the entrypoint stops at its network step and
#           loads nothing; the command it starts runs as uid 10001 with CapEff
#           and every other capability set empty; the egress rules load, and
#           egress.require(), the service's own check of them, passes
#   tests   every tests/*_test.py but egress_test.py, each in a container of
#           its own, started as the image is meant to run: the entrypoint with
#           NET_ADMIN, SETUID, SETGID and SETPCAP, EGRESS_RULES on, Docker's
#           init, no-new-privileges, a read-only root with an anonymous /data
#           and the tmpfs mounts the service writes to, on a network made
#           with --internal
#   egress  tests/egress_test.py, on the host, against the image
#   compose compose.yaml starts the image, and its health check passes; with
#           compose.agent.yaml, Compose publishes the session and handoff ports
#           on loopback, or on RYNOCRAWL_ADDRESS
#   scan    osv-scanner, the gate's version and sha256, reads the image's
#           Debian and Python packages and fails on any known vulnerability
#           that has a fixed version. Advisories osv-scanner.toml accepts, and
#           those Debian rates unimportant, are left out, as in osv-scanner's
#           own report.
#
# The tests run the image's own code in /app and the test files of this
# checkout, mounted read-only at /src, so check an image built from the
# checkout's commit. A test file has 10 minutes.
#
# Only the scanner's container has a way out: it downloads osv-scanner and asks
# osv.dev about the packages it found. It runs the image under test with
# python3 as its entrypoint, so the scan needs no other image. The rest run on
# an --internal network, with no network, or stop under host networking before
# they load anything.
#
# GITHUB_TOKEN, when set, goes to `docker build` as the secret GITHUB_TOKEN,
# which service/Dockerfile mounts for install.sh's `camoufox fetch` alone, and
# to nothing else.
#
# At most MAX_RUNNING (3) containers named rc-test-* run at once, from any
# checkout, counted with tests/run.sh's lock. Everything this starts or builds
# is removed when it ends. Exits 0 when every step passes, 1 when one fails,
# and 2 on a usage error.
set -euo pipefail

usage() {
  echo "usage: tests/image-check.sh [<image>] | tests/image-check.sh --scan-only <image>" >&2
  exit 2
}
scan_only=0
if [[ "${1:-}" == --scan-only ]]; then
  [[ $# -eq 2 && -n "$2" ]] || usage
  scan_only=1
  shift
fi
[[ $# -le 1 ]] || usage
case "${1:-}" in -*) usage ;; esac

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

vnc="${VNC:-off}"
case "$vnc" in on | off) ;; *)
  echo "image-check: VNC is '$vnc'; it takes on or off" >&2
  exit 2
  ;;
esac
if [[ "$vnc" == on ]]; then default_steps="proofs tests scan"; else default_steps="proofs tests egress compose scan"; fi
steps="${STEPS:-$default_steps}"
if ((scan_only)); then steps=scan; fi
for s in $steps; do
  case "$s" in proofs | tests | egress | compose | scan) ;; *)
    echo "image-check: STEPS holds '$s'; the steps are proofs, tests, egress, compose and scan" >&2
    exit 2
    ;;
  esac
done
[[ -n "${steps// /}" ]] || usage
max="${MAX_RUNNING:-3}"
platform="${PLATFORM:-}"
case "$platform" in "" | linux/amd64 | linux/arm64) ;; *)
  echo "image-check: PLATFORM is '$platform'; it takes linux/amd64 or linux/arm64" >&2
  exit 2
  ;;
esac
# A named image is checked as the platform it was built for. Another platform
# would run it under emulation, or pull that platform's image for a registry's
# tag, and check something else.
if [[ $# -eq 1 ]]; then
  image_platform="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$1")" || {
    echo "image-check: no image $1" >&2
    exit 2
  }
  case "$image_platform" in linux/amd64 | linux/arm64) ;; *)
    echo "image-check: $1 is a $image_platform image; the check takes linux/amd64 or linux/arm64" >&2
    exit 2
    ;;
  esac
  if [[ -n "$platform" && "$platform" != "$image_platform" ]]; then
    echo "image-check: PLATFORM is $platform, and $1 is a $image_platform image" >&2
    exit 2
  fi
  platform="$image_platform"
fi
platform="${platform:-linux/amd64}"
arch="${platform#linux/}"
# The gate's osv-scanner, with a sha256 for each architecture.
# shellcheck source=ci/tools.env
. "$root/ci/tools.env"

token="${GITHUB_TOKEN:-}"
unset GITHUB_TOKEN

prefix="rc-test-image-$$"
net="rc-image-$$"
lock=/tmp/rc-test.lock
work="$(mktemp -d)"
built=""

# tests/run.sh's lock: a directory holding its owner's pid, taken over when the
# owner is gone.
take_lock() {
  local owner
  until mkdir "$lock" 2> /dev/null; do
    owner="$(cat "$lock/pid" 2> /dev/null || true)"
    if [[ -n "$owner" ]] && ! kill -0 "$owner" 2> /dev/null; then
      rm -rf "$lock"
      continue
    fi
    sleep 1
  done
  echo "$$" > "$lock/pid"
}
drop_lock() {
  if [[ "$(cat "$lock/pid" 2> /dev/null || true)" == "$$" ]]; then rm -rf "$lock"; fi
}

cleanup() {
  docker ps -aq --filter "name=^$prefix-" | while read -r id; do
    docker rm -f -v "$id" > /dev/null 2>&1 || true
  done
  docker network rm "$net" "$prefix-compose_default" > /dev/null 2>&1 || true
  docker volume rm "$prefix-compose-data" > /dev/null 2>&1 || true
  if [[ -n "$built" ]]; then docker image rm "$built" > /dev/null 2>&1 || true; fi
  drop_lock
  rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# docker run -d with these arguments, once a slot is free. The lock is held
# from the count to the start, so two runs cannot take the last slot.
launch() {
  local said=0 rc=0
  while :; do
    take_lock
    if (($(docker ps --filter 'name=^rc-test-' --format '{{.Names}}' | wc -l) < max)); then break; fi
    drop_lock
    if ((!said)); then echo "image-check: $max rc-test-* containers are running; waiting for a slot" >&2; fi
    said=1
    sleep 10
  done
  docker run -d "$@" > /dev/null || rc=$?
  drop_lock
  return "$rc"
}

# Waits for a container to end, keeps its output in $work/<name>.log, removes
# it with its anonymous /data, and prints its exit status.
finish() {
  local rc
  rc="$(docker wait "$1")" || rc=125
  docker logs "$1" > "$work/$1.log" 2>&1 || true
  docker rm -f -v "$1" > /dev/null 2>&1 || true
  echo "$rc"
}

failed=0
ok() { echo "ok    $*"; }
bad() {
  failed=$((failed + 1))
  echo "FAIL  $1"
  if [[ -n "${2:-}" && -s "$2" ]]; then tail -n "${3:-40}" "$2" | sed 's/^/      /'; fi
}

# The memory each container has: the service's own, and room for the VNC
# view's X server and second browser in the -vnc image.
if [[ "$vnc" == on ]]; then memory=3g; else memory=2g; fi
# The flags the image is meant to run with, other than the network and the
# capabilities. The tmpfs mounts hold Firefox's profiles, fontconfig's cache
# and the font list Camoufox writes at each launch. --rm is not used: finish()
# reads the log first, then removes the container and its /data.
hardened=(
  --platform "$platform" --init --security-opt no-new-privileges:true
  --pids-limit 4096 --shm-size 1g --memory "$memory"
  --read-only -v /data
  --tmpfs "/tmp:nosuid,size=512m"
  --tmpfs "/home/camoufox/.cache/fontconfig:uid=10001,gid=10001,mode=0700,size=64m"
  --tmpfs "/home/camoufox/.cache/camoufox/fontconfig:uid=10001,gid=10001,mode=0700,size=16m"
  -e EGRESS_RULES=on
)
four=(--cap-drop ALL --cap-add NET_ADMIN --cap-add SETUID --cap-add SETGID --cap-add SETPCAP)
no_net_admin=(--cap-drop ALL --cap-add SETUID --cap-add SETGID --cap-add SETPCAP)
# The names the tests load, all on 127.0.0.1 (tests/harness.py).
hosts=()
for h in site.test other.test inside.test denied.test; do hosts+=(--add-host "$h:127.0.0.1"); done

proofs() {
  local name rc
  # Without NET_ADMIN first. Were the entrypoint's check gone, the load would
  # then fail for want of it, and never put the rules' drop policy on the
  # host's own network. Only once the check has stopped it there does the
  # image get all four.
  name="$prefix-hostnet"
  if ! launch --name "$name" --network host "${no_net_admin[@]}" "${hardened[@]}" "$image" true; then
    bad "host networking: the container did not start"
    return
  fi
  rc="$(finish "$name")"
  if [[ "$rc" != 78 ]] || ! grep -q '^entrypoint: step network:' "$work/$name.log"; then
    bad "host networking without NET_ADMIN ended $rc, before or past the network step" "$work/$name.log"
    return
  fi
  name="$prefix-hostnet4"
  if ! launch --name "$name" --network host "${four[@]}" "${hardened[@]}" "$image" true; then
    bad "host networking: the container did not start"
    return
  fi
  rc="$(finish "$name")"
  if [[ "$rc" == 78 ]] && grep -q '^entrypoint: step network:' "$work/$name.log"; then
    ok "host networking stops at the entrypoint's network step, with or without NET_ADMIN"
  else
    bad "host networking with the four capabilities ended $rc, past the network step" "$work/$name.log"
  fi

  # The command the entrypoint starts reports its own credentials and runs
  # the service's check of the rules.
  name="$prefix-drop"
  local probe
  probe="$(
    cat << 'EOF'
import json, os, sys
sys.path.insert(0, "/app")
from rynocrawl import egress
with open("/proc/self/status", encoding="utf-8") as f:
    st = dict(line.rstrip("\n").split(":\t", 1) for line in f if ":\t" in line)
egress.require()
print("PROOF " + json.dumps({
    "uid": os.getuid(), "gid": os.getgid(), "groups": os.getgroups(),
    "caps": {k: st[k] for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")},
    "no_new_privs": st["NoNewPrivs"], "egress": egress.status(),
}), flush=True)
EOF
  )"
  if ! launch --name "$name" --network "$net" "${four[@]}" "${hardened[@]}" "$image" python -I -c "$probe"; then
    bad "the drop and the egress rules: the container did not start"
    return
  fi
  rc="$(finish "$name")"
  python3 -I - "$work/$name.log" "$rc" << 'EOF' || failed=$((failed + 1))
import json, re, sys

log = open(sys.argv[1], encoding="utf-8", errors="replace").read()
rc = sys.argv[2]
zero = "0" * 16
report = next((json.loads(line[6:]) for line in log.splitlines() if line.startswith("PROOF ")), None)
loaded = re.search(r"^entrypoint: egress rules loaded, (\d+) rules in inet rynocrawl_guard$", log, re.M)
problems = []
if rc != "0" or report is None:
    problems.append("the command ended %s without its report" % rc)
else:
    if (report["uid"], report["gid"]) != (10001, 10001) or report["groups"] not in ([], [10001]):
        problems.append("it runs as uid %(uid)s gid %(gid)s groups %(groups)s" % report)
    problems += ["%s is %s" % (k, v) for k, v in report["caps"].items() if v != zero]
    if report["no_new_privs"] != "1":
        problems.append("NoNewPrivs is %s" % report["no_new_privs"])
    if not loaded or int(loaded.group(1)) < 1:
        problems.append("the entrypoint did not say it loaded the egress rules")
    elif report["egress"].get("state") != "on" or report["egress"].get("rules") != int(loaded.group(1)):
        problems.append("egress.require() reports %s" % report["egress"])
if problems:
    print("FAIL  the drop and the egress rules: " + "; ".join(problems))
    print("\n".join("      " + line for line in log.splitlines()[-30:]))
    sys.exit(1)
print("ok    the command runs as uid 10001, CapEff %s and every other set empty, NoNewPrivs 1" % zero)
print("ok    the egress rules load, %s rules read back from the kernel, and egress.require() reports %s"
      % (loaded.group(1), report["egress"]))
EOF
}

tests() {
  local f name rc started
  shopt -s nullglob
  local files=(tests/*_test.py)
  shopt -u nullglob
  if [[ "$vnc" == on ]]; then files=(tests/vnc_test.py); fi
  if ((${#files[@]} == 0)); then
    bad "no tests/*_test.py in the checkout"
    return
  fi
  for f in "${files[@]}"; do
    [[ "$f" != tests/egress_test.py ]] || continue
    name="$prefix-$(basename "$f" _test.py)"
    started=$SECONDS
    echo "      $f ..."
    if ! launch --name "$name" --network "$net" "${four[@]}" "${hardened[@]}" "${hosts[@]}" \
      -v "$root:/src:ro" "$image" timeout --verbose -k 30 600 python -I "/src/$f"; then
      bad "$f: the container did not start"
      continue
    fi
    rc="$(finish "$name")"
    if [[ "$rc" == 0 ]]; then
      ok "$f: $(tail -n 1 "$work/$name.log") ($((SECONDS - started))s)"
    elif grep -qE '^(all [0-9]+ passed|[0-9]+ of [0-9]+ failed)$' "$work/$name.log"; then
      bad "$f: $(grep -E '^[0-9]+ of [0-9]+ failed$' "$work/$name.log" | tail -n 1) ($((SECONDS - started))s)" \
        "$work/$name.log" 60
    else
      bad "$f ended $rc and did not run to the end ($((SECONDS - started))s)" "$work/$name.log" 60
    fi
  done
}

egress() {
  local rc=0
  EGRESS_IMAGE="$image" MAX_RUNNING="$max" PLATFORM="$platform" python3 -I tests/egress_test.py || rc=$?
  if ((rc == 0)); then ok "tests/egress_test.py"; else bad "tests/egress_test.py ended $rc"; fi
}

# The image under compose.yaml as users start it: its capabilities, mounts and
# health check. A name of its own for the container and the volume, and no
# published port, keep it apart from a rynocrawl this machine runs.
composed() {
  local rc=0 compose
  mkdir -p "$work/compose"
  cp compose.yaml "$work/compose/"
  cat > "$work/compose/apart.yaml" << EOF
services:
  rynocrawl:
    container_name: $prefix-compose
    platform: $platform
    restart: "no"
    ports: !reset []
volumes:
  rynocrawl-data:
    name: $prefix-compose-data
EOF
  compose=(env "RYNOCRAWL_IMAGE=$image" docker compose -p "$prefix-compose"
    -f "$work/compose/compose.yaml" -f "$work/compose/apart.yaml")
  "${compose[@]}" up -d --wait --wait-timeout 180 > "$work/compose.log" 2>&1 || rc=$?
  if ((rc != 0)); then "${compose[@]}" logs >> "$work/compose.log" 2>&1 || true; fi
  "${compose[@]}" down -v > /dev/null 2>&1 || true
  if ((rc == 0)); then
    ok "compose.yaml starts the image, and it is healthy"
  else
    bad "compose.yaml did not start a healthy service" "$work/compose.log"
  fi
  agent_ports 127.0.0.1
  agent_ports 192.0.2.10 RYNOCRAWL_ADDRESS=192.0.2.10
}

# agent_ports <address> [<setting>]: the ports Compose reads from both files. They
# are not opened, since this machine may run a rynocrawl on them.
agent_ports() {
  local at="$1" got want
  want="127.0.0.1:3002:3002 $at:3010:3010 $at:3011:3011"
  shift
  cp compose.yaml compose.agent.yaml "$work/compose/"
  got="$(env -u RYNOCRAWL_ADDRESS "$@" docker compose --project-directory "$work/compose" \
    -f "$work/compose/compose.yaml" -f "$work/compose/compose.agent.yaml" config --format json 2> "$work/agent.log" \
    | python3 -I -c 'import json, sys
ports = json.load(sys.stdin)["services"]["rynocrawl"]["ports"]
print(*sorted("{host_ip}:{published}:{target}".format(**p) for p in ports))' 2>> "$work/agent.log")" || true
  # Sorted as text, a 192 address comes after 127.0.0.1.
  if [[ "$got" == "$want" ]]; then
    ok "compose.agent.yaml publishes its ports on $at"
  else
    echo "wanted $want, and got $got" >> "$work/agent.log"
    bad "compose.agent.yaml does not publish its ports on $at" "$work/agent.log"
  fi
}

# 0 clean, 1 findings, 3 when the scan did not run to the end.
scan_rc=3
scan() {
  local name rc want
  # The scanner runs in the image under test, so it is osv-scanner's build for
  # the image's architecture, checked against that build's own sha256.
  case "$arch" in
    amd64) want="$OSV_SHA256" ;;
    arm64) want="$OSV_SHA256_ARM64" ;;
    *)
      bad "scan: no sha256 is pinned for osv-scanner $OSV_VERSION's linux_$arch build"
      return
      ;;
  esac
  mkdir -p "$work/scan" "$work/prog"
  if ! docker save "$image" -o "$work/scan/image.tar"; then
    bad "scan: docker save failed"
    return
  fi
  if [[ -f osv-scanner.toml ]]; then cp osv-scanner.toml "$work/scan/"; fi
  cat > "$work/prog/scan.py" << 'EOF'
"""Downloads osv-scanner, checks its sha256, scans /scan/image.tar and fails on
any known vulnerability that has a fixed version. Exits 0 clean, 1 on findings,
2 when the scan did not run to the end."""

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request

version, want, arch = os.environ["OSV_VERSION"], os.environ["OSV_SHA256"], os.environ["OSV_ARCH"]
url = "https://github.com/google/osv-scanner/releases/download/%s/osv-scanner_linux_%s" % (version, arch)
try:
    urllib.request.urlretrieve(url, "/tmp/osv")
except OSError as exc:
    print("osv-scanner %s did not download: %s" % (version, exc))
    sys.exit(2)
with open("/tmp/osv", "rb") as f:
    got = hashlib.sha256(f.read()).hexdigest()
if got != want:
    print("osv-scanner %s is sha256 %s, and the pin is %s" % (version, got, want))
    sys.exit(2)
os.chmod("/tmp/osv", 0o755)
# The baseimage enricher asks deps.dev which base image each layer came from.
# It changes no finding, and without it the scan reaches osv.dev alone.
args = ["/tmp/osv", "scan", "image", "--archive", "--x-disable-plugins", "baseimage"]
args += ["--format", "json", "--output-file", "/tmp/osv.json"]
if os.path.exists("/scan/osv-scanner.toml"):
    args += ["--config", "/scan/osv-scanner.toml"]
# 0 for nothing found and 1 for findings. Anything else is the scanner's failure.
done = subprocess.run([*args, "/scan/image.tar"], capture_output=True, text=True, check=False)
if done.returncode not in (0, 1):
    print("osv-scanner exited %d:\n%s" % (done.returncode, done.stderr[-3000:]))
    sys.exit(2)
with open("/tmp/osv.json", encoding="utf-8") as f:
    data = json.load(f)


def norm(name):
    return re.sub(r"[-_.]+", "-", (name or "").lower())


# One line per advisory group and source package. osv-scanner groups aliases,
# and lists a source package once per binary package built from it.
fixable, unfixed = {}, set()
for result in data.get("results") or []:
    for pkg in result.get("packages") or []:
        p = pkg["package"]
        records = {v["id"]: v for v in pkg.get("vulnerabilities") or []}
        for group in pkg.get("groups") or []:
            analysis = group.get("experimental_analysis") or {}
            if analysis and all(a.get("unimportant") for a in analysis.values()):
                continue
            fixed = set()
            for vid in group["ids"]:
                for aff in (records.get(vid) or {}).get("affected") or []:
                    ap = aff.get("package") or {}
                    if (norm(ap.get("name")), ap.get("ecosystem")) != (norm(p["name"]), p["ecosystem"]):
                        continue
                    for rng in aff.get("ranges") or []:
                        fixed.update(e["fixed"] for e in rng.get("events") or [] if "fixed" in e)
            key = (p["ecosystem"], p["name"], p["version"], " ".join(group["ids"]))
            if not fixed:
                unfixed.add(key)
                continue
            entry = fixable.setdefault(key, {"from": set(), "fixed": set(), "severity": group.get("max_severity")})
            entry["from"].add(p.get("os_package_name") or p["name"])
            entry["fixed"] |= fixed
for (eco, name, ver, ids), e in sorted(fixable.items()):
    sev = " severity %s" % e["severity"] if e["severity"] else ""
    print("%s %s %s (%s): %s, fixed in %s%s" % (eco, name, ver, ", ".join(sorted(e["from"])), ids,
                                               ", ".join(sorted(e["fixed"])), sev))
packages = {k[:3] for k in fixable}
print("%d known vulnerabilities with a fix, in %d packages; %d without a fix are not counted"
      % (len(fixable), len(packages), len(unfixed)))
sys.exit(1 if fixable else 0)
EOF
  # The image under test, which has Python and a CA bundle, as a plain
  # container: its entrypoint and health check are not run.
  name="$prefix-scan"
  if ! launch --name "$name" --platform "$platform" --entrypoint python3 --no-healthcheck -w /tmp \
    -v "$work/scan:/scan:ro" -v "$work/prog:/prog:ro" \
    -e OSV_VERSION="$OSV_VERSION" -e OSV_SHA256="$want" -e OSV_ARCH="$arch" "$image" -I /prog/scan.py; then
    bad "scan: the scanner's container did not start"
    return
  fi
  rc="$(finish "$name")"
  rm -f "$work/scan/image.tar"
  case "$rc" in
    0)
      scan_rc=0
      ok "osv-scanner $OSV_VERSION: $(tail -n 1 "$work/$name.log")"
      ;;
    1)
      # Python exits 1 on an uncaught error too, so findings need their count line.
      if grep -qE '^[1-9][0-9]* known vulnerabilities with a fix, in [0-9]+ packages; ' "$work/$name.log"; then
        scan_rc=1
        bad "osv-scanner $OSV_VERSION found known vulnerabilities with a fix" "$work/$name.log" 200
      else
        bad "osv-scanner $OSV_VERSION: the scan did not run to the end" "$work/$name.log"
      fi
      ;;
    *) bad "osv-scanner $OSV_VERSION did not run to the end ($rc)" "$work/$name.log" ;;
  esac
}

# The run is one function, so bash has read all of it before any of it runs,
# and an edit to this file during a run cannot change what runs.
main() {
  if [[ $# -eq 1 ]]; then
    # Its platform, read above, showed that it exists.
    image="$1"
  else
    image="rynocrawl-image-check:$$"
    built="$image"
    echo "== building $image from service/, VNC=$vnc, for $platform"
    build=(build --platform "$platform" --build-arg "VNC=$vnc" -t "$image")
    if [[ -n "$token" ]]; then
      GITHUB_TOKEN="$token" docker "${build[@]}" --secret id=GITHUB_TOKEN,env=GITHUB_TOKEN service/
    else
      docker "${build[@]}" service/
    fi
  fi
  token=""

  case " $steps " in *" proofs "* | *" tests "*) docker network create --internal "$net" > /dev/null ;; esac
  results=()
  for s in $steps; do
    echo "== $s"
    before=$failed
    started=$SECONDS
    case "$s" in proofs) proofs ;; tests) tests ;; egress) egress ;; compose) composed ;; scan) scan ;; esac
    if ((failed == before)); then results+=("$s passed"); else results+=("$s FAILED"); fi
    echo "   $s: $((SECONDS - started))s"
  done
  summary=""
  for r in "${results[@]}"; do summary="${summary:+$summary, }$r"; done
  echo "== $image: $summary, in ${SECONDS}s"
  if ((scan_only)); then exit "$scan_rc"; fi
  if ((failed)); then
    echo "image check failed"
    exit 1
  fi
  echo "image check passed"
}

main "$@"
