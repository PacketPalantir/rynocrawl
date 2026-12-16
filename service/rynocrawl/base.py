"""What every part of the service uses: its log, its data directory, a few helpers,
and the error a handler raises to answer with a status.
"""

import ipaddress
import json
import logging
import math
import os
import re
import sys
from urllib.parse import urlsplit

from . import psl, urls


def _raw(name):
    """A setting's text, stripped, or None when it is unset or empty. Compose writes an
    unset ${VAR} as an empty string, which is taken as unset too."""
    raw = os.environ.get(name, "").strip()
    return raw or None


def whole(name, default, lo, hi=10**9):
    """A whole-number setting from lo to hi, or default when unset. Anything else stops
    the service at start, naming the setting and what it takes."""
    raw = _raw(name)
    if raw is None:
        return default
    if re.fullmatch(r"[+-]?[0-9]+", raw):
        value = int(raw)
        if lo <= value <= hi:
            return value
    sys.exit("%s is %r: it takes a whole number from %d to %d." % (name, raw, lo, hi))


def number(name, default, lo, hi):
    """A setting that may have a fraction, from lo to hi, or default when unset."""
    raw = _raw(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and lo <= value <= hi:
        return value
    sys.exit("%s is %r: it takes a number from %g to %g." % (name, raw, lo, hi))


def flag(name, default):
    """A true or false setting: true, 1, yes or on, and false, 0, no or off."""
    raw = _raw(name)
    if raw is None:
        return default
    if raw.lower() in ("true", "1", "yes", "on"):
        return True
    if raw.lower() in ("false", "0", "no", "off"):
        return False
    sys.exit("%s is %r: it takes true or false." % (name, raw))


def network_list(name):
    """A space-separated list of addresses and networks. A bad entry, or a comma between
    entries, stops the service at start, naming the setting and the entry."""
    nets = []
    for entry in (_raw(name) or "").split():
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            sys.exit(
                "%s holds %r, which is not an address or a network. It takes addresses and "
                "networks such as 203.0.113.7 or 10.0.0.0/8, separated by spaces." % (name, entry)
            )
    return nets


DATA_DIR = os.environ.get("DATA_DIR", "/data")


# The SearXNG instance search asks (api.py), with no default. Unset, search is
# off: it answers 501 SEARCH_NOT_CONFIGURED, and GET / says "search": false.
# Scrape, map, crawl and sessions never use it. A refused results page names the
# search tool only when there is one (engines.py). Each request carries the
# caller's address as X-Forwarded-For, so give an address that keeps it (a
# reverse proxy may replace the header) if a limiter there should see who asked.
SEARXNG_URL = os.environ.get("SEARXNG_URL", "").rstrip("/")


log = logging.getLogger("rynocrawl")


def write_json(path, data):
    """Write data to path whole, as a file only the service's user can read: a jar
    holds a site's cookies."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        # A temp file that a stopped write left behind keeps the mode it had.
        os.fchmod(fd, 0o600)
        json.dump(data, f)
    os.replace(tmp, path)


def private_jars():
    """Close the cookie jars under DATA_DIR to every user but the service's: each
    directory of them 0700 and each file in one 0600.

    Run once at start, for the jars an earlier version wrote with the default
    mode. write_json gives each new one 0600 itself.
    """
    os.makedirs(os.path.join(DATA_DIR, "sites"), mode=0o700, exist_ok=True)
    for top in ("sites", "accounts"):
        for folder, _, names in os.walk(os.path.join(DATA_DIR, top)):
            for path, mode in [(folder, 0o700)] + [(os.path.join(folder, n), 0o600) for n in names]:
                try:
                    if not os.path.islink(path):
                        os.chmod(path, mode)
                except OSError as exc:
                    # A file another user owns, on a bind mount, say.
                    log.warning("could not set %s to mode %o: %s", path, mode, exc.strerror or exc)


def valid_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def registrable_domain(url):
    """The site url is on, by the public suffix list: bbc.co.uk for a.bbc.co.uk, and
    a.github.io for a.github.io. An IP literal is its own site.

    The host is the one the browser loads (urls.read), so the Pacer, a cooldown
    and a jar are keyed on the site a load goes to, and each way of writing one
    name is one site: %61 is a, and a name in Unicode is its xn-- form. A URL
    the browser reads no host in keeps urlsplit's host, as written.
    """
    seen = urls.read(url)
    if seen is not None:
        return psl.registrable(seen.host)
    return psl.registrable((urlsplit(url).hostname or "").rstrip("."))


class ApiError(Exception):
    """An answer to the caller: an HTTP status and a JSON body.

    The API logs each one it answers with. logged=True marks one whose raiser has
    already written its own line, so it is not logged twice."""

    def __init__(self, status, message, /, *, logged=False, **extra):
        super().__init__(message)
        self.status = status
        self.logged = logged
        self.body = {"error": message, **extra}


def span(seconds):
    """seconds in words: whole minutes where they are, else seconds."""
    seconds = int(seconds)
    n, unit = (seconds // 60, "minute") if seconds and seconds % 60 == 0 else (seconds, "second")
    return "%d %s%s" % (n, unit, "" if n == 1 else "s")


def megabytes(n):
    """n bytes in MB as a refusal words it: "20 MB" when whole, else to two places, "20.03 MB"."""
    if n % (1 << 20) == 0:
        return "%d MB" % (n >> 20)
    return ("%.2f" % (n / (1 << 20))).rstrip("0").rstrip(".") + " MB"


def first_line(exc):
    return ((str(exc).strip().splitlines() or [type(exc).__name__])[0])[:300]


def log_line(exc):
    """An error's first line for the log, at most 300 long: first_line() without the
    userinfo of any URL the error quotes (urls.bare). The userinfo goes before the
    cut, so a cut never leaves half a password. What a caller is told is
    first_line()'s, since a URL it quotes is the caller's own."""
    return urls.bare((str(exc).strip().splitlines() or [type(exc).__name__])[0])[:300]


def remote_ip(request):
    """The connecting address (never X-Forwarded-For, which a caller writes), or None."""
    try:
        source = ipaddress.ip_address((request.remote or "").split("%")[0])
    except ValueError:
        return None
    return source.ipv4_mapped if source.version == 6 and source.ipv4_mapped else source
