"""POST /v2/map: the URLs a site lists in its sitemaps, or the links on its start
page, on the same site and within the map's limits.
"""

import asyncio
import collections
import contextlib
import itertools
import time
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

from aiohttp import web

from .base import ApiError, log, registrable_domain, valid_url, whole
from .pacing import Refused
from .loading import Load
from .document import Shape, was_loaded
from .conversion import link_injections
from .body import Body, COMMON_KEYS, common
from .fetch import check_target, fetch_file, scrape_doc
from . import sitemap, urls
from .callers import api_body, unattended


MAP_MAX_LOADS = whole("MAP_MAX_LOADS", 6, 1)  # robots.txt included


MAP_MAX_S = whole("MAP_MAX_S", 100, 1, 86400)


MAP_MAX_URLS = whole("MAP_MAX_URLS", 5000, 1)


# How much of a robots.txt a map reads, and how many of its Sitemap lines.
ROBOTS_MAX_CHARS = 512 * 1024
ROBOTS_MAX_SITEMAPS = 50


# The longest URL a map returns. A URL with whitespace in it is no URL.
LINK_MAX_CHARS = 2000


def plain_link(url):
    """Whether a URL a site listed is one a map returns: no whitespace, and not too long."""
    return len(url) <= LINK_MAX_CHARS and not any(c.isspace() for c in url)


async def within(deadline, work):
    """work's result, or TimeoutError once deadline (a monotonic time) passes. The work
    is cancelled then, which stops a load the way its own deadline does."""
    left = deadline - time.monotonic()
    if left <= 0:
        work.close()
        raise TimeoutError
    return await asyncio.wait_for(work, left)


def ranked(urls, search):
    """Each URL once, those containing search first, in the order found."""
    unique = list(dict.fromkeys(urls))
    if not search:
        return unique
    s = search.lower()
    return [u for u in unique if s in u.lower()] + [u for u in unique if s not in u.lower()]


def same_site(link, url, subdomains):
    """Whether link, which the site listed, is on url's site. A link the browser and
    urlsplit read differently (urls.py) is on no site."""
    try:
        parts, start = urlsplit(link), urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or urls.refusal(link):
        return False
    if subdomains:
        return registrable_domain(link) == registrable_domain(url)
    host, want = (parts.hostname or "").lower(), (start.hostname or "").lower()
    return host == want or host == "www." + want or want == "www." + host


class Asked(NamedTuple):
    """What a map returns: the pages of url's site, on every host of it with subdomains,
    those containing search first."""

    url: str
    search: str = ""
    subdomains: bool = True

    def kept(self, found, most):
        """The first most of found that the map returns: deduplicated plain links on the site."""
        links = (
            u for u in ranked(found, self.search) if plain_link(u) and same_site(u, self.url, self.subdomains)
        )
        return list(itertools.islice(links, most))

    def filled(self, found):
        """Whether found holds MAP_MAX_URLS URLs the map would return. With search, only the
        URLs that contain it count, so map reads on to a match in a later sitemap."""
        if len(found) < MAP_MAX_URLS:
            return False
        s = (self.search or "").lower()
        # Several sitemaps may list one URL.
        return len({u for u in found if s in u.lower()}) >= MAP_MAX_URLS


def robots_sitemaps(robots, origin):
    """The sitemaps a robots.txt names. The site wrote it: ROBOTS_MAX_CHARS of it are read,
    and its first ROBOTS_MAX_SITEMAPS Sitemap lines, so a hostile one cannot hold the loop."""
    maps: list[str] = []
    for line in robots[:ROBOTS_MAX_CHARS].splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() == "sitemap" and value.strip():
            with contextlib.suppress(ValueError):
                maps.append(urljoin(origin + "/", value.strip()))
            if len(maps) >= ROBOTS_MAX_SITEMAPS:
                break
    return maps


class Budget(NamedTuple):
    """A map's time: its deadline, a monotonic time; its limit in seconds, which its
    notes name; and its timeout in milliseconds, the start page's load's, or 0 for
    Load's own."""

    deadline: float
    limit: float
    timeout: int = 0


# The <loc> elements read from one sitemap: the sitemap protocol's own limit. Reading only
# MAP_MAX_URLS would miss a search match, or the first URL in scope, further down.
SITEMAP_MAX_LOCS = max(50_000, MAP_MAX_URLS + 1)


def readable(map_url, site):
    """Whether map reads a sitemap that the site's robots.txt or a sitemap index names: one
    on the same site, whose URL the browser and urlsplit read alike, as check_target
    asks of a page."""
    return valid_url(map_url) and not urls.refusal(map_url) and registrable_domain(map_url) == site


def read_sitemap(text, asked):
    """(whether a sitemap is an index, its URLs). An index's children are not filtered by
    host: a sitemap on an excluded subdomain may list this host's pages. Those map does
    not read are left out here, off the event loop, since an index can list 50,000. Of
    a sitemap of pages only what the map returns is kept, and one more than MAP_MAX_URLS
    so the caller can tell that some were left out."""
    index, locs = sitemap.read(text, SITEMAP_MAX_LOCS)
    if index:
        site = registrable_domain(asked.url)
        return True, [u for u in ranked(locs, asked.search) if readable(u, site)]
    return False, asked.kept(locs, MAP_MAX_URLS + 1)


async def sitemap_urls(asked, budget, notes, caller="-"):
    """(the URLs in the site's sitemaps that the map returns, the page loads spent):
    robots.txt's Sitemap lines, else /sitemap.xml; one level of sitemap index; same site
    only. Each file is a paced browser load, and a load the Pacer refused is not counted."""
    deadline, limit = budget.deadline, budget.limit
    parts = urlsplit(asked.url)
    origin = "%s://%s" % (parts.scheme, parts.netloc)
    site = registrable_domain(asked.url)
    try:
        robots = await within(deadline, fetch_file(origin + "/robots.txt", deadline, caller))
    except TimeoutError:
        notes.append("stopped at the map's limit of %g s while reading robots.txt" % limit)
        return [], 1
    loads = 1
    maps = robots_sitemaps(robots or "", origin)
    queue = collections.deque((m, 0) for m in (maps or [origin + "/sitemap.xml"]))
    seen: set[str] = set()
    found: list[str] = []
    # Counted once a sitemap: the count reads every URL found, and the site chooses how
    # many sitemaps are passed over between two that are read.
    filled = False
    while queue and loads < MAP_MAX_LOADS and time.monotonic() < deadline and not filled:
        map_url, depth = queue.popleft()
        if map_url in seen or not readable(map_url, site):
            continue
        seen.add(map_url)
        try:
            text = await within(deadline, fetch_file(map_url, deadline, caller))
        except Refused as exc:
            notes.append(str(exc))
            return found, loads
        except TimeoutError:
            notes.append("stopped at the map's limit of %g s while reading a sitemap" % limit)
            return found, loads + 1
        loads += 1
        if not text:
            continue
        # The site wrote it: read in a thread, in time linear in its size.
        index, locs = await asyncio.to_thread(read_sitemap, text, asked)
        if index:
            if depth == 0:
                queue.extend((child, 1) for child in locs)
        else:
            found.extend(locs)
            filled = asked.filled(found)
    left = sum(1 for s, _ in queue if s not in seen)
    if left:
        notes.append("read %d sitemaps and left %d more unread, to keep page loads down" % (loads - 1, left))
    return found, loads


def start_failed(status):
    """A map's note for a start page that gave no links because its load failed or the
    site answered with an error. Without it, the map answers no links and no reason.
    Fixed words and the status alone: the load's own error can carry the site's text,
    and a map's warning is read as the service's."""
    if status == 504:
        return "the start page did not finish loading in time, so the map has none of its links"
    if status == 502:
        return "the start page could not be loaded, so the map has none of its links"
    if isinstance(status, int):
        return "the start page answered %d and had no links" % status
    return "the start page gave no answer, so the map has none of its links"


async def start_links(url, budget, notes, caller):
    """(the links on the start page, the loads spent): one paced browser load, counted
    unless the Pacer refused it or the map's limit stopped it. The load has the map's
    timeout when the caller gave one, and Load's 30 seconds otherwise."""
    deadline, limit, timeout = budget
    try:
        doc = await within(
            deadline,
            # The load ends at the map's end when that comes before its own timeout,
            # so one the map's limit stops is a timeout in the outcome log.
            scrape_doc(
                url,
                Load(human=True, deadline=deadline, **({"timeout": timeout} if timeout else {})),
                Shape(formats=("links",), only_main=False),
                caller,
            ),
        )
    except TimeoutError:
        notes.append("stopped at the map's limit of %g s before the start page's links were read" % limit)
        return [], 0
    meta = doc["metadata"]
    if meta.get("statusCode") == 429:
        notes.append(meta.get("error") or "rate limited")
    elif meta.get("error") and not doc.get("links"):
        notes.append(start_failed(meta.get("statusCode")))
    return doc.get("links") or [], int(was_loaded(meta))


async def api_map(request):
    b = Body(
        await api_body(request),
        (
            "url",
            "limit",
            "search",
            "includeSubdomains",
            "sitemap",
            "ignoreQueryParameters",
            "ignoreCache",
            "timeout",
            "location",
        )
        + COMMON_KEYS,
    )
    url = b.url("url")
    limit = b.int("limit", 5000, 1, 100000)
    search = b.str("search", max_len=500)
    subdomains = b.bool("includeSubdomains", True)
    mode = b.enum("sitemap", "include", ("include", "only", "skip"))
    b.bool("ignoreQueryParameters", None)
    b.bool("ignoreCache", None)
    timeout = b.int("timeout", 0, 0, 300000)
    b.of("location", dict, "object")
    origin = common(b)
    b.done()
    cut = unattended(request)
    caller = "%s (%s)%s" % (request.remote, origin, " unattended" if cut else "")
    # A timeout bounds the whole map, within MAP_MAX_S, the start page's check included: a
    # name whose nameserver never answers ends the map at its limit.
    limit_s = min(MAP_MAX_S, timeout / 1000) if timeout else MAP_MAX_S
    deadline = time.monotonic() + limit_s
    budget = Budget(deadline, limit_s, timeout)
    asked = Asked(url, search, subdomains)
    try:
        why = await within(deadline, check_target(url))
    except TimeoutError:
        log.info("api map %s for %s ran out of time before its first load", urlsplit(url).hostname, caller)
        warning = "stopped at the map's limit of %g s while checking the start page's host" % limit_s
        return web.json_response({"success": True, "links": [], "creditsUsed": 0, "warning": warning})
    if why:
        raise ApiError(502, why)
    notes: list[str] = []
    found: list[str] = []
    loads = 0
    if mode != "skip":
        try:
            found, loads = await sitemap_urls(asked, budget, notes, caller)
        except Refused as exc:
            raise ApiError(429, str(exc), code="RATE_LIMITED") from None
    if not found and mode != "only":
        # No sitemap, or only URLs the map leaves out, such as an excluded subdomain's: the
        # start page's own links, one more paced load.
        found, more = await start_links(url, budget, notes, caller)
        loads += more
    # A start page may have any number of links: they are sorted out in a thread.
    links = await asyncio.to_thread(asked.kept, found, MAP_MAX_URLS + 1)
    if len(links) > MAP_MAX_URLS:
        notes.append("the site lists more than %d URLs, and the rest were left out" % MAP_MAX_URLS)
    links = links[: min(limit, MAP_MAX_URLS)]
    # The URLs are the site's words: scanned as a page's links are, and for a caller
    # no human watches, one that reads as an instruction is left out.
    rules, links, dropped = await asyncio.to_thread(link_injections, links, cut)
    if rules:
        notes.append(
            "possible prompt injection in the site's URLs (%s)%s"
            % (", ".join(sorted(rules)), "; %d were left out" % dropped if dropped else "")
        )
        log.warning(
            "api map %s for %s: injection rules %s in its URLs", urlsplit(url).hostname, caller, sorted(rules)
        )
    reply: dict[str, object] = {"success": True, "links": [{"url": u} for u in links], "creditsUsed": loads}
    if notes:
        reply["warning"] = "; ".join(notes)
    log.info("api map %s for %s: %d links, %d loads", urlsplit(url).hostname, caller, len(links), loads)
    return web.json_response(reply)
