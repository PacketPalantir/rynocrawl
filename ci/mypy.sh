#!/usr/bin/env bash
# mypy over the tracked Python files, against the service's own libraries:
# service/requirements.txt in a venv of its own, hash-pinned and wheels only as
# service/install.sh installs it, so nothing is built. The change's code can run
# here: mypy asks that venv's interpreter for its paths, which runs the wheels' .pth
# files, and it loads any plugin pyproject.toml names.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/mypy.rc"
mapfile -d '' py < <(git ls-files -z -- '*.py' '*.pyi')
if [[ "${RUN_MYPY:-true}" == false ]]; then
  echo "skipped: the change touches nothing it checks" | tee "$GATE/mypy.txt"
  echo 0 > "$GATE/mypy.rc"; echo mypy >> "$GATE/skipped"; exit 0
elif [[ "$(result install)" != 0 ]]; then
  echo "not run: the install failed" | tee "$GATE/mypy.txt"; exit 0
elif (( ${#py[@]} == 0 )); then
  echo "git ls-files named no Python file" | tee "$GATE/mypy.txt"; exit 0
fi
rc=0
{ uv venv -q --python 3.13 /tmp/svc \
    && scrub uv pip install -q --python /tmp/svc/bin/python \
         --require-hashes --only-binary :all: -r service/requirements.txt
} > "$GATE/mypy.txt" 2>&1 || rc=$?
if (( rc != 0 )); then
  echo "service/requirements.txt did not install into /tmp/svc" | tee -a "$GATE/mypy.txt"; exit 0
fi
scrub uv run --no-sync mypy --cache-dir /tmp/mypy-cache --python-executable /tmp/svc/bin/python \
  -- "${py[@]}" > "$GATE/mypy.txt" 2>&1 || rc=$?
# mypy exits 1 for type errors and 2 for its own failures (a crash, a
# plugin it cannot load, a file it cannot parse). It exits 0 after an
# option in its config it does not know or cannot read, which it
# reports and drops. It also exits 0, saying Success, when
# pyproject.toml is not TOML at all, and then checks with no config.
# Each of these is reported on a line that starts with pyproject.toml:.
if grep -q '^pyproject\.toml:' "$GATE/mypy.txt"; then rc=2
elif (( rc == 0 )) && grep -qE '^Success: no issues found in [0-9]+ source files?$' "$GATE/mypy.txt"; then rc=0
elif (( rc == 1 )) && grep -qE '^Found [0-9]+ errors? in [0-9]+ files? \(checked [0-9]+ source files?\)$' \
       "$GATE/mypy.txt"; then rc=1
else rc=2; fi
echo "$rc" > "$GATE/mypy.rc"
cat "$GATE/mypy.txt"
exit 0
