# Sourced by the other scripts here. Each runs as one step of a quality.yml job, from
# the repository's root, and shares GATE, a directory, with the job's other steps.
#
# Each check leaves $GATE/<name>.rc and its output in $GATE/<name>.txt. The number is
# 0 (clean), 1 (findings) or 2 (it did not run to the end: a tool's crash, a failed
# download, a broken config). A check writes 2 first and its result last, so one
# that stops anywhere between reads as did not run. Its step exits 0 all the same: a
# failed step skips every step after it, and the other checks can still run.
# verdict.sh fails the job on any number but 0.
# shellcheck shell=bash

: "${GATE:?names the directory the steps of a job share}"

# The pinned tools' versions and sha256s.
# shellcheck source=ci/tools.env
. "$(dirname "${BASH_SOURCE[0]}")/tools.env"

# Run a command without the job's tokens. Everything that runs the change's code, or
# code the change chooses, runs under it.
scrub() {
  env -u ACTIONS_RUNTIME_TOKEN -u ACTIONS_ID_TOKEN_REQUEST_TOKEN \
    -u GITHUB_TOKEN -u GITEA_TOKEN -u FORGEJO_TOKEN -u FETCH_TOKEN "$@"
}

# download <url> <file> <sha256>: fails when it did not download or does not match.
download() {
  python3 -I -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$1" "$2" \
    && echo "$3  $2" | sha256sum -c --quiet -
}

# result <check>: the number the check left, or nothing.
result() { cat "$GATE/$1.rc" 2> /dev/null || true; }

# unmet: why this job's tests cannot run, or nothing. The change's code never runs with
# the network open.
unmet() {
  if [[ "$(result install)" != 0 ]]; then echo "service/install.sh failed"
  elif [[ "$(result seal)" != 0 ]]; then echo "the network is not sealed"; fi
}

# suite <check> <command...>: run a test file as the image does, as the user camoufox
# with the code from the checkout, and record how it went. Each prints "all N
# passed" or "N of M failed" when it finishes; without either it did not finish.
# timeout stops one that runs past 10 minutes, and says so in its output.
suite() {
  local name="$1" rc=0
  shift
  as_camoufox timeout --verbose -k 30 600 "$@" > "$GATE/$name.txt" 2>&1 || rc=$?
  if ((rc != 0)); then
    if grep -qE '^(all [0-9]+ passed|[0-9]+ of [0-9]+ failed)$' "$GATE/$name.txt"; then rc=1; else rc=2; fi
  fi
  echo "$rc" > "$GATE/$name.rc"
}

# runuser keeps the environment, so the job's tokens are scrubbed here.
as_camoufox() {
  scrub runuser -u camoufox -- env HOME=/home/camoufox SERVICE_FILE="$PWD/service/service.py" "$@"
}

# Sample the job's anonymous memory each second until the script ends, for sizing the
# runner. The cgroup's own peak counts page cache, which the installs fill to the
# limit. The trap ends it however the script does: a child left holding the
# step's output open would hang the step.
sample_memory() {
  (
    peak=0
    while sleep 1; do
      a="$(awk '$1 == "anon" { print $2 }' /sys/fs/cgroup/memory.stat 2> /dev/null)" || a=""
      if [[ "$a" =~ ^[0-9]+$ ]] && ((a > peak)); then
        peak=$a
        echo "$peak" > "$GATE/anon.peak"
      fi
    done
  ) > /dev/null 2>&1 &
  sampler=$!
  trap 'kill "$sampler" 2> /dev/null' EXIT
}
