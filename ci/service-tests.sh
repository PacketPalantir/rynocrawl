#!/usr/bin/env bash
# The smoke check, in part 1, and this part's test files, as tests/parts.py splits every
# tests/*_test.py but those NOT_IN_CI names. They run one after another.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

shopt -s nullglob
suites=(smoke)
for f in tests/*_test.py; do
  t="${f#tests/}"; t="${t%_test.py}"
  if [[ " ${NOT_IN_CI:-} " == *" $t "* ]]; then echo "$f: named in NOT_IN_CI" >> "$GATE/skipped"; fi
done
mapfile -t files < <(python3 -I tests/parts.py "$PART" "$PARTS")
for f in "${files[@]}"; do t="${f#tests/}"; suites+=("tests-${t%_test.py}"); done
for t in "${suites[@]}"; do echo 2 > "$GATE/$t.rc"; done
why="$(unmet)"
if [[ -n "$why" ]]; then
  for t in "${suites[@]}"; do echo "not run: $why" > "$GATE/$t.txt"; done
  echo "not run: $why"; exit 0
fi
sample_memory
if [[ "$PART" == 1 ]]; then
  rc=0; as_camoufox env DATA_DIR=/tmp/smoke timeout --verbose -k 30 600 python -I service/service.py --smoke \
    > "$GATE/smoke.txt" 2>&1 || rc=$?
  (( rc == 0 )) || rc=1
  cat "$GATE/smoke.txt"
else
  echo "smoke: part 1 runs it" >> "$GATE/skipped"; rc=0
fi
echo "$rc" > "$GATE/smoke.rc"
for t in "${suites[@]:1}"; do
  f="tests/${t#tests-}_test.py"
  suite "$t" python -I "$f"
  echo "== $f"; tail -n 40 "$GATE/$t.txt"
done
exit 0
