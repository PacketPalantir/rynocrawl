"""An API page load: the target checked, the load taken through a Guard and the
Pacer, and what came back made into a document.
"""

import asyncio
import base64
import re
import time
import zlib
from dataclasses import replace
from urllib.parse import urlsplit

from .base import ApiError, first_line, log, registrable_domain
from .browser import jar_path
from .pacing import MAX_QUEUE_MS, Refused, pacer, site_gap
from .loading import (
    FILE_MAX_BYTES,
    REASONS,
    UNREACHABLE,
    FileProblem,
    Load,
    LoadFailed,
    failed_as,
    is_raw,
    log_outcome,
    render,
)
from .guard import Guard, literal_refusal, vet
from .injection import log_injection, safe_host
from .document import failed_document, make_document


class TargetRefused(Exception):
    """The Guard refused the page itself (not one of its images): a private, denied or unresolvable host."""


class Refusals:
    """What one load's Guard refused, by host."""

    def __init__(self):
        self.hosts = {}

    def __call__(self, host, why):
        host = (host or "").lower().rstrip(".")
        self.hosts.setdefault(host, why)
        log.info("api load refused: %s", why)

    def of_navigation(self, exc):
        for url in exc.navigations if isinstance(exc, LoadFailed) else []:
            try:
                host = (urlsplit(url).hostname or "").lower().rstrip(".")
            except ValueError:
                continue
            if host in self.hosts:
                return self.hosts[host]
        return None


def said(why):
    """A Guard's refusal as a caller is told it: its own words, with the host it
    names kept only when the host is a plain name that reads as no instruction.

    A redirect's host is the site's choice and can spell anything a name can,
    so one that trips an injection rule, as written or with its dots and
    hyphens read as spaces, becomes "a site".
    """
    host, _, rest = why.partition(" ")
    if host == "a":  # the Guard's refusals that name no host
        return why
    if safe_host(host.rstrip(",")):
        return why
    return "a site%s %s" % ("," if host.endswith(",") else "", rest)


def unresolved(why):
    return " does not resolve" in why


def over_budget(why):
    """The budget a Guard cut a load at, as it worded it ("2 MB", "0.48 MB"), when why is
    its byte budget's refusal, else None."""
    found = re.search(r"sent more than (\d{1,9}(?:\.\d{1,2})? MB)", why)
    return found.group(1) if found else None


async def check_target(url):
    """Raise ApiError 403 for a private, denied or non-routable target, before any load.
    Returns why for a host that does not resolve, which is the site's failure, not a refusal.
    Either is worded by said()."""
    why = literal_refusal(url)
    if not why:
        parts = urlsplit(url)
        why, _ = await vet(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        if why and unresolved(why):
            return said(why)
    if why:
        raise ApiError(
            403, "refused: %s. This service loads public pages only." % said(why), code="TARGET_REFUSED"
        )
    return None


async def guarded(url, how, deadline=None, caller="-", judge=True):
    """One page load for the API: through its own Guard, paced like a scrape, in the site's jar.

    Raises Refused when the Pacer will not load it, TargetRefused when the Guard
    refused the page or a redirect it took, and the load's own error otherwise.
    Logs the load's outcome line, and a refusal's, whose result is the refusal's kind.

    judge=False is for a file a site may refuse to a browser while it serves
    its pages (robots.txt, a sitemap): a block on it starts no cooldown and
    leaves the site's jar as it was. Its outcome line still says walled.
    """
    site = registrable_domain(url)
    # HOOK, for after 2026-12-26: how.timeout becomes the deadline of
    # the whole request. Until then it bounds navigation only, the queue wait is
    # MAX_QUEUE_MS, and loading.hard_limit() is the one bound on everything. The
    # change is made here and there: this deadline becomes
    # min(MAX_QUEUE_MS, what is left of how.timeout), and the load gets what is left.
    deadline = deadline or time.monotonic() + MAX_QUEUE_MS / 1000
    try:
        result, ms = await paced(url, replace(how, judge=judge), site, deadline, caller)
    except Refused as exc:
        log_outcome(site, "api", caller, 0, exc.kind)
        raise
    # A redirect can land on another site. Its wall, its cooldown and its gap are that
    # site's: the outcome line names it, and the next load of it waits its gap.
    landed = registrable_domain(result.get("url") or url) or site
    if landed != site:
        pacer.site_next[landed] = max(pacer.site_next.get(landed, 0), time.monotonic() + site_gap())
    log_outcome(landed, "api", caller, ms, result)
    if result["blocked"] and judge:
        pacer.block(landed)
    return result


async def paced(url, how, site, deadline, caller):
    """guarded()'s load and how long it took in ms, the Pacer's wait left out."""
    pacer.check_cooling(site)
    refusals = Refusals()
    guard = Guard(refusals)
    await guard.start()
    try:
        async with pacer.hold(site, deadline):
            # A caller bringing its own Cookie or Authorization is someone's login. The
            # load gets no jar, so what a site sets for that login never reaches the next
            # caller.
            own_login = any(
                k.lower() in ("cookie", "authorization", "proxy-authorization") for k in how.headers
            )
            jar = None if own_login else jar_path(site)
            started = time.monotonic()
            try:
                result = await render(url, replace(how, jar=jar, proxy=guard.port, files=True), deadline)
            except Refused:
                # No page slot came free in time: nothing loaded, and guarded() logs the refusal.
                raise
            except asyncio.CancelledError:
                # A crawl or a map out of time stopped the load, as a hard stop would.
                log_outcome(site, "api", caller, since(started), "timeout")
                raise
            except FileProblem:
                # The site answered with a file this service will not read.
                log_outcome(site, "api", caller, since(started), "passed")
                raise
            except Exception as exc:
                why = refusals.of_navigation(exc)
                if why:
                    raise TargetRefused(why) from None
                log_outcome(site, "api", caller, since(started), failed_as(first_line(exc)))
                raise
            finally:
                # The gap runs from the end of a load.
                pacer.site_next[site] = time.monotonic() + site_gap()
    finally:
        await guard.close()
    return result, since(started)


# How a load's error begins when the browser names its cause: Playwright's
# "Page.goto: ", then a Necko code or its timeout. Matched at the start only,
# where the words are the browser's; what follows can quote the page's URL.
CAUSE = re.compile(r"(?:[A-Za-z]+\.[A-Za-z_]+: )?(?:(NS_[A-Z_]{3,40})\b|(Timeout \d{1,8}ms exceeded))")


def cause(exc):
    """What a failed load's caller is told of its cause: the browser's error code or
    its timeout, else the error's type. Never the error's own text, which can
    quote a URL the site chose."""
    found = CAUSE.match(first_line(exc))
    if found:
        return found.group(1) or found.group(2)
    name = type(exc.__cause__ or exc).__name__
    return name if re.fullmatch(r"[A-Z][A-Za-z_]{2,40}", name) else "Error"


def since(started):
    return (time.monotonic() - started) * 1000


async def scrape_doc(url, how, shape, caller="-", need_links=False):
    """One page as Firecrawl's document.

    As Firecrawl reported them: a load the Pacer refused is a 429 in the
    document's metadata, a site that did not answer a 502 or 504. shape.cut is
    for a caller no human watches: see document().
    """
    started = time.monotonic()
    if need_links and "links" not in shape.formats:
        shape = replace(shape, formats=(*shape.formats, "links"))
    # The host alone: a URL's netloc can carry user:password@.
    host = urlsplit(url).hostname or "-"
    why = await check_target(url)
    if why:
        return failed_document(url, shape.formats, 502, "%s: %s" % (REASONS[502], why))
    try:
        result = await guarded(url, how, caller=caller)
    except Refused as exc:
        log.info("api refused %s for %s: %s", host, caller, exc)
        return failed_document(url, shape.formats, 429, str(exc))
    except TargetRefused as exc:
        if unresolved(str(exc)):
            return failed_document(url, shape.formats, 502, "%s: %s" % (REASONS[502], said(str(exc))))
        budget = over_budget(str(exc))
        if budget is not None:
            # The Guard closed a connection at its byte budget: the page's size, and no private target.
            raise ApiError(
                422,
                "the page sent more than %s on one connection, which is this service's limit" % budget,
                code="TOO_LARGE",
            ) from None
        raise ApiError(
            403, "refused: %s. This service loads public pages only." % said(str(exc)), code="TARGET_REFUSED"
        ) from None
    except FileProblem as exc:
        raise ApiError(422, str(exc), code="FILE_UNREADABLE") from None
    except Exception as exc:
        first = first_line(exc)
        log.warning(
            "api scrape failed %s for %s after %dms: %s",
            host,
            caller,
            (time.monotonic() - started) * 1000,
            first,
        )
        if UNREACHABLE.search(first):
            status = 504 if "imeout" in first or "TIMEOUT" in first else 502
            return failed_document(url, shape.formats, status, "%s: %s" % (REASONS[status], cause(exc)))
        raise ApiError(
            500, "the page could not be loaded: %s" % cause(exc), code="SCRAPE_FAILED", logged=True
        ) from None
    doc = await documented(result, url, shape)
    log.info(
        "api scraped %s for %s status=%s chars=%d %dms",
        host,
        caller,
        result["status"],
        len(doc.get("markdown") or ""),
        (time.monotonic() - started) * 1000,
    )
    report = doc["metadata"].get("injection")
    if report:
        log_injection(url, caller, report)
    return doc


def file_text(body):
    """A file's bytes as text, gunzipped first when gzipped, or None when it unpacks past
    FILE_MAX_BYTES or will not unpack."""
    if body[:2] == b"\x1f\x8b":
        unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            body = unpack.decompress(body, FILE_MAX_BYTES)
        except zlib.error:
            return None
        if unpack.unconsumed_tail or not unpack.eof:
            return None
    return body.decode("utf-8", "replace")


async def documented(result, url, shape):
    """make_document()'s document, with the screenshot when shape asks for one. Raises
    ApiError 422 for a file the service cannot read."""
    # The image stays out of make_document(), which has no use for it.
    shot, notes = result.pop("screenshot", None), result.pop("shotNotes", [])
    try:
        doc = await make_document(result, url, shape)
    except FileProblem as exc:
        raise ApiError(422, str(exc), code="FILE_UNREADABLE") from None
    if "screenshot" in shape.formats:
        with_screenshot(doc, shot, notes)
    return doc


def with_screenshot(doc, data, notes):
    """Add to doc the screenshot a scrape asked for, and a warning for each note on it.

    The image is a data: URL holding the JPEG. Firecrawl's cloud sends a link to
    an image it stores, and rynocrawl stores nothing. An image that could not be
    taken is "", and a note says why.
    """
    doc["screenshot"] = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii") if data else ""
    if notes:
        doc["warning"] = "; ".join([w for w in (doc.get("warning"),) if w] + notes)


async def fetch_file(url, deadline, caller="-"):
    """robots.txt or a sitemap, as text, or None when it is missing, blocked or not a file.
    Raises Refused, so a map can stop when the Pacer says to."""
    try:
        # Never judged: a site that refuses its robots.txt to a browser has not
        # refused its pages.
        result = await guarded(url, Load(timeout=20000, human=False), deadline, caller, judge=False)
    except Refused:
        raise
    except Exception as exc:  # a missing file is not the map's failure
        log.info("api map could not read %s: %s", urlsplit(url).path, first_line(exc))
        return None
    if result["status"] != 200:
        return None
    body = result.get("body")
    if body is not None:
        # Unpacked and decoded off the event loop: a site chooses how big it gets.
        return await asyncio.to_thread(file_text, body)
    return result["content"] if is_raw(result.get("contentType")) else None
