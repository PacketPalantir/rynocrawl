#!/usr/bin/env bash
# Install the gate's Python tools from uv.lock. A failure here is the change's (uv.lock
# out of step with pyproject.toml) or a download's. The checks that need the tools
# then report that they did not run.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/install.rc"
if [[ "${RUN_LINT:-true}${RUN_FMT:-true}${RUN_SEMGREP:-true}${RUN_MYPY:-true}${RUN_SHELL:-true}" != *true* ]]; then
  echo "skipped: no check that needs the tools has anything to check" | tee "$GATE/install.txt"
  echo 0 > "$GATE/install.rc"; exit 0
fi
# Wheels alone, so that no package's build script runs, and the job's
# tokens scrubbed: the change chooses what uv.lock pins.
rc=0
scrub uv sync --locked --group dev --no-build > "$GATE/install.txt" 2>&1 || rc=$?
cat "$GATE/install.txt"
(( rc == 0 )) && echo 0 > "$GATE/install.rc"
exit 0
