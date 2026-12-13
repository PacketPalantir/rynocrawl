"""An API page load: the target checked, the load taken through a Guard and the
Pacer, and what came back made into a document.
"""

import asyncio
import time
import zlib
from dataclasses import replace
from urllib.parse import urlsplit

from .base import ApiError, first_line, log, registrable_domain
from .browser import jar_path
from .pacing import MAX_QUEUE_MS, Cooling, Refused, pacer, site_gap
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
from .injection import log_injection
from .document import document, failed_document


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


def unresolved(why):
    return " does not resolve" in why


async def check_target(url):
    """Raise ApiError 403 for a private, denied or non-routable target, before any load.
    Returns why for a host that does not resolve, which is the site's failure, not a refusal."""
    why = literal_refusal(url)
    if not why:
        parts = urlsplit(url)
        why, _ = await vet(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        if why and unresolved(why):
            return why
    if why:
        raise ApiError(403, "refused: %s. This service loads public pages only." % why, code="TARGET_REFUSED")
    return None


async def guarded(url, how, deadline=None, caller="-"):
    """One page load for the API: through its own Guard, paced like a scrape, in the site's jar.

    Raises Refused when the Pacer will not load it, TargetRefused when the Guard
    refused the page or a redirect it took, and the load's own error otherwise.
    Logs the load's outcome line, and a refusal's while the site is cooling down.
    """
    site = registrable_domain(url)
    try:
        result, ms = await paced(url, how, site, deadline or time.monotonic() + MAX_QUEUE_MS / 1000, caller)
    except Cooling:
        log_outcome(site, "api", caller, 0, "cooling")
        raise
    log_outcome(site, "api", caller, ms, result)
    if result["blocked"]:
        pacer.block(site)
    return result


async def paced(url, how, site, deadline, caller):
    """guarded()'s load and how long it took in ms, the Pacer's wait left out."""
    pacer.check_cooling(site)
    refusals = Refusals()
    guard = Guard(refusals)
    await guard.start()
    try:
        lock = pacer.site_locks[site]
        try:
            await asyncio.wait_for(lock.acquire(), max(0.1, deadline - time.monotonic()))
        except TimeoutError:
            raise Refused(
                "%s is busy with another load for longer than %ds" % (site, MAX_QUEUE_MS // 1000)
            ) from None
        try:
            await pacer.wait_turn(site, deadline)
            # A caller bringing its own Cookie header is someone's login, not the visitor's.
            own_cookie = any(k.lower() == "cookie" for k in how.headers)
            jar = None if own_cookie else jar_path(site)
            started = time.monotonic()
            try:
                result = await render(url, replace(how, jar=jar, proxy=guard.port, files=True))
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
                pacer.site_next[site] = time.monotonic() + site_gap()
        finally:
            lock.release()
    finally:
        await guard.close()
    return result, since(started)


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
    host = urlsplit(url).netloc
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
            return failed_document(url, shape.formats, 502, "%s: %s" % (REASONS[502], exc))
        raise ApiError(
            403, "refused: %s. This service loads public pages only." % exc, code="TARGET_REFUSED"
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
            return failed_document(url, shape.formats, status, "%s: %s" % (REASONS[status], first))
        raise ApiError(500, "the page could not be loaded: %s" % first, code="SCRAPE_FAILED") from None
    try:
        doc = await asyncio.to_thread(document, result, url, shape)
    except FileProblem as exc:
        raise ApiError(422, str(exc), code="FILE_UNREADABLE") from None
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


async def fetch_file(url, deadline, caller="-"):
    """robots.txt or a sitemap, as text, or None when it is missing or not a file.
    Raises Refused, so a map can stop when the Pacer says to."""
    try:
        result = await guarded(url, Load(timeout=20000, human=False), deadline, caller)
    except Refused:
        raise
    except Exception as exc:  # a missing file is not the map's failure
        log.info("api map could not read %s: %s", urlsplit(url).path, first_line(exc))
        return None
    if result["status"] != 200:
        return None
    body = result.get("body")
    if body is not None:
        if body[:2] == b"\x1f\x8b":
            unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                body = unpack.decompress(body, FILE_MAX_BYTES * 5)
            except zlib.error:
                return None
            if unpack.unconsumed_tail:
                return None
        return body.decode("utf-8", "replace")
    return result["content"] if is_raw(result.get("contentType")) else None
