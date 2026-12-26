#!/usr/bin/env bash
# No credential in any commit the change adds (gitleaks).
#
# Runs before the gate's tools are installed, so no code from the change's locks has
# run yet. Scans each commit the change adds, so a secret added and removed again
# still counts: it is in the history every clone and mirror keeps. `-m` diffs a
# merge commit too. main's whole history was scanned clean when this check was
# added (2026-12-11).
#
# gitleaks reads .gitleaks.toml and .gitleaksignore from the tree it scans and skips
# a line marked gitleaks:allow. So it scans a bare mirror, takes either file only
# from the base, and ignores the inline marker. --redact keeps a found secret out
# of the log; --verbose names the commit, file and line. A finding means the
# secret is already pushed: rotate it, do not just delete the line.
set -euo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/secrets.rc"
base="$(cat "$GATE/base")"
mkdir -p /tmp/gitleaks/base
url="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"
if ! { download "$url" /tmp/gitleaks/gitleaks.tgz "$GITLEAKS_SHA256" \
       && tar -xzf /tmp/gitleaks/gitleaks.tgz -C /tmp/gitleaks gitleaks \
       && git clone -q --mirror . /tmp/gitleaks/repo; }; then
  echo "gitleaks did not download, did not match its sha256, or the mirror clone failed" \
    | tee "$GATE/secrets.txt"
  exit 0
fi
if git cat-file -e "$base:.gitleaks.toml" 2>/dev/null; then
  git show "$base:.gitleaks.toml" > /tmp/gitleaks/base/.gitleaks.toml
  export GITLEAKS_CONFIG=/tmp/gitleaks/base/.gitleaks.toml
fi
git show "$base:.gitleaksignore" > /tmp/gitleaks/base/.gitleaksignore 2>/dev/null \
  || rm -f /tmp/gitleaks/base/.gitleaksignore
rc=0
/tmp/gitleaks/gitleaks git --verbose --redact --no-banner --no-color --ignore-gitleaks-allow \
  --exit-code 3 --gitleaks-ignore-path /tmp/gitleaks/base \
  --log-opts="-m ${base}..$(git rev-parse HEAD)" \
  /tmp/gitleaks/repo > "$GATE/secrets.txt" 2>&1 || rc=$?
# A leak exits 3, as --exit-code asks. gitleaks' own failures exit 1,
# a partial scan included, even when it found something.
case $rc in 0) ;; 3) rc=1 ;; *) rc=2 ;; esac
echo "$rc" > "$GATE/secrets.rc"
cat "$GATE/secrets.txt"
