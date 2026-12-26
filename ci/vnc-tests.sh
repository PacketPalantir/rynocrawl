#!/usr/bin/env bash
# The VNC view's tests, in the -vnc variant's install.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/tests-vnc.rc"
why="$(unmet)"
[[ -e tests/vnc_test.py ]] || why="the commit has no tests/vnc_test.py"
if [[ -n "$why" ]]; then echo "not run: $why" | tee "$GATE/tests-vnc.txt"; exit 0; fi
sample_memory
suite tests-vnc python -I tests/vnc_test.py
tail -n 60 "$GATE/tests-vnc.txt"
exit 0
