"""POST /v2/crawl: a small synchronous crawl, breadth first from a start page. Scope
says which links it follows, and CRAWL_MAX_PAGES and CRAWL_MAX_S bound it.
"""

import asyncio
import collections
import contextlib
import re
import time
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from aiohttp import web

from .base import ApiError, log, whole
from .injection import safe_host
from .document import CRAWL_LOADED, crawl_skip, was_loaded
from .body import Body, COMMON_KEYS, MISSING, SCRAPE_ELSEWHERE, SCRAPE_KEYS, common, scrape_options
from .fetch import scrape_doc
from . import worker
from .callers import api_body, unattended
from .mapping import same_site, within


CRAWL_MAX_PAGES = whole("CRAWL_MAX_PAGES", 10, 1)


CRAWL_MAX_S = whole("CRAWL_MAX_S", 300, 1, 86400)


# A crawl stops when this many of its pages, one after another, have status 502 or 504,
# the service's for a site that does not answer or the site's own. Each can be a full
# load's wait. A page left out with a note does not reset the count.
CRAWL_UNANSWERED = 2


# A crawl's includePaths and excludePaths are the caller's regular expressions,
# run on paths the site wrote: all of a page's links go to the worker in one
# job, which has PATTERN_MAX_S, and each path is cut to PATH_MAX_CHARS first.
PATTERN_MAX_S = 1


PATH_MAX_CHARS = 2000


@dataclass(frozen=True)
class Scope:
    """What a crawl covers: the links it follows from url, how deep, and how many pages.

    A crawl takes the hosts a map takes (same_site): url's host and its www.
    form, or the bare name when url's host is the www. form, so a start page
    that redirects between the two keeps its links. subdomains takes every host
    of the site. entire takes the whole site, not only what is below url's
    path. no_query makes two links that differ only in their query string one
    page. include and exclude are regular expressions a link's path must and
    must not match, which the worker runs.
    """

    url: str
    pages: int
    depth: int = 10
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    entire: bool = False
    subdomains: bool = False
    no_query: bool = False

    def key(self, link):
        """What two links share when the crawl takes them as one page: the URL with
        its host lower-cased and any www. dropped, without its fragment, and without
        its query under no_query. A start that redirects to its www. form, or from
        it, would otherwise load its page again from a link to itself. So would one
        given as a bare host, whose own links to it end in the slash."""
        parts = urlsplit(link)
        user, at, host = parts.netloc.rpartition("@")
        host = host.lower().removeprefix("www.")
        query = "" if self.no_query else parts.query
        path = parts.path or "/"
        return parts._replace(netloc=user + at + host, path=path, fragment="", query=query).geturl()

    def path_of(self, link):
        """link's path, cut to PATH_MAX_CHARS, when link is on the site and in reach of
        url, for the patterns to decide; else None."""
        try:
            parts = urlsplit(link)
        except ValueError:
            return None
        if not same_site(link, self.url, self.subdomains):
            return None
        path, base = parts.path or "/", urlsplit(self.url).path or "/"
        if not self.entire and path != base and not path.startswith(base.rstrip("/") + "/"):
            return None
        return path[:PATH_MAX_CHARS]

    def unseen(self, found, seen):
        """(link, path) for each link of found that is in reach and has no key in seen,
        one link per key, in order. A page may have any number of links, so the crawl
        runs this in a thread."""
        # One link per key: links with one key share a path, so the patterns agree on them.
        fresh: dict[str, str] = {}
        for nxt in found:
            with contextlib.suppress(ValueError):
                fresh.setdefault(self.key(nxt), nxt)
        return [
            (link, path)
            for key, link in fresh.items()
            if key not in seen and (path := self.path_of(link)) is not None
        ]

    def enqueue(self, links, seen, queue, depth):
        """Queue links at depth, each one's key added to seen. In a thread, as unseen() is."""
        for nxt in links:
            seen.add(self.key(nxt))
            queue.append((nxt, depth))

    async def follows(self, candidates, deadline=None):
        """The links of candidates, (link, path) pairs from unseen(), that the crawl
        follows, in order.

        The patterns run in the worker, in one job for all of them. A job that
        runs past PATTERN_MAX_S is the caller's: ApiError 400 naming the pattern.
        The wait for the worker and the job end at deadline, the crawl's end, and
        one that it cuts short raises worker.Late."""
        if not candidates or not (self.include or self.exclude):
            return [link for link, _ in candidates]
        job = {
            "paths": [p for _, p in candidates],
            "include": list(self.include),
            "exclude": list(self.exclude),
        }
        try:
            result = await worker.run("regex", job, PATTERN_MAX_S, deadline=deadline)
        except worker.Timeout as exc:
            raise ApiError(400, "Bad Request", details=[slow_pattern(self, exc.at)]) from None
        return [link for (link, _), ok in zip(candidates, result["follows"], strict=True) if ok]


def slow_pattern(scope, at):
    """The issue for a pattern that ran past PATTERN_MAX_S. at is the worker's last report,
    ["include", i] or ["exclude", i], or None."""
    fields = {"include": ("includePaths", scope.include), "exclude": ("excludePaths", scope.exclude)}
    if isinstance(at, list) and len(at) == 2 and at[0] in fields and isinstance(at[1], int):
        field, patterns = fields[at[0]]
        if 0 <= at[1] < len(patterns):
            return {
                "code": "custom",
                "path": [field, at[1]],
                "message": "%r took longer than %gs on this site's link paths. Use a pattern without "
                "nested repetition, which can take exponential time" % (patterns[at[1]], PATTERN_MAX_S),
            }
    return {
        "code": "custom",
        "path": [],
        "message": "includePaths and excludePaths took longer than %gs on this site's link paths"
        % PATTERN_MAX_S,
    }


def plain_host(link):
    """link's host when it is a plain host name that trips no injection rule, else "the site".
    A crawl's warning reads as the service's words, and a host name is the site's."""
    try:
        host = urlsplit(link).hostname
    except ValueError:
        return "the site"
    return safe_host(host) or "the site"


def stop_note(link, meta):
    """Why a crawl stopped at a page answered 429, in fixed words: the error's own may name the site."""
    if was_loaded(meta):
        why = "%s answered 429 Too Many Requests" % plain_host(link)
    else:
        why = "the rate limits refused the next load from %s" % plain_host(link)
    return "stopped: %s; the rest were not loaded" % why


def landed(scope, meta):
    """scope.key() of a page's final URL. None when the metadata holds the injection marker
    in its place (document.said_address), which every such page of a crawl would share."""
    address = meta.get("url") or ""
    if not address.startswith(("http://", "https://")):
        return None
    try:
        return scope.key(address)
    except ValueError:
        return None


class Pages:
    """A crawl's pages and its queue of links.

    Pages are deduplicated by final URL as well as by link. turn() passes over a link whose
    page an earlier redirect loaded. That a link redirects to a page already loaded is known
    only after its load: take() drops the copy, and the load counts toward scope.pages.
    So does the load of a page the crawl cannot read, or that the site answers with 429
    (unread). Otherwise a site that redirects every link to one page, or links to nothing
    but archives, would keep the crawl loading until CRAWL_MAX_S.
    """

    def __init__(self, scope):
        self.scope = scope
        self.queue = collections.deque([(scope.url, 0)])
        self.seen = {scope.key(scope.url)}
        self.have: set[str] = set()
        self.docs: list[dict] = []
        self.repeats = 0
        self.unread = 0

    @property
    def loaded(self):
        return len(self.docs) + self.repeats + self.unread

    @property
    def full(self):
        return self.loaded >= self.scope.pages

    def turn(self):
        """The next (link, depth) to load, or None."""
        while self.queue and not self.full:
            link, depth = self.queue.popleft()
            if self.scope.key(link) not in self.have:
                return link, depth
        return None

    def take(self, doc):
        """Add doc to the pages. False when its final URL is one the crawl already has."""
        at = landed(self.scope, doc["metadata"])
        if at in self.have:
            self.repeats += 1
            return False
        if at is not None:
            self.have.add(at)
            self.seen.add(at)
        self.docs.append(doc)
        return True


async def crawl(scope, how, shape, caller, notes):
    """The Pages scope covers, breadth first from scope.url, until scope.pages or CRAWL_MAX_S.

    An ApiError or a 429 before the crawl has a page is raised as its own answer. After
    that, an ApiError leaves its page out with a note and the crawl goes on, and a 429 stops
    the crawl with the pages it has. A page with status 502 or 504 is kept as a page.
    """
    deadline = time.monotonic() + CRAWL_MAX_S
    unanswered = 0
    pages = Pages(scope)
    while (turn := pages.turn()) is not None:
        link, depth = turn
        try:
            # Each page's load ends at the crawl's end when that comes before its own
            # timeout, so a load the crawl's limit stops is a timeout in the outcome log.
            page = replace(how, deadline=deadline)
            doc = await within(deadline, scrape_doc(link, page, shape, caller, need_links=True))
        except TimeoutError:
            notes.append(over_time(len(pages.docs)))
            break
        except ApiError as exc:
            if not pages.docs:
                raise
            code = exc.body.get("code")
            pages.unread += code in CRAWL_LOADED
            note = crawl_skip(link, code)
            if note not in notes:  # the same for every such page of a host
                notes.append(note)
            continue
        meta = doc["metadata"]
        if meta.get("statusCode") == 429:
            if not pages.docs:
                # scrape_doc logged the Pacer's refusal.
                raise ApiError(429, meta.get("error") or "rate limited", code="RATE_LIMITED", logged=True)
            pages.unread += was_loaded(meta)
            notes.append(stop_note(link, meta))
            break
        found = doc.get("links") or []
        if "links" not in shape.formats:
            doc.pop("links", None)
        kept = pages.take(doc)
        unanswered = unanswered + 1 if meta.get("statusCode") in (502, 504) else 0
        if unanswered >= CRAWL_UNANSWERED:
            notes.append(
                "stopped: %s did not answer %d pages in a row; the rest were not loaded"
                % (plain_host(link), CRAWL_UNANSWERED)
            )
            break
        # A crawl that has all its pages needs no more links.
        if (
            kept
            and depth < scope.depth
            and not pages.full
            and not await follow(pages, found, depth + 1, notes, deadline)
        ):
            break
    if pages.repeats:
        notes.append("links left out because they redirect to a page already loaded: %d" % pages.repeats)
    return pages


async def follow(pages, found, depth, notes, deadline):
    """Queue the links of found that the crawl follows. False when the crawl has to stop."""
    scope = pages.scope
    try:
        follows = await next_links(scope, found, pages.seen, notes, deadline)
    except worker.Late:
        notes.append(over_time(len(pages.docs)))
        return False
    if follows is None:
        return False
    await asyncio.to_thread(scope.enqueue, follows, pages.seen, pages.queue, depth)
    return True


def over_time(pages):
    """The note for a crawl stopped at CRAWL_MAX_S with pages loaded."""
    note = "stopped at the crawl's limit of %d s with %d pages; the rest were not loaded"
    return note % (CRAWL_MAX_S, pages)


async def next_links(scope, found, seen, notes, deadline):
    """The links of a page the crawl follows and has not seen, or None when the patterns
    could not sort them: one ran too long, or the worker failed. The crawl stops there,
    and the pages it loaded stand. Raises worker.Late when deadline, the crawl's end,
    came first."""
    candidates = await asyncio.to_thread(scope.unseen, found, seen)
    try:
        return await scope.follows(candidates, deadline)
    except ApiError as exc:
        issue = (exc.body.get("details") or [{}])[0]
        notes.append("stopped: %s" % issue.get("message", "a pattern ran too long"))
    except worker.Failed as exc:
        # The kind alone: the worker's message names its path.
        log.warning("crawl: the worker failed on the patterns (%s)", exc.kind or "it exited")
        notes.append("stopped: includePaths and excludePaths could not be run; the rest were not loaded")
    return None


def warm_patterns(raw):
    """Compile a crawl's patterns into re's cache, so the body's own check, on the event
    loop, finds each one there. A bad pattern is left for that check to name."""
    if not isinstance(raw, dict):
        return
    for name in ("includePaths", "excludePaths"):
        patterns = raw.get(name)
        if isinstance(patterns, list):
            for p in patterns[:20]:
                if isinstance(p, str) and len(p) <= 200:
                    with contextlib.suppress(re.error, RecursionError, OverflowError):
                        re.compile(p)


async def api_crawl(request):
    raw_body = await api_body(request)
    # A pattern can take a tenth of a second to compile, and a crawl may name 40.
    await asyncio.to_thread(warm_patterns, raw_body)
    b = Body(
        raw_body,
        (
            "url",
            "limit",
            "includePaths",
            "excludePaths",
            "maxDiscoveryDepth",
            "crawlEntireDomain",
            "allowSubdomains",
            "allowExternalLinks",
            "ignoreQueryParameters",
            "sitemap",
            "scrapeOptions",
            "delay",
            "maxConcurrency",
            "zeroDataRetention",
        )
        + COMMON_KEYS,
        {
            "webhook": "webhooks are not offered here; a crawl answers when it is done",
            "prompt": "a prompt is not offered here; name includePaths and excludePaths",
        },
    )
    url = b.url("url")
    limit = b.int("limit", CRAWL_MAX_PAGES, 1, 100000)
    include = b.strings("includePaths", re.compile, "a regular expression", max_items=20, max_len=200)
    exclude = b.strings("excludePaths", re.compile, "a regular expression", max_items=20, max_len=200)
    depth = b.int("maxDiscoveryDepth", 10, 0, 100)
    entire = b.bool("crawlEntireDomain", False)
    subdomains = b.bool("allowSubdomains", False)
    if b.bool("allowExternalLinks", False):
        b.add("custom", ["allowExternalLinks"], "a crawl stays on its own site here")
    no_query = b.bool("ignoreQueryParameters", False)
    b.enum("sitemap", None, ("include", "skip", "only"))
    b.int("delay", 0, 0, 3600)
    b.int("maxConcurrency", 1, 1, 100)
    b.bool("zeroDataRetention", None)
    raw = b.of("scrapeOptions", dict, "object")
    sub = Body(
        {} if raw is MISSING else raw, SCRAPE_KEYS, SCRAPE_ELSEWHERE, path=["scrapeOptions"], issues=b.issues
    )
    how, shape, _ = scrape_options(sub)
    origin = common(b)
    b.done()
    cut = unattended(request)
    caller = "%s (%s)%s" % (request.remote, origin, " unattended" if cut else "")
    scope = Scope(
        url,
        pages=min(limit, CRAWL_MAX_PAGES),
        depth=depth,
        include=tuple(include),
        exclude=tuple(exclude),
        entire=entire,
        subdomains=subdomains,
        no_query=no_query,
    )
    started = time.monotonic()
    notes: list[str] = []
    if limit > CRAWL_MAX_PAGES:
        notes.append(
            "a crawl here loads at most %d pages; limit %d was cut to that" % (CRAWL_MAX_PAGES, limit)
        )
    pages = await crawl(scope, how, replace(shape, cut=cut), caller, notes)
    docs = pages.docs
    reply: dict[str, object] = {
        "success": True,
        "status": "completed",
        "total": len(docs),
        "completed": len(docs),
        "creditsUsed": pages.loaded,
        "data": docs,
    }
    flagged = sum(1 for d in docs if d["metadata"].get("injection"))
    if flagged:
        notes.append(
            "possible prompt injection on %d of the %d pages; each page's warning says where"
            % (flagged, len(docs))
        )
    if notes:
        reply["warning"] = "; ".join(notes)
    log.info(
        "api crawl %s for %s: %d pages %ds",
        urlsplit(url).hostname,
        caller,
        len(docs),
        time.monotonic() - started,
    )
    return web.json_response(reply)


async def api_crawl_status(request):
    raise ApiError(
        404,
        "Crawl job not found. Crawls here are synchronous: POST /v2/crawl answers "
        "with the pages, and there are no crawl ids.",
    )
