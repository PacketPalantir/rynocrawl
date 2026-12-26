#!/usr/bin/env bash
# The MCP client's tests, against a fake API on 127.0.0.1. This runs the change's code.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/tests.rc"
if [[ "${RUN_MCP:-true}" == false ]]; then
  echo "skipped: the change touches nothing it checks" | tee "$GATE/tests.txt"
  echo 0 > "$GATE/tests.rc"; echo tests >> "$GATE/skipped"; exit 0
fi
rc=0
scrub python3 -I mcp/test_server.py > "$GATE/tests.txt" 2>&1 || rc=$?
# unittest exits 1 for a failing test and for a crash before any ran;
# only a run that started prints "Ran N tests".
if (( rc != 0 )); then
  if grep -qE '^Ran [0-9]+ tests? in' "$GATE/tests.txt"; then rc=1; else rc=2; fi
fi
echo "$rc" > "$GATE/tests.rc"
tail -n 40 "$GATE/tests.txt"
exit 0
