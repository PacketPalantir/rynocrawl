#!/usr/bin/env bash
# The files the change edits that a check reads its settings from.
# Each can turn a finding off from inside the change, so the verdict
# names them:
#   pyproject.toml, ruff.toml, .ruff.toml  ruff, the nearest at any depth
#   pyproject.toml, mypy.ini, .mypy.ini, setup.cfg  mypy
#   .hadolint.yaml, .hadolint.yml  hadolint
#   uv.lock, uv.toml, .python-version  uv: which tools run, on what
#   .gitleaks.toml, .gitleaksignore, osv-scanner.toml  read from BASE,
#     so they steer the change after this one
#   .forgejo/, .github/, ci/  the workflows, the copies check, these scripts
set -euo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

git diff --name-only --no-renames -z "$(cat "$GATE/base")" HEAD > /tmp/changed
while IFS= read -r -d '' f; do
  case "$f" in
    .forgejo/* | .github/* | ci/* | uv.lock | uv.toml | .python-version | mypy.ini | .mypy.ini \
      | setup.cfg | .hadolint.yaml | .hadolint.yml | .gitleaks.toml | .gitleaksignore \
      | osv-scanner.toml | pyproject.toml | */pyproject.toml | ruff.toml | */ruff.toml \
      | .ruff.toml | */.ruff.toml) printf '%s\n' "$f" ;;
  esac
done < /tmp/changed > "$GATE/settings"
