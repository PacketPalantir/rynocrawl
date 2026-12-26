#!/usr/bin/env bash
# Which checks the change needs, as the changes job's outputs. WORKFLOW is this host's
# copy of quality.yml. A change to it, or to a script here, runs everything.
set -euo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

base="$(cat "$GATE/base")"
changed="$(git diff --name-only "$base" HEAD)"
all=false lint=false fmt=false semgrep=false mypy=false hadolint=false shell=false mcp=false service=false
while IFS= read -r f; do
  case "$f" in
    # The other host's copies run there. The copies check covers them here.
    "$WORKFLOW" | ci/*) all=true ;;
  esac
  case "$f" in
    *.py|*.pyi|pyproject.toml|uv.lock) lint=true fmt=true semgrep=true mypy=true ;;
    ruff.toml|*/ruff.toml|.ruff.toml|*/.ruff.toml|*/pyproject.toml) lint=true fmt=true ;;
    mypy.ini|.mypy.ini|setup.cfg) mypy=true ;;
  esac
  case "$f" in *.md) fmt=true ;; esac
  case "$f" in *.sh|pyproject.toml|uv.lock) shell=true ;; esac
  case "$f" in service/requirements.txt) mypy=true ;; esac
  case "$f" in service/Dockerfile|.hadolint.yaml|.hadolint.yml) hadolint=true semgrep=true ;; esac
  # The client's tests also hold it to the service's numbers and to the
  # versions the docs and compose.yaml name.
  case "$f" in mcp/*|service/*|compose.yaml|*.md) mcp=true ;; esac
  case "$f" in
    service/*|tests/*|setup_server.py) service=true ;;
    # setup_server_test.py runs the MCP client and reads both compose files.
    mcp/*|compose.yaml|compose.agent.yaml) service=true ;;
  esac
done <<< "$changed"
if [[ $all == true ]]; then
  lint=true fmt=true semgrep=true mypy=true hadolint=true shell=true mcp=true service=true
fi
echo "changed since $(git rev-parse --short "$base"):"
printf '%s\n' "$changed" | sed 's/^/  /'
printf '%s\n' "lint=$lint" "fmt=$fmt" "semgrep=$semgrep" "mypy=$mypy" \
  "hadolint=$hadolint" "shell=$shell" "mcp=$mcp" "service=$service" | tee -a "$GITHUB_OUTPUT"
