"""One page load: how it is asked for (Load), input like a person's, waiting out a
challenge, taking a download, and rendering a scrape.
"""

import asyncio
import contextlib
import ipaddress
import os
import random
import re
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as PlaywrightTimeout

from . import urls
from .base import at_pace, log, megabytes, registrable_domain, site_state, whole, write_site_jar
from .browser import CLOSE_S, MAX_PAGES, holder, make_context, pages
from .pacing import Refused
from .playwright_private import landing
from .psl import is_suffix
from .outcomes import wall_of
from .reading import FILE_MAX_BYTES, TITLE_S, FileProblem, header_size, is_raw, raw_text, rendered, take_file
from .screenshot import add_shot


CHALLENGE_WAIT_MS = whole("CHALLENGE_WAIT_MS", 15000, 0, 3_600_000)


# 0 skips the wait for the network to go quiet.
SETTLE_MS = whole("SETTLE_MS", 3000, 0, 3_600_000)


# Seconds before a request's timeout runs out at which its work is stopped, so
# the answer is with the caller by the time a client that waits no longer than
# the same timeout gives up. A quarter of the timeout when that is less.
REPLY_MARGIN_S = 1


# Seconds of a request's time kept back for reading the page and converting it,
# a quarter of the timeout when that is less. The waits a loaded page is given
# (the settle, the visitor's wandering, waitFor) end this long before the
# deadline, so a page that loaded in time is returned and not timed out.
WRAP_UP_S = 3


# Seconds of a load's time kept back from its navigation, a quarter of what is
# left when that is less: a navigation that runs out is still asked for the file
# it brought (salvage) before the load is stopped.
SALVAGE_S = 0.5


# Seconds a load took beyond the waits it was asked for while timeout bounded
# each navigation step alone. Nothing stops a load by it now: it is kept for
# LOAD_BASE_S.
HARD_MARGIN_S = 45


# What a load took besides its navigation steps and its waitFor while timeout
# bounded each step alone: the challenge wait, wait_out()'s 10 s for a cleared
# challenge to finish loading, the settle, and HARD_MARGIN_S. GET / still
# reports it. A load now ends by its request's deadline, so a client that
# allows for it waits longer than it needs to.
LOAD_BASE_S = (CHALLENGE_WAIT_MS + 10000 + SETTLE_MS) / 1000 + HARD_MARGIN_S


CHALLENGE_TITLE = re.compile(
    r"just a moment|checking your browser|attention required|pardon our interruption|"
    r"press (&|and) hold|verify you are (a )?human|robot or human|access to this page has been denied",
    re.I,
)


CHALLENGE_STATUS = {403, 429, 503}


# A challenge page's complete title. It is required when the status is not in
# CHALLENGE_STATUS, because an ordinary page's title can contain one of the phrases,
# as "Just a Moment (song)" does.
CHALLENGE_WHOLE = re.compile(
    r"\s*(?:%s)(?:[\s.!?\u2026]*|[\s.!?\u2026]*\|.*|,? (?:before|by|to|because) .*)"
    % CHALLENGE_TITLE.pattern,
    re.I | re.S,
)


# A load that ran out of time or failed on the network, which fetch.loaded() answers
# with a 504 or a 502. After a timeout the site may have been reached.
UNREACHABLE = re.compile(r"Timeout \d+ms exceeded|NS_ERROR_NET_|NS_ERROR_CONNECTION_REFUSED")


REASONS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    410: "Gone",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


class LoadFailed(Exception):
    """An API load that failed, with the main frame's navigations, so a refused redirect can be named."""

    def __init__(self, cause, navigations):
        super().__init__(str(cause) or type(cause).__name__)
        self.navigations = navigations


class OutOfTime(RuntimeError):
    """A load whose request ran out of time: see out_of_time()."""


class NoBrowser(RuntimeError):
    """A load that never had a browser: its wait for one ran out of time, or the launch
    failed. No request was made, so the site saw nothing."""


@dataclass(frozen=True)
class Shot:
    """A screenshot a scrape asked for: the whole page or the window, its JPEG
    quality, and the window's size (width, height) when the caller named one."""

    full_page: bool = False
    quality: int = 70
    viewport: tuple[int, int] | None = None


@dataclass(frozen=True)
class Load:
    """How one page is loaded: everything render() and load() take besides the URL.

    Times are in milliseconds. timeout is the whole request's: deadline is the
    monotonic time it runs out, less the reply's margin, and render() counts it
    from the load's start when the caller set none. capped says the deadline
    is the end of the crawl the load is part of, which came first. started is
    when a scrape's request arrived, a monotonic time, when work before the load
    came out of its timeout (the json format's schema check). jar is the
    site's cookie file, kept across loads;
    proxy the port of the Guard the load goes through. files is the API's: XML
    stays raw, a PDF or a download comes back as bytes. The visitor wanders and
    scrolls when human is true, by default when there is a jar. judge false is
    for a load whose block says nothing of the site: a blocked load then keeps the
    jar. A load that is not blocked saves its cookies to it all the same.
    shot is the screenshot a scrape asked for, taken once the page is read.
    """

    headers: dict[str, str] = field(default_factory=dict)
    skip_tls: bool = False
    timeout: int = 30000
    deadline: float | None = None
    capped: bool = False
    started: float | None = None
    wait_after_load: int = 0
    jar: str | None = None
    proxy: int | None = None
    files: bool = False
    human: bool | None = None
    judge: bool = True
    shot: Shot | None = None

    @property
    def humanlike(self):
        return self.jar is not None if self.human is None else self.human

    @property
    def left(self):
        """Seconds until the deadline, or all of timeout when there is none."""
        if self.deadline is None:
            return self.timeout / 1000
        return max(0.0, self.deadline - time.monotonic())

    @property
    def spare(self):
        """Seconds a loaded page may still be waited on: what is left, less the
        time kept back to read and convert it."""
        return max(0.0, self.left - min(WRAP_UP_S, self.timeout / 4000))


def reply_margin(timeout):
    """Seconds before a timeout of that many ms runs out at which the work stops."""
    return min(REPLY_MARGIN_S, timeout / 4000)


def out_of_time(how, doing=""):
    """The error of a load whose request ran out of time. It names the caller's
    timeout, and is worded as Playwright words its own, so UNREACHABLE maps it
    to a 504."""
    return OutOfTime("Timeout %dms exceeded%s" % (how.timeout, doing and " while " + doing))


async def act_human(page, rounds=None):
    """Wander, scroll and linger like a person reading, each by a random amount, at
    the service's pace (base.at_pace)."""

    async def linger(low, high):
        await page.wait_for_timeout(round(at_pace(random.randint(low, high))))

    # A page mid-navigation cannot be acted on; reading it still works.
    with contextlib.suppress(Exception):
        width, height = await asyncio.wait_for(
            page.evaluate("[window.innerWidth, window.innerHeight]"), TITLE_S
        )
        for _ in range(rounds or random.randint(2, 4)):
            await page.mouse.move(random.uniform(0.1, 0.9) * width, random.uniform(0.15, 0.85) * height)
            await linger(150, 600)
        if rounds is None:
            for _ in range(random.randint(1, 2)):
                await page.mouse.wheel(0, random.randint(250, 900))
                await linger(400, 1200)
            await linger(500, 2000)


async def title_of(page):
    try:
        return await asyncio.wait_for(page.title(), TITLE_S)
    except Exception:  # mid-navigation the document can vanish, and a busy page never answers
        return ""


def challenged(response, title):
    status = response.status if response is not None else None
    return status in CHALLENGE_STATUS or named_wall(response, title)


def named_wall(response, title):
    """Whether the title or a response header identifies a bot wall's challenge. A phrase
    anywhere in the title is enough with a CHALLENGE_STATUS. With any other status, the
    complete title must match CHALLENGE_WHOLE."""
    if response is not None and "cf-mitigated" in response.headers:
        return True
    if response is not None and response.status in CHALLENGE_STATUS:
        return bool(CHALLENGE_TITLE.search(title or ""))
    return bool(CHALLENGE_WHOLE.fullmatch((title or "").strip()))


def finishable(response, title):
    """Whether a page that reads as blocked is one a person could get past. A 429 or a 503
    that does not say it is a challenge is a rate limit, or a site that is down."""
    return named_wall(response, title) or response is None or response.status not in (429, 503)


async def wait_out(page, doc_of, human, spare=None):
    """Wait out a challenge, then let the page settle. True when the page began as one.

    spare, when given, says how many seconds the settle may still take, and a
    settle with none is skipped. The challenge wait is not cut: a load whose
    challenge is still up at its deadline is stopped there, as a timeout.

    A challenge (a 403, 429 or 503, or a title such as "Just a moment") gets up
    to CHALLENGE_WAIT_MS to clear, the visitor moving the mouse if human. doc_of
    gives the page's latest document response, which a cleared challenge replaces.
    """
    began = challenged(doc_of(), await title_of(page))
    if began:
        deadline = time.monotonic() + CHALLENGE_WAIT_MS / 1000
        while time.monotonic() < deadline:
            await page.wait_for_timeout(random.randint(700, 1300))
            if human:
                await act_human(page, rounds=1)
            if not challenged(doc_of(), await title_of(page)):
                break
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("load", timeout=10000)
    # Pages that never go idle still have content. Playwright reads a timeout of 0 as none.
    settle = SETTLE_MS if spare is None else min(SETTLE_MS, int(spare() * 1000))
    if settle > 0:
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=settle)
    return began


async def take_download(seen, how):
    """A response the browser saved instead of showing (an attachment, a .gz): its bytes,
    from the same load, which has until its deadline to arrive."""
    doc, downloads = seen.doc, seen.downloads
    until = time.monotonic() + 5
    while not downloads and time.monotonic() < until:
        await asyncio.sleep(0.05)
    if not downloads:
        raise RuntimeError("the page started a download that never arrived")
    download = downloads[0]
    headers = await doc.all_headers() if doc is not None else {}
    if header_size(headers) > FILE_MAX_BYTES:
        await download.cancel()
        raise FileProblem(
            "the file is %s; this service reads files up to %s"
            % (megabytes(header_size(headers)), megabytes(FILE_MAX_BYTES))
        )
    path = await landed(download, seen, how)
    failure = await download.failure()
    if failure or path is None:
        raise RuntimeError("the download failed: %s" % (failure or "no file"))
    if os.path.getsize(path) > FILE_MAX_BYTES:
        raise FileProblem("the file is over %s" % megabytes(FILE_MAX_BYTES))
    with open(path, "rb") as f:
        body = f.read()
    return {
        "content": "",
        "body": body,
        "url": download.url,
        "status": doc.status if doc is not None else 200,
        "contentType": headers.get("content-type") or "",
        "blocked": False,
    }


# Seconds between looks at the size of a download in flight.
DOWNLOAD_LOOK_S = 0.2


async def landed(download, seen, how):
    """The path of a download once it has ended. One still arriving at the load's deadline is
    a timeout. Watch.limit() cancels one over FILE_MAX_BYTES, which is a FileProblem here."""
    whole_file = asyncio.ensure_future(download.path())
    # A cancelled download ends its path() with an error nobody is left to take.
    whole_file.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
    try:
        done, _ = await asyncio.wait({whole_file}, timeout=max(how.left, 0))
        if not done:
            await download.cancel()
            raise out_of_time(how, "downloading")
        if seen.too_big:
            raise FileProblem("the file is over %s" % megabytes(FILE_MAX_BYTES))
        return whole_file.result()
    finally:
        if not whole_file.done():
            whole_file.cancel()


async def unkept(download):
    """Stop a download and delete its file. A cancel does nothing to one that has already
    ended, whose file would stay until the load's context closes."""
    with contextlib.suppress(Exception):  # its page has gone, and its file with it
        await download.cancel()
        await download.delete()


class Watch:
    """What one load saw of its page's main frame: the latest document response, the
    navigations, and for the API the downloads it started."""

    def __init__(self, page, files):
        self.page = page
        self.doc = None
        self.navigations = []
        self.downloads = []
        self.shown = False  # the requested URL loaded as a page
        self.too_big = False  # the first download was cancelled for its size
        self.watching: set[asyncio.Task] = set()  # tasks that cancel or limit downloads
        page.on("response", self.on_response)
        if files:
            page.on("request", self.on_request)
            page.on("download", self.on_download)

    def current(self):
        return self.doc

    def on_response(self, response):
        # A frame that has gone cannot be the page's.
        with contextlib.suppress(Exception):
            if response.request.is_navigation_request() and response.frame == self.page.main_frame:
                self.doc = response

    def on_request(self, request):
        with contextlib.suppress(Exception):
            if request.is_navigation_request() and request.frame == self.page.main_frame:
                self.navigations.append(request.url)

    def on_download(self, download):
        """Keep only a download that can be the requested URL itself, which take_download()
        reads: the first one, before the page has loaded. Cancel the rest. Playwright writes
        every accepted download to /tmp in full, and a page can start any number."""
        self.downloads.append(download)
        mine = len(self.downloads) == 1 and not self.shown
        task = asyncio.ensure_future(self.limit(download) if mine else unkept(download))
        self.watching.add(task)
        task.add_done_callback(self.watching.discard)

    async def limit(self, download):
        """Cancel the download when its file exceeds FILE_MAX_BYTES. This starts with the
        download, because a page can start one before its load event, and the load does
        not wait for that one."""
        where = landing(download)
        ended = asyncio.ensure_future(download.path())
        ended.add_done_callback(lambda t: t.cancelled() or t.exception())
        while where and not (await asyncio.wait({ended}, timeout=DOWNLOAD_LOOK_S))[0]:
            with contextlib.suppress(OSError):  # not yet written to
                if os.path.getsize(where) > FILE_MAX_BYTES:
                    self.too_big = True
                    await unkept(download)
                    return

    def page_shown(self):
        """The requested URL loaded as a page, so its first download is the page's own."""
        self.shown = True
        for download in self.downloads[:1]:
            task = asyncio.ensure_future(unkept(download))
            self.watching.add(task)
            task.add_done_callback(self.watching.discard)


# Firefox does not commit a navigation answered with one of these, and goto() raises.
EMPTY_STATUS = {204, 205}


def empty(doc):
    """The result of a load the site answered with one of EMPTY_STATUS."""
    return {
        "content": "",
        "url": doc.url,
        "status": doc.status,
        "contentType": None,
        "blocked": False,
        "challenged": False,
        "wall": "-",
        "named": False,
        "finishable": False,
    }


async def salvage(exc, seen, url, how):
    """What a failed API load still brought: a download the page started, or a PDF
    whose bytes arrived though pdf.js held the load event at its password prompt, so
    a locked PDF is a 422 that says so, not a 504. Otherwise the failure, as LoadFailed."""
    if "Download is starting" in str(exc):
        return await take_download(seen, how)
    if seen.doc is not None and seen.doc.status in EMPTY_STATUS:
        return empty(seen.doc)
    try:
        found = await take_file(seen.doc, seen.page)
    except FileProblem:
        raise
    except Exception:  # no bytes to read; the load's own error stands
        found = None
    if found is not None:
        return found
    raise LoadFailed(exc, seen.navigations or [url]) from exc


async def outcome(page, doc, files, began=False):
    """The load's result: the rendered page, or the response's own text for JSON, plain
    text and, with files, XML and feeds. began says the page started as a challenge;
    "wall" is the vendor guess the outcome log carries. Raises FileProblem for a page
    or a response over its size limit."""
    title = await title_of(page)
    still_blocked = challenged(doc, title)
    wall = await wall_of(page, doc)
    content = None
    landed = page.url
    content_type = None
    if doc is not None:
        headers = await doc.all_headers()
        content_type = headers.get("content-type")
        lowered = (content_type or "").lower()
        if "application/json" in lowered or "text/plain" in lowered or (files and is_raw(lowered)):
            content = await raw_text(doc, headers, page)
            landed = doc.url
    if content is None:
        content = await rendered(page)
    return {
        "content": content,
        "url": landed,
        "status": doc.status if doc is not None else None,
        "contentType": content_type,
        "blocked": still_blocked,
        "challenged": began,
        "wall": wall,
        "named": named_wall(doc, title),
        "finishable": finishable(doc, title),
    }


async def load(page, url, how):
    """One page load, as how says. With how.files (the API), XML stays raw, a PDF or
    download comes back as bytes in "body", and a failure is LoadFailed, which carries
    the main frame's navigations so a refused redirect can be named.

    The navigation has what is left of the request's time, less SALVAGE_S. The
    settle, the visitor's wandering and waitFor are cut to how.spare, so a page
    that loaded is read while there is time to return it. A challenge wait is
    not cut: render() stops the load at the deadline, so a challenge still up
    then is a timeout and never a wall."""
    seen = Watch(page, how.files)
    try:
        # Playwright reads a timeout of 0 as none.
        left = how.left
        first = await page.goto(
            url, wait_until="load", timeout=max(1, (left - min(SALVAGE_S, left / 4)) * 1000)
        )
    except Exception as exc:
        if isinstance(exc, PlaywrightTimeout):
            # Playwright names what was left of the timeout. The caller is told its own.
            exc = out_of_time(how)
        if not how.files:
            raise exc from None
        return await salvage(exc, seen, url, how)
    if seen.doc is None:
        seen.doc = first
    seen.page_shown()
    if how.files:
        found = await take_file(seen.doc, page)
        if found is not None:
            return found
    began = await wait_out(page, seen.current, how.humanlike, lambda: how.spare)
    if how.humanlike and how.spare > 0:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(act_human(page), how.spare)
    waited = min(how.wait_after_load, int(how.spare * 1000))
    if waited > 0:
        await page.wait_for_timeout(waited)
    return await outcome(page, seen.doc, how.files, began)


async def seed_cookies(context, url, header):
    domain = registrable_domain(url)
    try:
        ipaddress.ip_address(domain)
        scope = domain  # the browser takes no domain cookie for an address
    except ValueError:
        scope = "." + domain
    secure = urlsplit(url).scheme == "https"  # a login sent over TLS never leaves it
    cookies = []
    for pair in header.split(";"):
        name, sep, value = pair.strip().partition("=")
        if sep and name.strip():
            cookies.append(
                {
                    "name": name.strip(),
                    "value": value.strip(),
                    "domain": scope,
                    "path": "/",
                    "secure": secure,
                }
            )
    if cookies and not is_suffix(domain):  # one for .github.io would go to every site under it
        try:
            await context.add_cookies(cookies)
        except Exception as exc:
            # The browser's words can quote a cookie, so only the kind of error is logged.
            log.warning("could not seed cookies: %s", type(exc).__name__)


def hard_limit(how):
    """Seconds until render() stops a load: what is left of its request's time.

    Every wait the load makes comes out of it: the navigation, a download, a
    challenge, the settle, the visitor's wandering, waitFor, the reads and a
    screenshot. Nothing is added for any of them, so the caller has its answer
    by its timeout.
    """
    return how.left


# The loads under way, each a task of its own: see render().
LOADS: set[asyncio.Task] = set()


def reaped(task):
    """A load's task is done: forget it, and take its error, which a stopped load has
    nobody left to give to."""
    LOADS.discard(task)
    if not task.cancelled():
        task.exception()


def timed_out(exc):
    """Whether a load failed because its time ran out, the browser's own waits included."""
    late = (OutOfTime, PlaywrightTimeout)
    return isinstance(exc, late) or isinstance(exc.__cause__, late)


async def slotted(browser, url, how):
    """visit(), then the load's count and its page slot given back. The holder is told
    how the load ended first, but for one that was stopped: render() stops a load
    at its deadline and says so itself, and any other stop says nothing of the
    browser."""
    began = time.monotonic()
    try:
        result = await visit(browser, url, how)
        holder.load_answered()
        return result
    except Exception as exc:
        if timed_out(exc):
            holder.load_timed_out(registrable_domain(url), time.monotonic() - began)
        else:
            holder.load_answered()
        raise
    finally:
        holder.end()
        pages.release()


async def visit(browser, url, how):
    """render()'s load, in a context of its own that is closed whatever happens."""
    context = page = None
    try:
        state = how.jar if how.jar and os.path.exists(how.jar) else None
        extra_options = {}
        if how.proxy:
            extra_options["proxy"] = {"server": "socks5://127.0.0.1:%d" % how.proxy}
        context = await make_context(
            browser,
            ignore_https_errors=how.skip_tls,
            service_workers="block",
            storage_state=state,
            **extra_options,
        )
        lowered = {k.lower(): v for k, v in how.headers.items()}
        if lowered.get("cookie"):
            await seed_cookies(context, url, lowered["cookie"])
        page = await context.new_page()
        # The one header sent as the caller wrote it. It is the browser's own, so it
        # rides on every request the page makes, as a browser's does.
        extra = {k: v for k, v in how.headers.items() if k.lower() == "accept-language"}
        if extra:
            await page.set_extra_http_headers(extra)
        result = await load(page, url, how)
        if how.jar:
            if not result["blocked"]:
                # In a thread: a jar can be large, and writing it must not hold the loop.
                state = site_state(await context.storage_state(), url, result["url"])
                await asyncio.to_thread(write_site_jar, how.jar, state)
            elif how.judge and os.path.exists(how.jar):
                os.remove(how.jar)
        await add_shot(page, result, how.shot)
        return result
    finally:
        await to_the_end(shut(page, context, url))


async def shut(page, context, url):
    """Close a load's page and its context, within CLOSE_S for the two."""

    async def both():
        for closable in (page, context):
            if closable is not None:
                try:
                    await closable.close()
                except Exception as exc:  # a dead browser has nothing left to close
                    log.debug("closing a page of %s: %s", registrable_domain(url), urls.bare(str(exc)))

    try:
        await asyncio.wait_for(both(), CLOSE_S)
    except TimeoutError:
        # What will not close stays in the browser, so the browser goes
        # as soon as nothing else is using it.
        holder.spoiled = True
        log.warning("a page of %s would not close", registrable_domain(url))


async def to_the_end(work):
    """Run work to its end, however often this task is cancelled meanwhile, and only
    then pass the cancellation on. A load is stopped by cancelling it, and a
    stop that lands while its page is closing must not leave the page open."""
    task = asyncio.ensure_future(work)
    stopped = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            stopped = exc
    if stopped is not None:
        raise stopped
    return task.result()


async def render(url, how, deadline=None, begun=None):
    """One page load in its own context, within the browser-wide page limit.

    With a deadline (a monotonic time), a load that cannot have a page slot by
    then is refused as busy, so it never waits without bound holding its site's
    turn. A load that gets no browser in its time, or whose launch fails, raises
    NoBrowser, in the words of its timeout or of the launch's failure.

    With a jar, the context starts from the site's saved cookies and storage and
    saves them back afterwards. A blocked page saves nothing, and discards the
    jar unless how.judge is false.

    The load is stopped at hard_limit(how), its request's deadline, whatever
    the page is doing, so no page can keep its caller past its timeout or,
    through the caller, its site's lock. The stop is worded as a navigation
    timeout and answered the same way.

    The load runs in a task of its own, which holds the page slot. A stopped
    load's caller is answered at once, and the task closes the page behind it,
    within CLOSE_S, before it gives the slot back.

    begun is called when that task is created. If render() ends before then, no
    request has reached the site.
    """
    if deadline is not None:
        waited = max(0.1, deadline - time.monotonic())
        try:
            await asyncio.wait_for(pages.acquire(), waited)
        except TimeoutError:
            raise Refused(
                "every one of the %d page slots has been busy for longer than %ds"
                % (MAX_PAGES, round(waited)),
                "busy",
            ) from None
    else:
        await pages.acquire()
    try:
        if how.deadline is None:
            how = replace(how, deadline=time.monotonic() + how.timeout / 1000)
        # holder.begin() checks the browser's age and counts this load as open
        # in one step, so a recycle never closes the browser under a load. A
        # relaunch it waits for goes on without it once its time is up.
        try:
            browser = await asyncio.wait_for(holder.begin(), max(how.left, 0.001))
        except TimeoutError:
            raise NoBrowser(str(out_of_time(how, "waiting for the browser"))) from None
        except Exception as exc:
            raise NoBrowser(str(exc)) from exc
    except BaseException:
        pages.release()
        raise
    # From here the count and the slot are the task's to give back.
    began = time.monotonic()
    if begun is not None:
        begun()
    task = asyncio.create_task(slotted(browser, url, how))
    LOADS.add(task)
    task.add_done_callback(reaped)
    try:
        done, _ = await asyncio.wait({task}, timeout=hard_limit(how))
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        holder.load_timed_out(registrable_domain(url), time.monotonic() - began)
        task.cancel()
        log.warning("load of %s stopped at its timeout of %dms", registrable_domain(url), how.timeout)
        raise out_of_time(how, "loading: the load was stopped")
    return task.result()
