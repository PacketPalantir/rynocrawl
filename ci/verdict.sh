#!/usr/bin/env bash
# A job's report, and its result: every check's number read, and the output of each that
# is not 0. It runs after a step failed outright too, so the report says what never
# ran.
#
#   ci/verdict.sh gate | service | vnc
set -uo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

fail=0
report="$GATE/report.md"
: > "$report"
section() {
  printf '### %s\n\n```\n' "$1" >> "$report"
  if [[ -s "$2" ]]; then head -n 150 "$2" >> "$report"
  else echo "(no output here: the step stopped first or never ran; its log has the rest)" >> "$report"; fi
  printf '```\n\n' >> "$report"
}
# 1 is findings. Anything but 0 or 1, or no file, is a check that did
# not run to the end: the run says nothing about the code it skipped.
check() {
  case "$(result "$1")" in
    0) ;;
    1) fail=1; section "$2" "$GATE/$1.txt" ;;
    *) fail=1; section "$1: did not run to the end, so this is not a verdict on the code" "$GATE/$1.txt" ;;
  esac
}

# For sizing the runner, which runs a job beside its others.
memory() {
  peak="$(cat "$GATE/anon.peak" 2>/dev/null)"
  if [[ "$peak" =~ ^[0-9]+$ ]]; then peak="$(( peak / 1048576 )) MiB"; else peak=unknown; fi
  kills="$(awk '$1 == "oom_kill" { print $2 }' /sys/fs/cgroup/memory.events 2>/dev/null)"
  echo "memory in the tests: ${peak} anonymous at peak, sampled each second;" \
       "${kills:-unknown} OOM kills; limit $(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo unknown)"
}

case "${1:-}" in
  gate)
    check install  "install"
    check secrets  "secrets: gitleaks found a credential in this change's commits (rotate it)"
    check ruff     "ruff: findings (accept one only as a per-file-ignore in pyproject.toml, with its reason)"
    check format   "format: files ruff format would change (uv run ruff format)"
    check semgrep  "semgrep: findings"
    check mypy     "mypy: type errors"
    check shellcheck "shellcheck: findings"
    check hadolint "hadolint: service/Dockerfile"
    check osv      "osv: known vulnerabilities this change adds to service/requirements.txt or uv.lock"
    check image    "image: the service or vnc job's container is not service/Dockerfile's base"
    check copies   "copies: the workflow copies differ other than as .github/workflow-diffs/ records"
    check lock     "lock: service/requirements.txt is behind service/requirements.in (python3 ci/relock.py)"
    check tests    "tests: mcp/test_server.py failed"
    # The settings files change no result. They are named for the reviewer.
    if [[ -s "$GATE/settings" ]]; then
      section "settings: files this change edits that a check reads its settings from (read each before merging)" \
        "$GATE/settings"
    fi
    if [[ -s "$GATE/skipped" ]]; then
      printf '### skipped\n\nThe change touches nothing these check: %s\n\n' \
        "$(sort -u "$GATE/skipped" | paste -sd ' ' -)" >> "$report"
    fi
    ;;
  service)
    check install "install: service/install.sh failed on the image's base"
    check seal    "seal"
    check nft     "nft: service/entrypoint.sh --print-rules failed, or nft refused the rules it printed"
    check smoke   "smoke: service.py --smoke failed"
    # The same files the Tests step ran: this part's.
    mapfile -t suites < <(python3 -I tests/parts.py "$PART" "$PARTS" 2> "$GATE/parts.err")
    if (( ${#suites[@]} == 0 )); then
      { echo "tests/parts.py gave part $PART of $PARTS no test files"; cat "$GATE/parts.err"; } > "$GATE/none.txt"
      fail=1; section "tests: none found" "$GATE/none.txt"
    fi
    for f in "${suites[@]}"; do
      t="${f#tests/}"; t="${t%_test.py}"
      [[ " ${NOT_IN_CI:-} " == *" $t "* ]] || check "tests-$t" "tests: $f failed"
    done
    if [[ -s "$GATE/skipped" ]]; then
      { printf '### skipped\n\n'; sort -u "$GATE/skipped" | sed 's/^/- /'; echo; } >> "$report"
    fi
    memory
    ;;
  vnc)
    check install   "install: service/install.sh, then --vnc on, failed on the image's base"
    check seal      "seal"
    check tests-vnc "tests: tests/vnc_test.py failed"
    memory
    ;;
  *) echo "usage: ci/verdict.sh gate | service | vnc" >&2; exit 2 ;;
esac

echo "===== QUALITY REPORT BEGIN ====="
if (( fail )); then echo "Result: FAIL"; else echo "Result: PASS"; fi
echo
cat "$report"
echo "===== QUALITY REPORT END ====="
exit "$fail"
