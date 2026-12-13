#!/bin/sh
# The service's runtime on its base image: Firefox's libraries, the camoufox
# user, the hash-locked wheels and the browser. The Dockerfile runs it, and so
# does CI's service job on the same base, so the image and the tests cannot
# drift apart.
#
#   sh install.sh <requirements.txt>     as root, on python:3.13-slim-bookworm
set -eu
req="${1:?usage: install.sh <requirements.txt>}"
site=/usr/local/lib/python3.13/site-packages

# No apt version pins. The base image is pinned by digest, and a pinned bookworm
# package version stops installing the day Debian ships a fix to it, which
# would block a security update to keep the old version. The digest is what
# makes the build repeatable.
apt-get update
apt-get install -y --no-install-recommends libgtk-3-0 libx11-xcb1 libasound2 \
  libdbus-glib-1-2 libxt6 fonts-liberation fonts-dejavu-core ca-certificates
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
