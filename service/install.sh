#!/bin/sh
# The service's runtime on its base image: Firefox's libraries, nft, the
# camoufox user, the hash-locked wheels and the browser, checked against
# browser.lock. The Dockerfile runs it, and so does CI's service job on the same
# base, so the image and the tests cannot drift apart.
#
#   sh install.sh <requirements.txt>                as root, on python:3.13-slim-bookworm
#   sh install.sh --vnc on|off <requirements.txt>   then the -vnc variant's parts, or nothing
#
# browser.lock and novnc.lock are read from beside requirements.txt.
#
# --vnc runs after the plain install, on the image it built, and adds only what
# the VNC handoff needs (HANDOFF_VNC): TigerVNC's X server, noVNC's library and
# the browser policies a person at the VNC view works under. The Dockerfile
# passes its VNC build arg, off by default. Off adds nothing, so the default
# image carries no GPL code of the handoff's: TigerVNC is GPL-2.0, and noVNC is
# MPL-2.0. Any other value fails the build.
set -eu
usage="usage: install.sh [--vnc on|off] <requirements.txt>"
vnc=
if [ "${1:-}" = --vnc ]; then
  vnc="${2:-}"
  case "$vnc" in
    on | off) ;;
    *) echo "install.sh: --vnc takes on or off, and was given '$vnc'" >&2; exit 2 ;;
  esac
  shift 2
fi
req="${1:?$usage}"
lock="$(dirname "$req")/browser.lock"
site=/usr/local/lib/python3.13/site-packages
[ -f "$lock" ] || { echo "install.sh: no browser.lock beside $req" >&2; exit 1; }

# Where the -vnc image keeps noVNC's library, for the handoff port to serve.
# handoff_settings.py reads the same path.
novnc_dir=/usr/local/share/novnc

# The -vnc variant's parts, on an image the plain install already built.
vnc_parts() {
  nlock="$(dirname "$req")/novnc.lock"
  [ -f "$nlock" ] || { echo "install.sh: no novnc.lock beside $req" >&2; exit 1; }
  version="$(sed -n 's/^version=//p' "$nlock")"
  want="$(sed -n 's/^sha256=//p' "$nlock")"
  [ -n "$version" ] && [ -n "$want" ] || { echo "install.sh: novnc.lock names no version or sha256" >&2; exit 1; }

  # Xtigervnc is the X server and the VNC server in one process. Started with
  # -rfbunixpath, -rfbport -1 and -nolisten local, it takes viewers on a unix
  # socket and opens no TCP port: -rfbunixpath alone still listens on TCP 5900
  # plus the display number.
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends tigervnc-standalone-server
  rm -rf /var/lib/apt/lists/*
  command -v Xtigervnc > /dev/null || { echo "install.sh: tigervnc-standalone-server installed no Xtigervnc" >&2; exit 1; }

  # noVNC's library, from the npm registry, which never changes a published
  # version. The package holds core/, the vendored pako it imports, and the
  # licences, and none of noVNC's own app. Nothing is unpacked before the
  # sha256 matches the lock.
  tmp="$(mktemp -d)"
  url="https://registry.npmjs.org/@novnc/novnc/-/novnc-$version.tgz"
  python -I -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
    "$url" "$tmp/novnc.tgz"
  got="$(sha256sum "$tmp/novnc.tgz" | cut -d ' ' -f 1)"
  if [ "$got" != "$want" ]; then
    echo "install.sh: noVNC $version from $url has sha256 $got, and novnc.lock wants $want" >&2
    exit 1
  fi
  tar -xzf "$tmp/novnc.tgz" -C "$tmp" --no-same-owner --no-same-permissions
  packed="$(python -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["version"])' "$tmp/package/package.json")"
  [ "$packed" = "$version" ] || { echo "install.sh: the noVNC package says $packed, and novnc.lock wants $version" >&2; exit 1; }
  install -d -m 0755 "$novnc_dir" "$novnc_dir/docs"
  cp -R "$tmp/package/core" "$tmp/package/vendor" "$novnc_dir/"
  cp "$tmp/package/LICENSE.txt" "$tmp/package/AUTHORS" "$tmp/package/package.json" "$novnc_dir/"
  cp "$tmp/package/docs/"LICENSE.* "$novnc_dir/docs/"
  chmod -R u=rwX,go=rX "$novnc_dir"
  rm -rf "$tmp"
  [ -f "$novnc_dir/core/rfb.js" ] || { echo "install.sh: noVNC $version has no core/rfb.js" >&2; exit 1; }

  # The browser's enterprise policies, beside its build: vnc-policies.json
  # merged into the ones Camoufox ships. A person at the VNC view drives the
  # browser's own window, which the agent never sees, and these keep them off
  # local files, the browser's internals and its file dialogs. Both browsers in
  # the -vnc image read them. Read back after writing.
  policies="$(dirname "$req")/vnc-policies.json"
  [ -f "$policies" ] || { echo "install.sh: no vnc-policies.json beside $req" >&2; exit 1; }
  runuser -u camoufox -- env HOME=/home/camoufox python -I - "$policies" <<'EOF'
import json
import sys

from camoufox.pkgman import camoufox_path

with open(sys.argv[1], encoding="utf-8") as f:
    want = json.load(f)["policies"]
path = camoufox_path(download_if_missing=False) / "distribution" / "policies.json"
with open(path, encoding="utf-8") as f:
    doc = json.load(f)
doc.setdefault("policies", {}).update(want)
with open(path, "w", encoding="utf-8") as f:
    json.dump(doc, f, indent=2)
with open(path, encoding="utf-8") as f:
    held = json.load(f)["policies"]
wrong = sorted(k for k, v in want.items() if held.get(k) != v)
if wrong:
    sys.exit("policies.json at %s does not hold %s" % (path, ", ".join(wrong)))
print("policies at %s: %s" % (path, ", ".join(sorted(want))))
EOF
  echo "install.sh: the -vnc parts: $(Xtigervnc -version 2>&1 | grep -m 1 -o 'TigerVNC [^ ]*'), noVNC $version at $novnc_dir"
}

if [ -n "$vnc" ]; then
  if [ "$vnc" = on ]; then
    vnc_parts
  else
    echo "install.sh: --vnc off, so the image carries no VNC parts"
  fi
  exit 0
fi

# No apt version pins. The base image is pinned by digest, and a pinned bookworm
# package version stops installing the day Debian ships a fix to it, which
# would block a security update to keep the old version. The upgrade takes
# Debian's security fixes for the base image's own packages, which a digest
# only brings when it moves. It takes them on a build without Docker's layer
# cache. A cached build reuses this step while the base image,
# requirements.txt, install.sh and browser.lock are unchanged. A deployment
# builds each release with --no-cache. nftables is for the container's own
# egress rules.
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
# The service reads the fingerprint model and never writes it.
chown -R root:root "$site/fpgen/data"

# The build camoufox fetch installed, read from the version.json beside the
# build camoufox launches, against browser.lock: its version, its build, and
# the sha256 for this machine's architecture. The lock must name both
# architectures' sha256, whichever this machine is.
runuser -u camoufox -- env HOME=/home/camoufox python -I - "$lock" <<'EOF'
import json
import platform
import sys

from camoufox.pkgman import camoufox_path

# The architecture each machine's build is for, as browser.lock names it.
ARCHES = {"x86_64": "amd64", "aarch64": "arm64"}
FIELDS = ("version", "build", *("sha256-%s" % a for a in ARCHES.values()))
lock = {}
with open(sys.argv[1], encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            lock[key.strip()] = value.strip()
missing = [k for k in FIELDS if not lock.get(k)]
if missing:
    sys.exit("browser.lock names no %s" % ", ".join(missing))
arch = ARCHES.get(platform.machine())
if arch is None:
    sys.exit("browser.lock has no build for this machine, %s" % platform.machine())
want = {"version": lock["version"], "build": lock["build"], "sha256": lock["sha256-%s" % arch]}
path = camoufox_path(download_if_missing=False)
with open(path / "version.json", encoding="utf-8") as f:
    got = json.load(f)


def build(d):
    return "%s-%s sha256 %s" % (d.get("version"), d.get("build"), d.get("sha256"))


if any(str(got.get(k)) != v for k, v in want.items()):
    sys.exit(
        "camoufox fetch installed %s at %s, and browser.lock wants %s for %s"
        % (build(got), path, build(want), arch)
    )
print("browser %s at %s, as browser.lock wants for %s" % (build(got), path, arch))
EOF
