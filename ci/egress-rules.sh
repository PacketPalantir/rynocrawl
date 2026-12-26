#!/usr/bin/env bash
# Part 1 parses the egress rules the image runs under, which service/entrypoint.sh builds.
# `entrypoint.sh --print-rules` prints them, changes nothing and exits 0, so it runs
# here as camoufox, twice: with SESSION_DENY_ADDRS empty, and with a v4 and a v6
# entry, so an empty set is checked too. Every address is from a documentation range.
#
# A job has no NET_ADMIN, and Forgejo's runner drops --cap-add. Without it `nft -c`
# parses the rules, then fails at its first call to the kernel with "cache
# initialization failed: Operation not permitted". A syntax error is reported before
# that line and fails this check. A value only the kernel refuses, such as a /33
# prefix, passes here: tests/egress_test.py loads the rules for real.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/nft.rc"
: > "$GATE/nft.txt"
if [[ "$PART" != 1 ]]; then
  echo "nft: part 1 parses the rules" >> "$GATE/skipped"
  echo 0 > "$GATE/nft.rc"; exit 0
fi
if [[ ! -e service/entrypoint.sh ]]; then
  echo "skipped: the commit has no service/entrypoint.sh" | tee "$GATE/nft.txt"
  echo "nft: the commit has no service/entrypoint.sh" >> "$GATE/skipped"
  echo 0 > "$GATE/nft.rc"; exit 0
fi
why="$(unmet)"
if [[ -z "$why" ]] && ! command -v nft > /dev/null; then why="nft is not installed"; fi
if [[ -n "$why" ]]; then echo "not run: $why" | tee "$GATE/nft.txt"; exit 0; fi
mkdir -p /tmp/nft-data && chown camoufox: /tmp/nft-data
rc=0
for deny in "" "198.51.100.7 2001:db8:7::/48"; do
  say="SESSION_DENY_ADDRS=\"$deny\""
  n=0
  as_camoufox env DATA_DIR=/tmp/nft-data SEARXNG_URL=http://192.0.2.10:8080 SESSION_DENY_ADDRS="$deny" \
    service/entrypoint.sh --print-rules > "$GATE/rules.nft" 2> "$GATE/rules.err" || n=$?
  if (( n != 0 )); then
    { echo "$say: service/entrypoint.sh --print-rules exited $n"; cat "$GATE/rules.err"; } >> "$GATE/nft.txt"
    rc=1; continue
  fi
  if ! grep -q '[^[:space:]]' "$GATE/rules.nft"; then
    echo "$say: service/entrypoint.sh --print-rules printed nothing" >> "$GATE/nft.txt"
    rc=1; continue
  fi
  echo "== the rules with $say"; cat -n "$GATE/rules.nft"
  n=0; out="$(nft -c -f "$GATE/rules.nft" 2>&1)" || n=$?
  if (( n == 0 )); then
    echo "$say: nft -c accepted the rules, the kernel's check included" >> "$GATE/nft.txt"
  elif [[ -n "$out" ]] && ! grep -qv '^netlink: Error: .*Operation not permitted$' <<< "$out"; then
    echo "$say: nft parsed the rules; the kernel's check needs NET_ADMIN, which this job lacks" >> "$GATE/nft.txt"
  else
    { echo "$say: nft -c refused the rules"; echo "$out"; } >> "$GATE/nft.txt"
    rc=1
  fi
done
echo "$rc" > "$GATE/nft.rc"
cat "$GATE/nft.txt"
exit 0
