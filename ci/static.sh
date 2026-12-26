#!/usr/bin/env bash
# The checks that read the tree: ruff, ruff format, Semgrep, shellcheck, hadolint, the
# base image of the jobs, the two copies of each workflow, and the service's lock.
#
# Four run code the change chooses, each with the job's tokens scrubbed. Semgrep and
# the shell check start from the environment uv.lock pins, and so run its packages'
# .pth files. The copies check and the lock check are scripts in the tree.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

# A check the change gives nothing to check is skipped, and says so.
want() { [[ "${1:-true}" != false ]]; }
skip() { echo "skipped: the change touches nothing it checks" > "$GATE/$1.txt"
         touch "$GATE/$1.skipped"; echo "$1" >> "$GATE/skipped"; }

for check in ruff format semgrep shellcheck hadolint image copies lock; do echo 2 > "$GATE/$check.rc"; done

# Each tool checks a file named to it even when the change's config
# excludes it (exclude, extend-exclude, .semgrepignore), unless that
# config sets ruff's force-exclude, which the command line turns off
# again. Named nothing, ruff and Semgrep fall back to the whole
# directory and its excludes, so an empty list is a check that did
# not run. The files follow --, so a file named like an option is
# read as a file. An empty one named --severity=INFO would otherwise
# leave Semgrep only its INFO rules.
mapfile -d '' py < <(git ls-files -z -- '*.py' '*.pyi')
mapfile -d '' fmt < <(git ls-files -z -- '*.py' '*.pyi' '*.md')
mapfile -d '' sh < <(git ls-files -z -- '*.sh')
mapfile -d '' all < <(git ls-files -z)
echo "named: ${#py[@]} Python files to lint, ${#fmt[@]} files to format," \
  "${#sh[@]} shell scripts, ${#all[@]} files to Semgrep"

# --ignore-noqa, as Semgrep has --disable-nosem: an accepted finding is
# a per-file-ignore in pyproject.toml with its reason, never a comment
# on the line. ruff exits 1 for findings, a file it cannot parse among
# them, and 2 for its own failure (a rule or config it cannot read).
rc=0
if ! want "$RUN_LINT"; then skip ruff
elif (( ${#py[@]} )); then
  uv run --no-sync ruff check --ignore-noqa --output-format concise --config 'force-exclude = false' \
    -- "${py[@]}" \
    > "$GATE/ruff.txt" 2>&1 || rc=$?
else echo "git ls-files named no Python file" > "$GATE/ruff.txt"; rc=2; fi
if (( rc > 1 )); then rc=2; fi
echo "$rc" > "$GATE/ruff.rc"

# One commit formatted the tree (.git-blame-ignore-revs names it). The
# Markdown files are named too, for the Python blocks in the READMEs.
# ruff format exits 1 for a file it would change and 2 for its own
# failure (a syntax error, a config it cannot read).
rc=0
if ! want "$RUN_FMT"; then skip format
elif (( ${#fmt[@]} )); then
  uv run --no-sync ruff format --check --output-format concise --config 'force-exclude = false' \
    -- "${fmt[@]}" \
    > "$GATE/format.txt" 2>&1 || rc=$?
else echo "git ls-files named no file to format" > "$GATE/format.txt"; rc=2; fi
if (( rc > 1 )); then rc=2; fi
echo "$rc" > "$GATE/format.rc"

# --disable-nosem: a change cannot silence a finding with a comment.
# Five rules are off, each by the id Semgrep gives it under /tmp/rules:
#   is-function-without-parentheses  takes ipaddress's is_global and
#     is_private, which are properties, for methods called without ()
#   return-not-in-function  takes the lambdas in a dict literal for a
#     return outside any function
#   dangerous-subprocess-use-audit  an audit rule, marking every
#     subprocess call for review. Each is an argv list with no shell,
#     and ruff's S603 and S607 accept them in pyproject.toml, with reasons
#   last-user-is-root  the image ends as root on purpose: its entrypoint
#     loads the egress rules, then drops to uid 10001 with no
#     capabilities before anything else runs (service/entrypoint.sh)
#   raw-html-format  a Django rule: any name `request` is its source and
#     only Django's escape clears it. The service answers only JSON,
#     and what it found were the tests' fixture sites
rc=0
if ! want "$RUN_SEMGREP"; then skip semgrep
elif (( ${#all[@]} == 0 )); then
  echo "git ls-files named no file" > "$GATE/semgrep.txt"; rc=2
elif download "https://github.com/semgrep/semgrep-rules/archive/${RULES_COMMIT}.tar.gz" \
       /tmp/rules.tgz "$RULES_SHA256"; then
  mkdir -p /tmp/rules && tar -xzf /tmp/rules.tgz -C /tmp/rules --strip-components=1
  r=tmp.rules.python
  scrub uv run --no-sync semgrep scan --metrics off --disable-version-check --quiet --error --strict \
    --disable-nosem --json-output="$GATE/semgrep.json" \
    --exclude-rule "$r.lang.maintainability.is-function-without-parentheses" \
    --exclude-rule "$r.lang.maintainability.return-not-in-function" \
    --exclude-rule "$r.lang.security.audit.dangerous-subprocess-use-audit" \
    --exclude-rule "$r.django.security.injection.raw-html-format" \
    --exclude-rule "tmp.rules.dockerfile.security.last-user-is-root" \
    --config /tmp/rules/python --config /tmp/rules/dockerfile -- "${all[@]}" \
    > "$GATE/semgrep.txt" 2>&1 || rc=$?
else
  echo "the rules snapshot did not download or did not match its sha256" > "$GATE/semgrep.txt"; rc=2
fi
# Semgrep exits 1 for findings and so does a Python crash, so it
# counts only with the JSON report Semgrep writes when it finishes.
# A pass is exit 0 and no finding in the report.
n="$(python3 -I -c 'import json, sys; print(len(json.load(open(sys.argv[1]))["results"]))' \
       "$GATE/semgrep.json" 2>/dev/null)" || n=""
if [[ -e "$GATE/semgrep.skipped" ]]; then rc=0
elif [[ $rc == 0 && $n == 0 ]]; then rc=0
elif [[ $rc == 1 && $n =~ ^[1-9] ]]; then rc=1
else
  # Stopped with nothing printed, its exit code is all there is to say why.
  if ! grep -q . "$GATE/semgrep.txt"; then
    case $rc in
      2) why="a fatal error" ;;
      137) why="killed, as when memory runs out" ;;
      139) why="a segmentation fault" ;;
      *) why="no known meaning here" ;;
    esac
    echo "semgrep printed nothing and exited $rc: $why" > "$GATE/semgrep.txt"
  fi
  rc=2
fi
echo "$rc" > "$GATE/semgrep.rc"

# The scripts say in themselves which finding they accept and why, on the line
# above it. It exits 1 for findings, and 2 to 4 for its own failures.
rc=0
if ! want "$RUN_SHELL"; then skip shellcheck
elif (( ${#sh[@]} )); then
  scrub uv run --no-sync shellcheck -x --format gcc -- "${sh[@]}" > "$GATE/shellcheck.txt" 2>&1 || rc=$?
else echo "git ls-files named no shell script" > "$GATE/shellcheck.txt"; rc=2; fi
if (( rc > 1 )); then rc=2; fi
echo "$rc" > "$GATE/shellcheck.rc"

# --disable-ignore-pragma, as ruff has --ignore-noqa: an accepted
# finding goes in .hadolint.yaml's ignored, with its reason, never in
# a comment in the Dockerfile.
rc=0
if ! want "$RUN_HADOLINT"; then skip hadolint
elif download "https://github.com/hadolint/hadolint/releases/download/${HADOLINT_VERSION}/hadolint-linux-x86_64" \
       /tmp/hadolint "$HADOLINT_SHA256"; then
  chmod +x /tmp/hadolint
  /tmp/hadolint --no-color --disable-ignore-pragma service/Dockerfile > "$GATE/hadolint.txt" 2>&1 || rc=$?
else
  echo "hadolint did not download or did not match its sha256" > "$GATE/hadolint.txt"; rc=2
fi
# hadolint exits 1 for findings and for its own errors. A config it
# cannot parse is reported and then ignored, so the lint runs without
# .hadolint.yaml's exceptions: findings count only when every line is one.
if (( rc == 1 )) && grep -q . "$GATE/hadolint.txt" \
    && ! grep -qvE '^service/Dockerfile:[0-9]+ [A-Z]+[0-9]+ ' "$GATE/hadolint.txt"; then rc=1
elif (( rc != 0 )); then rc=2; fi
echo "$rc" > "$GATE/hadolint.rc"

# The service-part and vnc jobs test the image's runtime only if they run on
# the image's base: the same name and digest in the Dockerfile and in
# both jobs of each copy of this workflow, Forgejo's and GitHub's.
from="$(awk '$1 == "FROM" { print $2; exit }' service/Dockerfile)"
printf 'service/Dockerfile FROM                          %s\n' "$from" > "$GATE/image.txt"
ok=1; seen=0
for wf in .forgejo/workflows/quality.yml .github/workflows/quality.yml; do
  [[ -f "$wf" ]] || continue
  seen=$(( seen + 1 ))
  for name in service-part vnc; do
    job="$(awk -v at="  $name:" '$0 == at { s = 1 } s && $1 == "image:" { print $2; exit }' "$wf")"
    printf '%-48s %s\n' "$wf, $name job" "$job" >> "$GATE/image.txt"
    [[ -n "$from" && "$from" == "$job" ]] || ok=0
  done
done
if (( ok && seen )); then echo 0; else echo 1; fi > "$GATE/image.rc"

# Every line where the two copies of a workflow differ is recorded in
# .github/workflow-diffs/, so a change made to one copy and not the
# other fails here. The script exits 1 for a difference and says so
# on its last line; any other end is a check that did not run.
rc=0
scrub python3 -I .github/workflow-diffs/check.py > "$GATE/copies.txt" 2>&1 || rc=$?
last="$(tail -n 1 "$GATE/copies.txt")"
if (( rc == 0 )) && [[ "$last" =~ ^the\ two\ copies\ of\ [0-9]+\ workflows\ differ\ only\ as\ recorded$ ]]; then rc=0
elif (( rc == 1 )) && [[ "$last" == "the workflow copies differ other than as recorded" ]]; then rc=1
else rc=2; fi
echo "$rc" > "$GATE/copies.rc"

# A change to service/requirements.in alone installs nothing new. The script's last
# line says what it found, as the copies check's does.
rc=0
scrub python3 -I ci/relock.py --check > "$GATE/lock.txt" 2>&1 || rc=$?
last="$(tail -n 1 "$GATE/lock.txt")"
if (( rc == 0 )) && [[ "$last" =~ ^requirements\.txt\ holds\ the\ [0-9]+\ versions ]]; then rc=0
elif (( rc == 1 )) && [[ "$last" == "requirements.txt is behind requirements.in" ]]; then rc=1
else rc=2; fi
echo "$rc" > "$GATE/lock.rc"

cat "$GATE"/{ruff,format,semgrep,shellcheck,hadolint,image,copies,lock}.txt
exit 0
