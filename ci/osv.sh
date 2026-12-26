#!/usr/bin/env bash
# No known vulnerability the change adds to service/requirements.txt, which holds the
# service's wheels, or to uv.lock, which holds the CI tools. Only for a change to
# one of them: what main already held is audit.sh's.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

base="$(cat "$GATE/base")"
: > "$GATE/osv.txt"; echo 2 > "$GATE/osv.rc"
locks=()
git diff --quiet "$base" HEAD -- service/requirements.txt || locks+=(service/requirements.txt)
git diff --quiet "$base" HEAD -- uv.lock || locks+=(uv.lock)
if (( ${#locks[@]} == 0 )); then
  echo "service/requirements.txt and uv.lock unchanged" | tee "$GATE/osv.txt"; echo 0 > "$GATE/osv.rc"; exit 0
fi
download "https://github.com/google/osv-scanner/releases/download/${OSV_VERSION}/osv-scanner_linux_amd64" \
  /tmp/osv "$OSV_SHA256" \
  || { echo "osv-scanner did not download or did not match its sha256" > "$GATE/osv.txt"; exit 0; }
chmod +x /tmp/osv
# osv-scanner reads an osv-scanner.toml it finds beside the lock file it
# scans, so a change could add one there that accepts its own advisories.
# Both sides are scanned as copies under /tmp, with --config naming
# BASE's osv-scanner.toml. An advisory a change accepts counts from the
# next change on, once the acceptance is on main.
git show "$base:osv-scanner.toml" > /tmp/osv-config.toml 2>/dev/null || : > /tmp/osv-config.toml
for side in base head; do
  mkdir -p "/tmp/osv-$side"
  echo '{"results": []}' > "/tmp/osv-$side.json"
  args=()
  for lock in "${locks[@]}"; do
    copy="/tmp/osv-$side/${lock##*/}"
    if [[ $side == base ]]; then
      git show "$base:$lock" > "$copy" 2>/dev/null || { rm -f "$copy"; continue; }
    else
      cp "$lock" "$copy"
    fi
    case "$lock" in
      *requirements.txt) args+=(--lockfile "requirements.txt:$copy") ;;
      *) args+=(--lockfile "$copy") ;;
    esac
  done
  (( ${#args[@]} )) || continue
  rc=0; /tmp/osv scan source --format json --config /tmp/osv-config.toml "${args[@]}" \
    > "/tmp/osv-$side.json" 2>/dev/null || rc=$?
  # 0 is clean, 1 is findings; anything else is the scanner failing.
  if (( rc > 1 )); then echo "osv-scanner failed on the $side side (exit $rc)" > "$GATE/osv.txt"; exit 0; fi
done
python3 -I - /tmp/osv-base.json /tmp/osv-head.json > "$GATE/osv.txt" <<'EOF'
import json, os, sys
def found(path):
    out = {}
    for result in json.load(open(path)).get("results") or []:
        lock = os.path.basename((result.get("source") or {}).get("path") or "")
        for pkg in result.get("packages") or []:
            p = pkg["package"]
            for v in pkg.get("vulnerabilities") or []:
                out[(lock, p["name"], p["version"], v["id"])] = v.get("summary", "")
    return out
base, head = found(sys.argv[1]), found(sys.argv[2])
known = {(lock, name, vid) for lock, name, _, vid in base}
for (lock, name, version, vid), summary in sorted(head.items()):
    if (lock, name, vid) not in known:
        print(f"{lock}: {name} {version} {vid} https://osv.dev/{vid} {summary}")
EOF
if [[ -s "$GATE/osv.txt" ]]; then echo 1 > "$GATE/osv.rc"; else echo 0 > "$GATE/osv.rc"; fi
cat "$GATE/osv.txt"
exit 0
