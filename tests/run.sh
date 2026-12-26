#!/bin/sh
# Runs one service test file inside the test image, against a checkout of the
# code, with no network.
#
#   tests/run.sh <checkout> <test file> [NAME=value ...]
#   tests/run.sh . tests/api_test.py ONLY=guard LOG=INFO
#
# <checkout> is a rynocrawl working tree, mounted read-only at /src. The test
# file is a path inside it. Each NAME=value is set in the test's environment:
# ONLY=<text> runs only the tests whose names contain the text, and LOG=<level>
# sets the service's log level.
#
# The image is IMAGE, rynocrawl-test:base by default, built from service/:
#
#   docker build --platform linux/amd64 -t rynocrawl-test:base service/
#
# PLATFORM is the platform the container runs as, linux/amd64 by default. An
# arm64 image, built natively on an arm64 host, runs with PLATFORM=linux/arm64:
#
#   docker build --platform linux/arm64 -t rynocrawl-test:arm64 service/
#   PLATFORM=linux/arm64 IMAGE=rynocrawl-test:arm64 tests/run.sh . tests/api_test.py
#
# The -vnc image, for tests/vnc_test.py, is the same build with --build-arg
# VNC=on, and its test wants the memory the service runs under, since a VNC
# handoff is a second browser:
#
#   docker build --platform linux/amd64 --build-arg VNC=on -t rynocrawl-test:vnc service/
#   IMAGE=rynocrawl-test:vnc MEMORY=3g tests/run.sh . tests/vnc_test.py
#
# The image's own copy of the code does not run. SERVICE_FILE points the test
# at /src/service/service.py and the package beside it. Rebuild the image after a
# change to a file it uses from its own copy: install.sh, requirements.txt,
# browser.lock, the Dockerfile, entrypoint.sh or rynocrawl/egress.py, and for the
# -vnc image novnc.lock or vnc-policies.json.
#
# At most MAX_RUNNING (3) containers named rc-test-* run at once, from any
# checkout; past that, this waits for one to finish. The container is named
# rc-test-<checkout's directory name>-<pid> and is removed when the test ends.
# The exit status is the test's.
set -eu

if [ "$#" -lt 2 ]; then
  echo "usage: tests/run.sh <checkout> <test file> [NAME=value ...]" >&2
  exit 2
fi
src="$(cd "$1" && pwd)"
case "$2" in
  /*) file="$2" ;;
  *) file="$src/$2" ;;
esac
case "$file" in
  "$src"/*) rel="${file#"$src"/}" ;;
  *) echo "run.sh: $2 is not inside $src" >&2; exit 2 ;;
esac
if [ ! -f "$file" ]; then echo "run.sh: no test file at $file" >&2; exit 2; fi
shift 2

image="${IMAGE:-rynocrawl-test:base}"
platform="${PLATFORM:-linux/amd64}"
max="${MAX_RUNNING:-3}"
lane="$(basename "$src" | tr -c 'A-Za-z0-9_.\n-' '-')"
name="rc-test-$lane-$$"

# Each NAME=value becomes -e NAME=value, kept whole if it holds spaces.
n=$#
for kv in "$@"; do
  case "$kv" in
    [A-Za-z_]*=*) set -- "$@" -e "$kv" ;;
    *) echo "run.sh: $kv is not NAME=value" >&2; exit 2 ;;
  esac
done
shift "$n"

# The names the tests load, all on 127.0.0.1 (tests/harness.py). CI's service
# job puts the same names in /etc/hosts.
for h in site.test other.test inside.test denied.test; do
  set -- "$@" --add-host "$h:127.0.0.1"
done

# One run at a time decides whether a slot is free and starts its container,
# so two runs cannot both take the last slot. The lock is a directory holding
# its owner's pid; a lock whose owner is gone is taken over.
lock=/tmp/rc-test.lock
take_lock() {
  until mkdir "$lock" 2>/dev/null; do
    owner="$(cat "$lock/pid" 2>/dev/null || true)"
    if [ -n "$owner" ] && ! kill -0 "$owner" 2>/dev/null; then
      rm -rf "$lock"
      continue
    fi
    sleep 1
  done
  echo "$$" > "$lock/pid"
}
drop_lock() {
  if [ "$(cat "$lock/pid" 2>/dev/null || true)" = "$$" ]; then rm -rf "$lock"; fi
}

started=0
# shellcheck disable=SC2329  # the trap below runs it
cleanup() {
  if [ "$started" = 1 ]; then docker rm -f "$name" > /dev/null 2>&1 || true; fi
  drop_lock
}
trap cleanup EXIT
trap 'exit 130' INT TERM

running() {
  docker ps --filter 'name=^rc-test-' --format '{{.Names}}' | wc -l | tr -d ' '
}

said=0
while :; do
  take_lock
  if [ "$(running)" -lt "$max" ]; then break; fi
  drop_lock
  if [ "$said" = 0 ]; then echo "run.sh: $max rc-test-* containers are running; waiting for a slot" >&2; fi
  said=1
  sleep 10
done

started=1
docker run -d --name "$name" --platform "$platform" --network none --cap-add NET_ADMIN --shm-size 1g --memory "${MEMORY:-2g}" \
  -v "$src:/src:ro" -e SERVICE_FILE=/src/service/service.py "$@" \
  "$image" python -I "/src/$rel" > /dev/null
drop_lock

docker logs -f "$name"
exit "$(docker wait "$name")"
