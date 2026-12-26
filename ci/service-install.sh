#!/usr/bin/env bash
# Install the service on the image's base as the Dockerfile does. With --vnc, add the -vnc
# variant after it, the Dockerfile's two runs of install.sh in order: --vnc on adds
# to the plain install and needs its camoufox user, wheels and browser.
#
# install.sh is the change's code, run as root, so the job's tokens are scrubbed.
# On GitHub, `camoufox fetch` in it asks GitHub's API where the browser is, and
# hosted runners share addresses, so an anonymous request often meets the API's
# rate limit. There the workflow gives FETCH_TOKEN, which can only read this public
# repository and expires with the job, and install.sh gets it as GITHUB_TOKEN.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 1 > "$GATE/install.rc"
token=()
if [[ -n "${FETCH_TOKEN:-}" ]]; then token=("GITHUB_TOKEN=$FETCH_TOKEN"); fi
install() { scrub env "${token[@]}" sh service/install.sh "$@" service/requirements.txt >> "$GATE/install.txt" 2>&1; }
: > "$GATE/install.txt"
rc=0
install || rc=$?
if (( rc == 0 )) && [[ "${1:-}" == --vnc ]]; then install --vnc on || rc=$?; fi
tail -n 30 "$GATE/install.txt"
(( rc == 0 )) && echo 0 > "$GATE/install.rc"
exit 0
