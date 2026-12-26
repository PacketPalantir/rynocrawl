#!/bin/sh
# The image's entrypoint: loads the container's egress rules as root, drops to
# the service's user with no capabilities, and runs the command under both.
#
#   entrypoint.sh <command> [args...]
#   entrypoint.sh --drop-only <command> [args...]
#   entrypoint.sh --print-rules
#   entrypoint.sh --dropped <command> [args...]     its own last step
#
# Every command the image runs comes through here, the service and a one-off
# `docker run <image> python -I -` alike. It needs to start as root with
# NET_ADMIN (to load the rules) and SETUID, SETGID and SETPCAP (to drop).
# rynocrawl/egress.py says what the rules are.
#
# Each step that fails stops the container, naming the step. The command runs
# without the rules only with EGRESS_RULES=off, or with --drop-only, which does not
# check that they are loaded.
#
# --print-rules prints the rules the settings give, for `nft -c -f`, and loads
# nothing. It needs no root, and prints nothing else. It resolves the hosts of
# SEARXNG_URL and EXTRACT_URL, so it needs DNS when one is a name.
#
# --drop-only skips the rules and only drops. It is for a command started
# inside a running container, where the rules are already loaded: the image's
# HEALTHCHECK, which Docker starts as root.
set -eu

uid=10001
home=/home/camoufox
# egress.py beside this script: /app in the image, service/ in a checkout,
# where CI runs --print-rules.
egress="$(cd "$(dirname "$0")" && pwd)/rynocrawl/egress.py"

fail() {
  echo "entrypoint: step $1: $2" >&2
  exit 78
}

# The name of an interface that only a host's own network namespace holds, or
# nothing: a bridge, the host end of a veth pair, or a physical card. Under host
# networking the container's namespace is the host's, and the rules' drop
# policy would cut the whole host off from its network and outlive the
# container.
host_interface() {
  for dev in /sys/class/net/*; do
    name="${dev##*/}"
    case "$name" in
      docker0 | podman* | cni-* | br-* | virbr* | veth*) echo "$name"; return 0 ;;
    esac
    if [ -e "$dev/device" ]; then
      echo "$name"
      return 0
    fi
  done
  return 1
}

if [ "${1:-}" = --print-rules ]; then
  exec python -I "$egress" --rules
fi

# The last step, run by the setpriv at the foot of this file: the drop is
# checked from the inside before the command starts. setpriv leaves the
# bounding set whole, without an error, when SETPCAP is missing.
if [ "${1:-}" = --dropped ]; then
  shift
  [ "$(id -u)" = "$uid" ] || fail drop "still uid $(id -u) after setpriv"
  for field in CapPrm CapEff CapBnd CapAmb; do
    got="$(awk -v f="$field:" '$1 == f { print $2 }' /proc/self/status)"
    [ "$got" = 0000000000000000 ] \
      || fail drop "$field is ${got:-unreadable} after setpriv. The container needs SETUID, SETGID and SETPCAP to drop its capabilities"
  done
  [ "$(awk '$1 == "NoNewPrivs:" { print $2 }' /proc/self/status)" = 1 ] || fail drop "no-new-privs is not set"
  exec "$@"
fi

rules=on
if [ "${1:-}" = --drop-only ]; then
  rules=skip
  shift
else
  case "${EGRESS_RULES:-on}" in
    on) ;;
    off) rules=off ;;
    *) fail settings "EGRESS_RULES is '${EGRESS_RULES}', and it is on or off" ;;
  esac
fi
[ "$#" -gt 0 ] || fail command "no command to run"

export HOME="$home"
me="$(id -u)" || fail user "id -u failed"

if [ "$rules" = on ]; then
  [ "$me" = 0 ] || fail user "started as uid $me. Loading the egress rules needs root: remove the user setting, or set EGRESS_RULES=off"
  if dev="$(host_interface)"; then
    fail network "this container shares the host's network: $dev is here. The egress rules would apply to the whole host. Run it on a bridge network, the default; EGRESS_RULES=off runs it without the rules"
  fi
  text="$(python -I "$egress" --rules)" || fail rules "the rules could not be built from the settings"
  printf '%s' "$text" | nft -f - \
    || fail load "nft refused the rules. The container needs the NET_ADMIN capability, and a kernel with nf_tables"
  # Read back from the kernel, so the count is of rules that are loaded.
  listed="$(nft list chain inet rynocrawl_guard output)" || fail verify "the table is not there after loading it"
  count="$(printf '%s\n' "$listed" | grep -c -E '(accept|reject)')" || fail verify "the output chain holds no rule"
  export EGRESS_RULE_COUNT="$count"
  # To stderr, like every line of this file's own: stdout is the command's.
  echo "entrypoint: egress rules loaded, $count rules in inet rynocrawl_guard" >&2
elif [ "$rules" = off ]; then
  echo "entrypoint: EGRESS_RULES=off, so no egress rules are loaded" >&2
fi

# Already the service's user, or another: nothing to drop, and no way to.
if [ "$me" != 0 ]; then
  exec "$@"
fi

command -v setpriv > /dev/null || fail drop "setpriv is not installed"
# setpriv exits without running the command if any part of the drop fails.
exec setpriv --reuid "$uid" --regid "$uid" --clear-groups \
  --bounding-set -all --inh-caps -all --ambient-caps -all --no-new-privs "$0" --dropped "$@"
