"""Search engines' results pages, which the service refuses to load when
REFUSE_RESULTS_PAGES is on.

Every caller shares one browser identity and one exit address. An engine that
takes the service for a scraper blocks that address for every caller. The
refusal sends the caller to the search tool instead. The API asks refusal() in
check_target, and a session in on_route, for each main-frame navigation.

A URL is read as the browser reads it, so that the host checked is the one
the browser connects to and the path the one it asks for.
"""

import os
import re
import sys
from urllib.parse import parse_qsl, unquote, urlsplit

from . import psl
from .base import SEARXNG_URL, flag
from .guard import LABEL


# Hosts every page of which is a results page.
HOSTS = (
    "bing.com",
    "www.bing.com",
    "html.duckduckgo.com",
    "lite.duckduckgo.com",
    "search.brave.com",
    "startpage.com",
    "www.startpage.com",
    "search.yahoo.com",
)

# (host, path): the path and every path below it, on that host alone.
PATHS = (
    ("duckduckgo.com", "/html"),
    ("www.duckduckgo.com", "/html"),
    ("duckduckgo.com", "/lite"),
    ("www.duckduckgo.com", "/lite"),
    ("ecosia.org", "/search"),
    ("www.ecosia.org", "/search"),
    ("mojeek.com", "/search"),
    ("www.mojeek.com", "/search"),
)

# (name, path): the path and every path below it, on the name under any public
# suffix, itself or with www.: google.com, www.google.co.uk. Other subdomains
# are other services: developers.google.com/search/ is Google's documentation.
ANY_SUFFIX = (
    ("google", "/search"),
    ("yandex", "/search"),
)

# (host, path, parameter): the path exactly, with the parameter in its query.
# DuckDuckGo's home page is its results page once it has a query.
QUERIES = (
    ("duckduckgo.com", "/", "q"),
    ("www.duckduckgo.com", "/", "q"),
)


REFUSAL = "the URL is a search engine's results page (%s), which this service does not load. "

# What the refusal sends the caller to, by whether the service has search (SEARXNG_URL).
INSTEAD = {
    True: "Use the search tool (POST /v2/search) instead",
    False: "This service has no search tool either",
}


# One segment of an entry's path: what a URL's path may hold, but for "/".
SEGMENT = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@%-]+")

# Dot segments, which the browser removes from a path before it asks for it.
DOUBLE_DOTS = ("..", ".%2e", "%2e.", "%2e%2e")
SINGLE_DOTS = (".", "%2e")


def extra_entries(text):
    """RESULTS_PAGES_EXTRA: hosts, and hosts with a path, separated by spaces, as
    (host, path) with "" for the whole host. Any other entry stops the service at
    start, since an entry that never matches leaves its pages open."""
    entries = []
    for entry in text.split():
        host, slash, path = entry.partition("/")
        host = host.lower().rstrip(".")
        path = ("/" + path).rstrip("/") if slash else ""
        segments = path.split("/")[1:]
        if not (
            host
            and all(LABEL.fullmatch(label) for label in host.split("."))
            and all(SEGMENT.fullmatch(s) and s.lower() not in DOUBLE_DOTS + SINGLE_DOTS for s in segments)
        ):
            sys.exit(
                "RESULTS_PAGES_EXTRA holds %r, which is not a host or a host and a path. It "
                "takes entries such as search.example.com or example.com/search, separated by "
                "spaces. A host covers that host alone, and a path covers itself and the paths "
                "below it. A name with letters outside ASCII goes in its xn-- form." % entry
            )
        entries.append((host, path.lower()))
    return tuple(entries)


def plain_path(path):
    """A URL's path as the browser asks for it, with its dot segments removed. Nothing
    is decoded."""
    segments = path.split("/")[1:] if path else [""]
    out: list[str] = []
    for i, segment in enumerate(segments):
        if segment.lower() in DOUBLE_DOTS:
            if out:
                out.pop()
        elif segment.lower() not in SINGLE_DOTS:
            out.append(segment)
            continue
        # A dot segment at the end leaves the path ending in a slash.
        if i == len(segments) - 1:
            out.append("")
    return "/" + "/".join(out)


def browser_view(url):
    """(host, path, query) of url as the browser reads it, or None for a URL that
    names no http or https page.

    A backslash before the query is a slash, so it ends the host: urlsplit alone
    reads the host of https://engine.example\\@other.example/ as other.example,
    and the browser connects to engine.example. A host written with escapes or
    letters outside ASCII is read as a browser reads it, as registrable_domain
    reads one."""
    head = re.split(r"(?=[?#])", url, maxsplit=1)
    url = head[0].replace("\\", "/") + "".join(head[1:])
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if "%" in host or not host.isascii():
        try:
            host = unquote(host).lower().encode("idna").decode("ascii").rstrip(".")
        except UnicodeError:
            return None
    return host, plain_path(parts.path), parts.query


class Pages:
    """The results pages refused: the built-in list and RESULTS_PAGES_EXTRA's entries."""

    def __init__(self, extra=()):
        self.hosts = set(HOSTS)
        self.paths: dict[str, list[str]] = {}
        for host, path in PATHS + tuple(extra):
            if path:
                self.paths.setdefault(host, []).append(path)
            else:
                self.hosts.add(host)

    def match(self, url):
        """The rule url falls under, in this service's own words, such as
        www.google.com/search, or None when it is no results page."""
        seen = browser_view(url)
        if seen is None:
            return None
        host, path, query = seen
        if host in self.hosts:
            return host
        for prefix in self.paths.get(host, ()):
            if below(path, prefix):
                return host + prefix
        for name, prefix in ANY_SUFFIX:
            if below(path, prefix) and under_any_suffix(host, name):
                return host + prefix
        for where, exact, parameter in QUERIES:
            if (
                host == where
                and path == exact
                and parameter in dict(parse_qsl(query, keep_blank_values=True))
            ):
                return "%s%s?%s=" % (host, exact, parameter)
        return None


def below(path, prefix):
    """Whether path is prefix or a path below it. Paths match in any case, so a server
    that reads /Search as /search is no way round the list."""
    path = path.lower()
    return path == prefix or path.startswith(prefix + "/")


def under_any_suffix(host, name):
    """Whether host is name under a public suffix, itself or with www.: google.de, www.google.co.uk."""
    site = psl.registrable(host)
    if psl.is_suffix(site) or site.split(".", 1)[0] != name:
        return False
    return host in (site, "www." + site)


def load():
    """The results pages refused, by the settings, or None when REFUSE_RESULTS_PAGES is off."""
    on = flag("REFUSE_RESULTS_PAGES", False)
    extra = extra_entries(os.environ.get("RESULTS_PAGES_EXTRA", ""))
    if extra and not on:
        sys.exit(
            "RESULTS_PAGES_EXTRA is set, and REFUSE_RESULTS_PAGES is not on, so nothing would "
            "be refused. Set REFUSE_RESULTS_PAGES=on, or unset RESULTS_PAGES_EXTRA."
        )
    return Pages(extra) if on else None


PAGES = load()


def refusal(url):
    """Why url is refused as a search engine's results page, or None to load it.
    check_target and Session.on_route are its callers, one call each."""
    if PAGES is None:
        return None
    rule = PAGES.match(url)
    return REFUSAL % rule + INSTEAD[bool(SEARXNG_URL)] if rule else None
