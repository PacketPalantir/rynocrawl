#!/bin/sh
# Runs one step of the handoff spike (H0) in an image, with no
# network, as tests/run.sh runs a test file.
#
#   tests/spike/h0.sh <image> <step> [args...]
#   tests/spike/h0.sh rynocrawl-test:h0-vnc memory
#   tests/spike/h0.sh rynocrawl-test:h0 sh -c 'du -sxm /'
#
# <step> is a step of tests/spike/h0_spike.py (variant, memory, xserver, keys,
# typing, fingerprint, policies), or any command to run in the image as it is. The
# checkout is mounted read-only at /src, and OUT, a directory on the Docker
# host (default: a new one under TMPDIR), at /out for the screenshots and the
# JSON each step writes. The container runs through the image's entrypoint,
# with NET_ADMIN for its egress rules, and the 3 GB memory cap the service runs
# under.
#
# It takes tests/run.sh's lock and its count of rc-test-* containers, so at
# most MAX_RUNNING (3) run at once across every lane. The container is named
# rc-test-h0-<pid> and removed when the step ends.
set -eu

if [ "$#" -lt 2 ]; then
  echo "usage: tests/spike/h0.sh <image> <step> [args...]" >&2
  exit 2
fi
image="$1"
shift
src="$(cd "$(dirname "$0")/../.." && pwd)"
out="${OUT:-$(mktemp -d "${TMPDIR:-/tmp}/h0-spike.XXXXXX")}"
mkdir -p "$out"
chmod 0777 "$out"
max="${MAX_RUNNING:-3}"
name="rc-test-h0-$$"

case "$1" in
  variant | memory | xserver | keys | typing | fingerprint | policies) set -- python -I /src/tests/spike/h0_spike.py "$@" ;;
esac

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
cleanup() {
  if [ "$started" = 1 ]; then docker rm -f "$name" > /dev/null 2>&1 || true; fi
  drop_lock
}
trap cleanup EXIT
trap 'exit 130' INT TERM

running() {
  docker ps --filter 'name=^rc-test-' --format '{{.Names}}' | wc -l | tr -d ' '
}

while :; do
  take_lock
  if [ "$(running)" -lt "$max" ]; then break; fi
  drop_lock
  sleep 10
done

started=1
docker run -d --name "$name" --platform linux/amd64 --network none --cap-add NET_ADMIN \
  --shm-size 1g --memory 3g -v "$src:/src:ro" -v "$out:/out" -e OUT=/out \
  -e SERVICE_FILE=/src/service/service.py "$image" "$@" > /dev/null
drop_lock

docker logs -f "$name"
rc="$(docker wait "$name")"
echo "h0.sh: $image $*: exit $rc, output in $out" >&2
exit "$rc"
