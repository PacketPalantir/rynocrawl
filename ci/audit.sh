#!/usr/bin/env bash
# Every known vulnerability in service/requirements.txt and uv.lock, for audit.yml. It
# fails while any advisory applies that osv-scanner.toml does not accept.
set -euo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

download "https://github.com/google/osv-scanner/releases/download/${OSV_VERSION}/osv-scanner_linux_amd64" \
  /tmp/osv "$OSV_SHA256"
chmod +x /tmp/osv
args=(scan source --lockfile requirements.txt:service/requirements.txt --lockfile uv.lock)
[[ -f osv-scanner.toml ]] && args+=(--config osv-scanner.toml)
/tmp/osv "${args[@]}"
