"""An API page load: the target checked, the load taken through a Guard and the
Pacer, and what came back made into a document.
"""

import asyncio
import base64
import concurrent.futures
import math
import re
import time
import zlib
from dataclasses import replace
from urllib.parse import urlsplit

from . import urls, worker
from .base import ApiError, first_line, log, log_line, registrable_domain, span
from .browser import jar_path
from .handoff_settings import HANDOFF_PORT
from .pacing import MAX_QUEUE_MS, Refused, named, pacer, site_gap
from .loading import REASONS, UNREACHABLE, Load, LoadFailed, NoBrowser, render, reply_margin
from .outcomes import failed_as, log_outcome, token
from .reading import FILE_MAX_BYTES, FileProblem, is_raw, text_of
from .engines import refusal as results_refusal
from .guard import Guard, deny_file_read, literal_refusal, vet
from .injection import log_injection, safe_host
from .document import PAGE_UNREAD, failed_document, make_document


class TargetRefused(Exception):
    """The Guard refused the page's own host, as private, denied or unresolvable, or cut its
    connection at LOAD_MAX_BYTES. A refused image or script does not raise this."""


class Refusals:
    """What one load's Guard refused, by host. Each host is logged once: a page can
    ask for one refused host hundreds of times."""

    def __init__(self):
        self.hosts = {}

    def __call__(self, host, why):
        host = (host or "").lower().rstrip(".")
        if host in self.hosts:
            return
        self.hosts[host] = why
        log.info("api load refused: %s", urls.bare(why))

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
    if safe_host(host):
        return why
    return "a site %s" % rest


def unresolved(why):
    return " does not resolve" in why


def over_budget(why):
    """The budget a Guard cut a load at, as it worded it ("2 MB", "0.48 MB"), when why is
    its byte budget's refusal, else None."""
    found = re.search(r"sent more than (\d{1,9}(?:\.\d{1,2})? MB)", why)
    return found.group(1) if found else None


# How many checks resolve a name at once, each on a thread of its own. A lookup
# whose nameserver never answers holds its thread until the system resolver
# gives up, which a check's own timeout does not shorten, so names that never
# answer could otherwise start threads without end. A check past this waits
# for a thread to finish, within its request's time.
CHECK_LOOKUPS = 32


check_lookups = asyncio.Semaphore(CHECK_LOOKUPS)


class OneLookup(concurrent.futures.ThreadPoolExecutor):
    """One check's lookup thread. Its place in CHECK_LOOKUPS is given back when the lookup
    ends, whether or not its check still waits for it: let_go()."""

    def __init__(self, release):
        super().__init__(1, thread_name_prefix="check-dns")
        self.release = release
        self.lookup = None

    def submit(self, fn, /, *args, **kwargs):
        self.lookup = super().submit(fn, *args, **kwargs)
        return self.lookup

    def let_go(self):
        """Give the place back now when no lookup started, else when it ends."""
        if self.lookup is None:
            self.release()
        else:
            self.lookup.add_done_callback(lambda _: self.release())


async def vet_alone(host, port):
    """vet() on a lookup thread of this call's own. A name whose nameserver never
    answers holds up its own check alone, until CHECK_LOOKUPS such lookups are
    under way. Another caller's scrape, crawl page or map goes on without
    waiting for it."""
    await check_lookups.acquire()
    loop = asyncio.get_running_loop()
    resolver = OneLookup(lambda: loop.call_soon_threadsafe(check_lookups.release))
    try:
        return await vet(host, port, resolver)
    finally:
        # A lookup under way ends by itself.
        resolver.shutdown(wait=False, cancel_futures=True)
        resolver.let_go()


async def check_target(url):
    """Raise ApiError before any load and any Pacer turn: 400 for a URL the browser
    and urlsplit read differently (urls.py), and 403 for a search engine's results
    page, or a private, denied or non-routable target. Returns why for a host that
    does not resolve, which is the site's failure, not a refusal. The last two are
    worded by said().

    The first is a 400 because the URL is malformed, as the body's own check of
    it answers, and the caller mends it by writing it plainly. A 403 is for a
    well-formed URL this service will not load."""
    two_ways = urls.refusal(url)
    if two_ways:
        raise ApiError(400, "refused: %s." % two_ways, code="URL_AMBIGUOUS")
    page = results_refusal(url)
    if page:
        raise ApiError(403, "refused: %s." % page, code="RESULTS_PAGE_REFUSED")
    await deny_file_read()
    why = literal_refusal(url)
    if not why:
        # The host the browser connects to, in the form it resolves: a name written
        # with escapes is the name they spell.
        seen = urls.read(url)
        parts = urlsplit(url)
        if seen is not None:
            why, _ = await vet_alone(seen.host, seen.port)
        else:
            why, _ = await vet_alone(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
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
    Logs the load's outcome line, and one for a Refused, whose result is the refusal's
    kind. A TargetRefused and a NoBrowser get none.
    A load stopped from outside, waiting for its turn or under way, is cancelled
    when its caller hung up. One stopped with its own deadline passed is a
    timeout: a crawl's or a map's limit, which is the deadline of each of its loads.

    judge=False is for a file a site may refuse to a browser while it serves
    its pages (robots.txt, a sitemap): a block on it starts no cooldown and
    leaves the site's jar as it was. Its outcome line still says walled.
    """
    site = registrable_domain(url)
    # The wait for a turn is MAX_QUEUE_MS, or what is left of the request's time
    # when that is less. A turn that cannot come by then is refused at once.
    deadline = deadline or time.monotonic() + MAX_QUEUE_MS / 1000
    if how.deadline is not None:
        deadline = min(deadline, how.deadline)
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


# Seconds short of its deadline at which a load stopped from outside still
# counts as out of time: its own stop and its crawl's are set for the same moment.
STOP_SLACK_S = 0.05


async def paced(url, how, site, deadline, caller):
    """guarded()'s load and how long it took in ms, the Pacer's wait left out."""
    pacer.check_cooling(site)
    refusals = Refusals()
    guard = Guard(refusals)
    started = None
    try:
        await guard.start()
        async with pacer.hold(site, deadline) as turn:
            # A caller bringing its own Cookie is someone's login. The load gets no jar,
            # so what a site sets for that login never reaches the next caller.
            # body.HEADERS refuses Authorization and Proxy-Authorization before they
            # get here, and this check would keep either out of a jar as well.
            own_login = any(
                k.lower() in ("cookie", "authorization", "proxy-authorization") for k in how.headers
            )
            jar = None if own_login else jar_path(site)
            started = time.monotonic()
            made = False

            def begun():
                nonlocal made
                made = True

            mine = replace(how, jar=jar, proxy=guard.port, files=True)
            try:
                result = await render(url, mine, deadline, begun)
            except (Refused, NoBrowser):
                # guarded() logs a Refused. A NoBrowser gets no outcome line.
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
                if made:
                    # The gap runs from the end of a load.
                    pacer.site_next[site] = time.monotonic() + site_gap()
                else:
                    # Refused, or cancelled while waiting for a page slot or the browser.
                    # No request reached the site.
                    pacer.refund(turn)
    except asyncio.CancelledError:
        # Stopped from outside. Leaving the blocks above gave back the site's
        # turn, and render() stopped the load, which closes its page and gives
        # back its page slot behind this. With its deadline passed, the stop is
        # the limit of the crawl or the map it is part of, which ends there too.
        late = how.deadline is not None and how.deadline - time.monotonic() <= STOP_SLACK_S
        log_outcome(site, "api", caller, since(started) if started else 0, "timeout" if late else "cancelled")
        raise
    finally:
        # Nothing in close() waits, so a second cancellation cannot cut it short.
        await guard.close()
    return result, since(started)


# How a load's error begins when the browser names its cause: Playwright's
# "Page.goto: ", then a Necko code, its timeout, or that the page crashed.
# Matched at the start only, where the words are the browser's; what follows can
# quote the page's URL. A crash is matched only as the line's whole text.
CAUSE = re.compile(
    r"(?:[A-Za-z]+\.[A-Za-z_]+: )?(?:(NS_[A-Z_]{3,40})\b|(Timeout \d{1,8}ms exceeded)|(Page crashed)\s*$)"
)


# A tab the browser lost, as Playwright reports it. The rest of the browser lives on.
CRASHED = "the browser's tab crashed, most often from running out of memory"


def cause(exc):
    """What a failed load's caller is told of its cause: the browser's error code, its
    timeout or its tab's crash, else the error's type. Never the error's own text,
    which can quote a URL the site chose."""
    found = CAUSE.match(first_line(exc))
    if found and found.group(3):
        return CRASHED
    if found:
        return found.group(1) or found.group(2)
    name = type(exc.__cause__ or exc).__name__
    return name if re.fullmatch(r"[A-Z][A-Za-z_]{2,40}", name) else "Error"


def since(started):
    return (time.monotonic() - started) * 1000


async def scrape_doc(url, how, shape, caller="-", need_links=False):
    """One page as a scrape's `data`.

    A load that the Pacer refused is a 429 in metadata.statusCode, and a site that
    did not answer is a 502 or 504. The HTTP status is 200 for each. shape.cut is
    for a caller no human watches: see document().

    how.timeout is the whole request's, counted from how.started, or from here
    when that is None: the target's check, the wait for a turn, the load and the
    conversion all come out of it, and they stop reply_margin() short of it, so
    a 504 is with the caller before it runs out.

    A crawl gives how its own end as the deadline, a monotonic time. When that
    comes before the page's own deadline it stays the deadline, and a page it
    stops raises TimeoutError, as the crawl's own wait for the page does.
    """
    started = time.monotonic() if how.started is None else how.started
    own = started + how.timeout / 1000 - reply_margin(how.timeout)
    capped = how.deadline is not None and how.deadline < own
    how = replace(how, deadline=how.deadline if capped else own, capped=capped)
    if need_links and "links" not in shape.formats:
        shape = replace(shape, formats=(*shape.formats, "links"))
    # The host alone: a URL's netloc can carry user:password@.
    host = urlsplit(url).hostname or "-"
    try:
        why = await asyncio.wait_for(check_target(url), how.left)
    except TimeoutError:
        log.info("api scrape of %s for %s ran out of time before its load", host, caller)
        return late_document(url, shape.formats, how)
    if why:
        return failed_document(url, shape.formats, 502, "%s: %s" % (REASONS[502], why))
    result, failed = await loaded(url, how, shape, caller, started)
    if result is None:
        return failed
    unread = unread_by_model(result) if shape.extract else None
    try:
        doc = await documented(result, url, replace(shape, extract=False) if unread else shape, how.deadline)
    except worker.Late:
        log.info("api scrape of %s for %s ran out of time in its conversion", host, caller)
        return late_document(url, shape.formats, how)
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
    if result["blocked"]:
        # Before metadata's own warnings: it says what the rest of the document is.
        site = registrable_domain(result.get("url") or url)
        # Every page behind some vendors carries their sign, a site's own 503 included.
        vendor = result["status"] == 403 and result.get("wall") not in (None, "-")
        wall = wall_note(site, result["status"], result["named"] or vendor, result["finishable"])
        doc["warning"] = "; ".join(w for w in (wall, doc.get("warning")) if w)
    if unread:
        doc[PAGE_UNREAD] = unread
    return doc


def wall_note(site, status, known, finishable):
    """The warning on a scrape whose page still reads as blocked: what its text is, how
    long the service now leaves site alone, and the way through when there is
    one. A session may load the site meanwhile when it can ask for a handoff and
    the site has not had its grace (Pacer.claim).

    known says the page is a bot wall's. A 403, 429 or 503 that does not say so may
    be the site's own error. finishable is loading.finishable()'s answer: a
    person is offered nothing else."""
    if known:
        note = "the page is still a bot wall, and what it returned is the wall's own page"
    else:
        note = (
            "the page still reads as blocked (status %s), and what it returned may be a bot wall or "
            "the site's own error page" % status
        )
    left = math.ceil(pacer.cooling_left(site))
    if left >= 120:
        # Up to the minute: the rest began a moment ago, and 899 seconds is 15 minutes.
        left = math.ceil(left / 60) * 60
    if left:
        note += "; the service leaves %s alone for %s" % (named(site), span(left))
    if HANDOFF_PORT and finishable and pacer.claimable(site):
        note += (
            "; a browser session whose token may ask for a handoff can load it once%s, for a person "
            "to finish the page" % (" in that time" if left else "")
        )
    return note


def unread_by_model(result):
    """Why the json and summary formats' model is not given a page that loaded, or None:
    one still walled, or one its site answered with an error. The model would make
    the caller's data out of the wall or the error page, and spend the budget."""
    if result.get("blocked"):
        return "the page is still a bot wall"
    status = result.get("status")
    if isinstance(status, int) and status >= 400:
        return "the page answered HTTP %d" % status
    return None


async def loaded(url, how, shape, caller, started):
    """scrape_doc()'s load: (its result, None), or (None, the document of a load that
    was refused or that its site did not answer). Raises ApiError for the rest, and
    TimeoutError for a load its crawl's end stopped (how.capped)."""
    host = urlsplit(url).hostname or "-"
    try:
        return await guarded(url, how, caller=caller), None
    except Refused as exc:
        log.info("api refused %s for %s: %s", host, caller, urls.bare(str(exc)))
        return None, failed_document(url, shape.formats, 429, str(exc))
    except TargetRefused as exc:
        if unresolved(str(exc)):
            return None, failed_document(url, shape.formats, 502, "%s: %s" % (REASONS[502], said(str(exc))))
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
            # The browser's words can quote what the site chose, and the URL it was given.
            # As one word, like an outcome line's, without the URL's userinfo.
            token(log_line(exc)),
        )
        if UNREACHABLE.search(first):
            status = 504 if "imeout" in first or "TIMEOUT" in first else 502
            if status == 504 and how.capped:
                # All the load had was what its crawl had left. Its navigation gives
                # up a moment before the crawl does, and both are the crawl's end.
                raise TimeoutError from None
            return None, failed_document(url, shape.formats, status, "%s: %s" % (REASONS[status], cause(exc)))
        raise ApiError(
            500, "the page could not be loaded: %s" % cause(exc), code="SCRAPE_FAILED", logged=True
        ) from None


def late_document(url, formats, how):
    """The 504 of a request whose time ran out, worded as a load's own timeout is.
    Raises TimeoutError when it was its crawl's end that ran out (how.capped)."""
    if how.capped:
        raise TimeoutError
    return failed_document(url, formats, 504, "%s: Timeout %dms exceeded" % (REASONS[504], how.timeout))


def file_text(body):
    """A file's bytes as text, gunzipped first when gzipped and decoded by text_of(), or None
    when it unpacks past FILE_MAX_BYTES or will not unpack."""
    if body[:2] == b"\x1f\x8b":
        unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            body = unpack.decompress(body, FILE_MAX_BYTES)
        except zlib.error:
            return None
        if unpack.unconsumed_tail or not unpack.eof:
            return None
    return text_of(body, {})


async def documented(result, url, shape, deadline=None):
    """make_document()'s document, with the screenshot when shape asks for one. Raises
    ApiError 422 for a file the service cannot read, and worker.Late when deadline,
    the request's, passed first."""
    # The image stays out of make_document(), which has no use for it.
    shot, notes = result.pop("screenshot", None), result.pop("shotNotes", [])
    try:
        doc = await make_document(result, url, shape, deadline)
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
    Raises Refused, so a map can stop when the Pacer says to, and TimeoutError when
    deadline, the map's end, passed under the load."""
    try:
        # Never judged: a site that refuses its robots.txt to a browser has not
        # refused its pages.
        # The file has 20 s, or what is left of the map's time when that is less.
        own = time.monotonic() + 20
        due = min(own, deadline)
        result = await guarded(
            url, Load(timeout=20000, human=False, deadline=due), deadline, caller, judge=False
        )
    except Refused:
        raise
    except Exception as exc:  # a missing file is not the map's failure
        if deadline < own and failed_as(first_line(exc)) == "timeout":
            # All the load had was what the map had left, and the map's own wait reports its end.
            raise TimeoutError from None
        log.info("api map could not read %s: %s", token(urlsplit(url).path), token(log_line(exc)))
        return None
    if result["status"] != 200:
        return None
    body = result.get("body")
    if body is not None:
        # Unpacked and decoded off the event loop: a site chooses how big it gets.
        return await asyncio.to_thread(file_text, body)
    return result["content"] if is_raw(result.get("contentType")) else None
