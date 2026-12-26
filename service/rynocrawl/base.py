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
import tempfile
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
    # A name of its own, mode 0600: a load stopped at its time limit leaves its write
    # running in a thread, and the site's next load can write the same jar beside it.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


# The most of its pages' localStorage a site's cookie jar keeps, in bytes of UTF-8
# across all its origins. Consent, a bot wall's marks and a visitor's id are small.
# What runs past this is a page's cache, such as a wiki's copy of its own scripts,
# and the largest items go first. An account's jar is a person's login and keeps
# its localStorage whole.
JAR_STORAGE_MAX = 256 * 1024
_jar_cut_told: set[str] = set()


def jar_storage_size(item):
    """The bytes of one localStorage item, its name and value in UTF-8."""
    return sum(len(str(item.get(k, "")).encode("utf-8", "surrogatepass")) for k in ("name", "value"))


def capped_jar(state, cap=JAR_STORAGE_MAX):
    """(state, items dropped, bytes dropped): a context's storage state with its
    localStorage cut to cap bytes, the largest items first. An origin left with
    nothing is dropped. The cookies are kept as they are."""
    origins = [o for o in state.get("origins") or [] if isinstance(o, dict)]
    items = [
        (jar_storage_size(i), i) for o in origins for i in o.get("localStorage") or [] if isinstance(i, dict)
    ]
    total = sum(size for size, _ in items)
    dropped: set[int] = set()
    cut = 0
    for size, item in sorted(items, key=lambda t: t[0], reverse=True):
        if total - cut <= cap:
            break
        dropped.add(id(item))
        cut += size
    if not dropped:
        return state, 0, 0
    kept = []
    for o in origins:
        left = [i for i in o.get("localStorage") or [] if id(i) not in dropped]
        if left or set(o) - {"origin", "localStorage"}:
            kept.append({**o, "localStorage": left})
    return {**state, "origins": kept}, len(dropped), cut


def site_state(state, url, landed):
    """What the jar of url's site keeps of a context's storage state: all of it, but the
    site's own cookies and localStorage alone when the load ended on another site,
    which has a jar of its own."""
    site = registrable_domain(url)
    if registrable_domain(landed) in (site, "", None):
        return state
    return {
        "cookies": [
            c
            for c in state.get("cookies") or []
            if registrable_domain("https://%s/" % str(c.get("domain") or "").lstrip(".")) == site
        ],
        "origins": [
            o for o in state.get("origins") or [] if registrable_domain(str(o.get("origin") or "")) == site
        ],
    }


def write_site_jar(path, state):
    """Write a site's cookie jar, its localStorage cut to JAR_STORAGE_MAX. Run in a
    thread: a jar can be large. What was cut is logged once a jar in a process."""
    state, n, cut = capped_jar(state)
    if n and path not in _jar_cut_told:
        _jar_cut_told.add(path)
        log.info(
            "jar %s: %d localStorage item%s, %s KB, dropped past the %d KB a site's jar keeps",
            os.path.basename(path),
            n,
            "" if n == 1 else "s",
            cut // 1024,
            JAR_STORAGE_MAX // 1024,
        )
    write_json(path, state)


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

    The API logs the ones it answers with, one line a minute for each code and caller.
    logged=True marks one whose raiser has already written its own line."""

    def __init__(self, status, message, /, *, logged=False, **extra):
        super().__init__(message)
        self.status = status
        self.logged = logged
        self.body = {"error": message, **extra}


# What the service's waits at a person's pace are multiplied by: a scraped page's
# visitor lingering between moves and scrolls, a session's pause after an action,
# a typed key's hold and gap, and the pauses in a scroll. The service keeps 1. The
# test harness sets 0, so the suites' hundreds of loads and actions do not each
# wait out a person; the moves, keys and scrolls still happen, in order.
PACE_SCALE = 1.0


def at_pace(seconds):
    """seconds at the service's pace: PACE_SCALE times them."""
    return seconds * PACE_SCALE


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
    cut, so a cut never leaves half a password. An API caller is not sent either one
    for a browser's error, which can quote a URL the site chose: see fetch.cause()."""
    return urls.bare((str(exc).strip().splitlines() or [type(exc).__name__])[0])[:300]


def remote_ip(request):
    """The connecting address (never X-Forwarded-For, which a caller writes), or None."""
    try:
        source = ipaddress.ip_address((request.remote or "").split("%")[0])
    except ValueError:
        return None
    return source.ipv4_mapped if source.version == 6 and source.ipv4_mapped else source
