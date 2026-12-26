#!/usr/bin/env bash
# Once the installs are done, nothing resolves but the four fixture names.
set -eo pipefail
# shellcheck source=ci/lib.sh
. "$(dirname "$0")/lib.sh"

echo 2 > "$GATE/seal.rc"
echo "127.0.0.1 site.test other.test inside.test denied.test" >> /etc/hosts
echo "nameserver 127.0.0.1" > /etc/resolv.conf
rc=0
python3 -I - > "$GATE/seal.txt" 2>&1 <<'EOF' || rc=$?
import socket, sys
for name in ("site.test", "other.test", "inside.test", "denied.test"):
    got = {info[4][0] for info in socket.getaddrinfo(name, 80, type=socket.SOCK_STREAM)}
    if got != {"127.0.0.1"}:
        sys.exit("%s resolves to %s" % (name, sorted(got)))
for name in ("pypi.org", "github.com", "deb.debian.org"):
    try:
        socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        continue
    sys.exit("%s still resolves" % name)
print("sealed: the four fixture names resolve to 127.0.0.1 and nothing else resolves")
EOF
cat "$GATE/seal.txt"
(( rc == 0 )) && echo 0 > "$GATE/seal.rc"
exit 0
