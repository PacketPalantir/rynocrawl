#!/bin/sh
# The service's runtime on its base image: Firefox's libraries, nft, the
# camoufox user, the hash-locked wheels and the browser, checked against
# browser.lock. The Dockerfile runs it, and so does CI's service job on the same
# base, so the image and the tests cannot drift apart.
#
#   sh install.sh <requirements.txt>     as root, on python:3.13-slim-bookworm
#
# browser.lock is read from beside requirements.txt.
set -eu
req="${1:?usage: install.sh <requirements.txt>}"
lock="$(dirname "$req")/browser.lock"
site=/usr/local/lib/python3.13/site-packages
[ -f "$lock" ] || { echo "install.sh: no browser.lock beside $req" >&2; exit 1; }

# No apt version pins. The base image is pinned by digest, and a pinned bookworm
# package version stops installing the day Debian ships a fix to it, which
# would block a security update to keep the old version. The upgrade takes
# Debian's security fixes for the base image's own packages at every build,
# which a digest only brings when it moves. nftables is for the container's
# own egress rules.
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y --no-install-recommends upgrade
apt-get install -y --no-install-recommends libgtk-3-0 libx11-xcb1 libasound2 \
  libdbus-glib-1-2 libxt6 fonts-liberation fonts-dejavu-core ca-certificates nftables
rm -rf /var/lib/apt/lists/*

useradd --create-home --uid 10001 camoufox
pip install --no-cache-dir --require-hashes --only-binary=:all: -r "$req"

# camoufox fetch installs the fingerprint model inside the fpgen package, not
# the user's cache, so that one directory has to belong to the user.
mkdir -p "$site/fpgen/data"
chown -R camoufox "$site/fpgen/data"
# The identity and the per-site cookie jars. The named volume mounted here takes
# this directory's owner when it is first created.
mkdir -p /data/sites
chown -R camoufox /data

# The browser, into the user's own cache, where USER camoufox looks for it.
runuser -u camoufox -- env HOME=/home/camoufox python -I -m camoufox fetch

# The build camoufox fetch installed, read from the version.json beside the
# build camoufox launches, against browser.lock.
runuser -u camoufox -- env HOME=/home/camoufox python -I - "$lock" <<'EOF'
import json
import sys

from camoufox.pkgman import camoufox_path

FIELDS = ("version", "build", "sha256")
want = {}
with open(sys.argv[1], encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            want[key.strip()] = value.strip()
missing = [k for k in FIELDS if not want.get(k)]
if missing:
    sys.exit("browser.lock names no %s" % ", ".join(missing))
path = camoufox_path(download_if_missing=False)
with open(path / "version.json", encoding="utf-8") as f:
    got = json.load(f)


def build(d):
    return "%s-%s sha256 %s" % (d.get("version"), d.get("build"), d.get("sha256"))


if any(str(got.get(k)) != want[k] for k in FIELDS):
    sys.exit("camoufox fetch installed %s at %s, and browser.lock wants %s" % (build(got), path, build(want)))
print("browser %s at %s, as browser.lock wants" % (build(got), path))
EOF
