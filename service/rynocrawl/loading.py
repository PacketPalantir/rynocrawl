"""One page load and its outcome: input like a person's, waiting out a challenge,
taking a PDF or a download, and rendering a scrape.
"""

import asyncio
import contextlib
import os
import random
import re
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as PlaywrightTimeout

from . import urls
from .base import log, megabytes, registrable_domain, whole, write_json
from .browser import CLOSE_S, MAX_PAGES, holder, pages
from .pacing import Refused
from .visible import TooLarge, page_html
from .psl import is_suffix


CHALLENGE_WAIT_MS = whole("CHALLENGE_WAIT_MS", 15000, 0, 3_600_000)


# 0 skips the wait for the network to go quiet.
SETTLE_MS = whole("SETTLE_MS", 3000, 0, 3_600_000)


# The largest file (a PDF, a gzipped sitemap, a JSON or text response) the API
# reads from a load.
FILE_MAX_BYTES = whole("FILE_MAX_BYTES", 20 * 1024 * 1024, 0, 2**40)


# The largest rendered page, as HTML, a load hands on.
PAGE_MAX_BYTES = whole("PAGE_MAX_BYTES", 10 * 1024 * 1024, 0, 2**40)


# Seconds one question to a page may take: its title, its HTML, a response's
# body. A page whose script never yields answers none of them.
TITLE_S = 5
READ_S = 15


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


# The tallest full-page screenshot, in pixels. A taller page is cut at it.
# Firefox takes none taller than 32767.
SCREENSHOT_MAX_HEIGHT = whole("SCREENSHOT_MAX_HEIGHT", 16000, 1, 32767)


# The largest screenshot a scrape returns, as JPEG. A larger one is left out.
SCREENSHOT_MAX_BYTES = whole("SCREENSHOT_MAX_BYTES", 10 * 1024 * 1024, 1, 2**40)


# Seconds a screenshot may take. A load asked for one may run this much past its
# hard limit, and GET / reports it as shotS.
SHOT_S = 20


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


# The browser never reached the site, so a plain request from the same address
# would not either: Playwright's own timeout, or a Necko network error.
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
    is the end of the crawl the load is part of, which came first. jar is the
    site's cookie file, kept across loads;
    proxy the port of the Guard the load goes through. files is the API's: XML
    stays raw, a PDF or a download comes back as bytes. The visitor wanders and
    scrolls when human is true, by default when there is a jar. judge false is
    for a load whose block says nothing of the site: it leaves the jar alone.
    shot is the screenshot a scrape asked for, taken once the page is read.
    """

    headers: dict[str, str] = field(default_factory=dict)
    skip_tls: bool = False
    timeout: int = 30000
    deadline: float | None = None
    capped: bool = False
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
    return RuntimeError("Timeout %dms exceeded%s" % (how.timeout, doing and " while " + doing))


async def act_human(page, rounds=None):
    """Wander, scroll and linger like a person reading, each by a random amount."""
    # A page mid-navigation cannot be acted on; reading it still works.
    with contextlib.suppress(Exception):
        width, height = await asyncio.wait_for(
            page.evaluate("[window.innerWidth, window.innerHeight]"), TITLE_S
        )
        for _ in range(rounds or random.randint(2, 4)):
            await page.mouse.move(random.uniform(0.1, 0.9) * width, random.uniform(0.15, 0.85) * height)
            await page.wait_for_timeout(random.randint(150, 600))
        if rounds is None:
            for _ in range(random.randint(1, 2)):
                await page.mouse.wheel(0, random.randint(250, 900))
                await page.wait_for_timeout(random.randint(400, 1200))
            await page.wait_for_timeout(random.randint(500, 2000))


async def title_of(page):
    try:
        return await asyncio.wait_for(page.title(), TITLE_S)
    except Exception:  # mid-navigation the document can vanish, and a busy page never answers
        return ""


async def within(reading, what):
    """What reading returns, given READ_S to return it."""
    try:
        return await asyncio.wait_for(reading, READ_S)
    except TimeoutError:
        # Worded as Playwright words its own, so UNREACHABLE maps it to a 504.
        raise RuntimeError("Timeout %dms exceeded while reading %s" % (READ_S * 1000, what)) from None


def challenged(response, title):
    status = response.status if response is not None else None
    return status in CHALLENGE_STATUS or bool(CHALLENGE_TITLE.search(title or ""))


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


# Signs that a bot-wall vendor fronts a page: (vendor, response headers, cookie
# name prefixes, frame hosts). Names only, never a value. What the outcome log
# calls the wall is a guess from these, and nothing acts on it.
WALL_SIGNS = (
    ("cloudflare", ("cf-ray", "cf-mitigated"), ("__cf_bm", "cf_clearance"), ("challenges.cloudflare.com",)),
    ("akamai", (), ("_abck", "bm_sz", "ak_bmsc"), ()),
    ("datadome", ("x-datadome",), ("datadome",), ("captcha-delivery.com",)),
    ("human", (), ("_px",), ("px-cloud.net", "px-cdn.net", "perimeterx.net")),
    ("imperva", ("x-iinfo",), ("incap_ses_", "visid_incap_"), ()),
    ("kasada", ("x-kpsdk-ct",), (), ()),
    ("aws-waf", ("x-amzn-waf-action",), ("aws-waf-token",), ()),
)


def on_host(host, suffix):
    return host == suffix or host.endswith("." + suffix)


async def wall_of(page, doc):
    """The vendors whose signs the page carries, joined with "+", or "-" for none."""
    try:
        headers = set((await doc.all_headers()).keys()) if doc is not None else set()
        cookies = [c["name"] for c in await page.context.cookies([page.url])]
        frames = [(urlsplit(f.url).hostname or "").lower() for f in page.frames]
    except Exception:  # a page that closed or navigated away leaves no signs to read
        return "-"
    found = [
        vendor
        for vendor, names, prefixes, hosts in WALL_SIGNS
        if headers & set(names)
        or any(c.startswith(p) for c in cookies for p in prefixes)
        or any(on_host(f, h) for f in frames for h in hosts)
    ]
    return "+".join(found) or "-"


def judged(result):
    """passed, cleared or walled, from a loaded page's result."""
    if result.get("blocked"):
        return "walled"
    return "cleared" if result.get("challenged") else "passed"


def failed_as(text):
    """timeout or error, for a load that raised text."""
    return "timeout" if "imeout" in text or "TIMEOUT" in text else "error"


def token(text):
    """text as one logfmt-safe word: "10.0.0.5 (mcp) unattended" becomes 10.0.0.5/mcp/unattended,
    and "10.0.0.5 (-)", a body that named no origin, 10.0.0.5."""
    words = (re.sub(r"[^\w.@:+-]", "", w) for w in str(text or "").split())
    return "/".join(w for w in words if w and w != "-")[:100] or "-"


def log_outcome(site, via, caller, ms, seen):
    """One line per page load, for counting outcomes by site in Loki.

    seen is a loaded page's result, with "blocked", "challenged", "status" and
    "wall", which judged() makes passed, cleared (a challenge that cleared
    within the wait) or walled (still a challenge after it). For a load that
    reached no page it is the word: a refusal's kind, such as cooling (refused
    while the site is left alone after a block), timeout, error, or cancelled
    (stopped from outside: its caller hung up, or its crawl or map ran out of
    time). The line carries the registrable domain only: no path, query or
    page text.
    """
    if isinstance(seen, str):
        result, status, wall = seen, None, "-"
    else:
        result, status, wall = judged(seen), seen.get("status"), seen.get("wall")
    log.info(
        "outcome site=%s result=%s wall=%s status=%s via=%s caller=%s ms=%d",
        token(site),
        result,
        wall or "-",
        "-" if status is None else status,
        via,
        token(caller),
        ms,
    )


class FileProblem(Exception):
    """A file the API cannot read: too large, encrypted, broken, or not a PDF. Answered 422."""


def header_size(headers):
    try:
        return int(headers.get("content-length") or 0)
    except ValueError:
        return 0


async def wire_size(doc):
    """The bytes of a response's body as they crossed the network, by the browser's
    count, or 0 when it cannot say. A response with no Content-Length has no
    other size before it is read.

    A compressed body is counted compressed. Playwright hands a body over whole
    and unpacked, with no way to read part of one, so a compressed body is
    measured only once it is in memory. What bounds that is the Guard's
    LOAD_MAX_BYTES on the connection and the container's memory."""
    try:
        sizes = await asyncio.wait_for(doc.request.sizes(), TITLE_S)
        return int(sizes.get("responseBodySize") or 0)
    except Exception:  # a response that never finished has no count
        return 0


async def take_file(doc):
    """A PDF the browser showed in its viewer: the main response's own bytes, so no second request."""
    if doc is None:
        return None
    headers = await doc.all_headers()
    ctype = headers.get("content-type") or ""
    if "application/pdf" not in ctype.lower():
        return None
    size = header_size(headers) or await wire_size(doc)
    if size > FILE_MAX_BYTES:
        raise FileProblem(
            "the PDF is %s; this service reads files up to %s" % (megabytes(size), megabytes(FILE_MAX_BYTES))
        )
    body = await within(doc.body(), "the PDF")
    if len(body) > FILE_MAX_BYTES:
        raise FileProblem("the PDF is over %s" % megabytes(FILE_MAX_BYTES))
    return {
        "content": "",
        "body": body,
        "url": doc.url,
        "status": doc.status,
        "contentType": ctype,
        "blocked": False,
    }


async def take_download(doc, downloads, how):
    """A response the browser saved instead of showing (an attachment, a .gz): its bytes,
    from the same load, which has until its deadline to arrive."""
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
    path = await landed(download, how)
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


def landing(download):
    """The file the browser is writing a download to, or None when it does not say.

    Playwright gives a download's path once it has ended. The artifact beneath
    it carries the path from the start, which is the one way to see the file
    grow. It is not part of Playwright's API, so a release may move it."""
    try:
        return download._impl_obj._artifact.absolute_path or None
    except AttributeError:
        return None


async def landed(download, how):
    """The path of a download once it has ended, watched while it arrives: one that
    grows past FILE_MAX_BYTES is cancelled there, and one still arriving at the
    load's deadline is a timeout."""
    whole_file = asyncio.ensure_future(download.path())
    # A cancelled download ends its path() with an error nobody is left to take.
    whole_file.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
    where = landing(download)
    try:
        while True:
            done, _ = await asyncio.wait({whole_file}, timeout=DOWNLOAD_LOOK_S)
            if done:
                return whole_file.result()
            if how.left <= 0:
                await download.cancel()
                raise out_of_time(how, "downloading")
            try:
                size = os.path.getsize(where) if where else 0
            except OSError:  # not yet written to
                size = 0
            if size > FILE_MAX_BYTES:
                await download.cancel()
                raise FileProblem("the file is over %s" % megabytes(FILE_MAX_BYTES))
    finally:
        if not whole_file.done():
            whole_file.cancel()


class Watch:
    """What one load saw of its page's main frame: the latest document response, the
    navigations, and for the API the downloads it started."""

    def __init__(self, page, files):
        self.page = page
        self.doc = None
        self.navigations = []
        self.downloads = []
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
        self.downloads.append(download)


async def salvage(exc, seen, url, how):
    """What a failed API load still brought: a download the page started, or a PDF
    whose bytes arrived though pdf.js held the load event at its password prompt, so
    a locked PDF is a 422 that says so, not a 504. Otherwise the failure, as LoadFailed."""
    if "Download is starting" in str(exc):
        return await take_download(seen.doc, seen.downloads, how)
    try:
        found = await take_file(seen.doc)
    except FileProblem:
        raise
    except Exception:  # no bytes to read; the load's own error stands
        found = None
    if found is not None:
        return found
    raise LoadFailed(exc, seen.navigations or [url]) from exc


async def raw_text(doc, headers):
    """A JSON or text response's own text, within FILE_MAX_BYTES."""
    over = "the response is %s; this service reads text up to " + megabytes(FILE_MAX_BYTES)
    size = header_size(headers) or await wire_size(doc)
    if size > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(size))
    body = await within(doc.body(), "the response")
    if len(body) > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(len(body)))
    return body.decode("utf-8", "replace")


async def rendered(page):
    """The page's HTML, within PAGE_MAX_BYTES. The page says how large its HTML is
    before any of it is read, and one over the limit is refused unread."""
    over = "the page is %s of HTML; this service reads pages up to " + megabytes(PAGE_MAX_BYTES)
    try:
        content = await within(page_html(page, PAGE_MAX_BYTES), "the page")
    except TooLarge as exc:
        raise FileProblem(over % megabytes(exc.size)) from None
    # What did cross is measured here as well.
    # A character is at most four bytes, so most pages are never encoded to be measured.
    size = len(content)
    if size <= PAGE_MAX_BYTES < size * 4:
        size = len(content.encode("utf-8", "replace"))
    if size > PAGE_MAX_BYTES:
        raise FileProblem(over % megabytes(size))
    return content


async def outcome(page, doc, files, began=False):
    """The load's result: the rendered page, or the response's own text for JSON, plain
    text and, with files, XML and feeds. began says the page started as a challenge;
    "wall" is the vendor guess the outcome log carries. Raises FileProblem for a page
    or a response over its size limit."""
    still_blocked = challenged(doc, await title_of(page))
    wall = await wall_of(page, doc)
    content = None
    landed = page.url
    content_type = None
    if doc is not None:
        headers = await doc.all_headers()
        content_type = headers.get("content-type")
        lowered = (content_type or "").lower()
        if "application/json" in lowered or "text/plain" in lowered or (files and is_raw(lowered)):
            content = await raw_text(doc, headers)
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
    }


def pixels(v, fallback):
    """v, a size the page reported, as whole pixels when it is a number of at least 1,
    else fallback."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 1:
        return int(min(v, 10**7))
    return fallback


PAGE_HEIGHT = (
    "Math.max(document.documentElement ? document.documentElement.scrollHeight : 0,"
    " document.body ? document.body.scrollHeight : 0)"
)


async def take_shot(page, shot, notes):
    """photograph()'s JPEG, each change to what was asked for added to notes."""
    if shot.viewport:
        window = page.viewport_size or {}
        here = (pixels(window.get("width"), 1280), pixels(window.get("height"), 720))
        screen = await page.evaluate("[screen.width, screen.height]")
        if not isinstance(screen, list) or len(screen) != 2:
            screen = here  # a screen it cannot read is taken to be the window
        fit = tuple(
            min(asked, pixels(seen, now))
            for asked, seen, now in zip(shot.viewport, screen, here, strict=True)
        )
        if fit != shot.viewport:
            notes.append(
                "the screenshot is %dx%d: the viewport asked for, %dx%d, is larger than the "
                "browser's screen" % (*fit, *shot.viewport)
            )
        await page.set_viewport_size({"width": fit[0], "height": fit[1]})
    await page.evaluate("window.scrollTo({top: 0, left: 0, behavior: 'instant'})")
    clip = None
    if shot.full_page:
        width = pixels((page.viewport_size or {}).get("width"), 1280)
        tall = pixels(await page.evaluate(PAGE_HEIGHT), 1)
        height = min(tall, SCREENSHOT_MAX_HEIGHT)
        if tall > height:
            notes.append(
                "the full-page screenshot was cut at %d of the page's %d pixels, this service's limit"
                % (height, tall)
            )
        clip = {"x": 0, "y": 0, "width": width, "height": height}
    return await page.screenshot(
        type="jpeg", quality=shot.quality, full_page=shot.full_page, clip=clip, timeout=SHOT_S * 1000
    )


async def photograph(page, shot):
    """(A JPEG of the loaded page as shot asks, or None; what the caller is told of it).

    Called once the page has been read and its jar saved, so a resize the page's
    scripts can see changes neither. A viewport larger than the identity's
    screen is shrunk to the screen: a window larger than its screen is a sign of
    automation, and a site could report it against the shared identity. A full
    page is cut at the window's width and at SCREENSHOT_MAX_HEIGHT.
    """
    notes: list[str] = []
    try:
        data = await asyncio.wait_for(take_shot(page, shot, notes), SHOT_S)
    except TimeoutError:
        log.info("screenshot took longer than %ds", SHOT_S)
        return None, notes + ["no screenshot: the browser took longer than %d s" % SHOT_S]
    except Exception as exc:  # a page that closed or navigated away has nothing to show
        log.info("screenshot failed: %s", type(exc).__name__)
        return None, notes + ["no screenshot: the browser could not take one"]
    if len(data) > SCREENSHOT_MAX_BYTES:
        return None, notes + [
            "no screenshot: it was %s as JPEG, and this service returns up to %s"
            % (megabytes(len(data)), megabytes(SCREENSHOT_MAX_BYTES))
        ]
    return data, notes


async def add_shot(page, result, shot):
    """Put in result the screenshot shot asks for, when it asks for one, as
    "screenshot", and what the caller is told of it as "shotNotes". A file has none."""
    if shot is None:
        return
    if result.get("body") is not None:
        result["shotNotes"] = ["no screenshot: the response was a file"]
        return
    result["screenshot"], result["shotNotes"] = await photograph(page, shot)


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
    if how.files:
        found = await take_file(seen.doc)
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
    cookies = []
    for pair in header.split(";"):
        name, sep, value = pair.strip().partition("=")
        if sep and name.strip():
            cookies.append(
                {"name": name.strip(), "value": value.strip(), "domain": "." + domain, "path": "/"}
            )
    if cookies and not is_suffix(domain):  # one for .github.io would go to every site under it
        try:
            await context.add_cookies(cookies)
        except Exception as exc:
            log.warning("could not seed cookies: %s", urls.bare(str(exc)))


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


async def slotted(browser, url, how):
    """visit(), then the load's count and its page slot given back."""
    try:
        return await visit(browser, url, how)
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
        context = await browser.new_context(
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
                await asyncio.to_thread(write_json, how.jar, await context.storage_state())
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


async def render(url, how, deadline=None):
    """One page load in its own context, within the browser-wide page limit.

    With a deadline (a monotonic time), a load that cannot have a page slot by
    then is refused as busy, so it never waits without bound holding its site's
    turn.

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
            raise out_of_time(how, "waiting for the browser") from None
    except BaseException:
        pages.release()
        raise
    # From here the count and the slot are the task's to give back.
    task = asyncio.create_task(slotted(browser, url, how))
    LOADS.add(task)
    task.add_done_callback(reaped)
    try:
        done, _ = await asyncio.wait({task}, timeout=hard_limit(how))
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        task.cancel()
        log.warning("load of %s stopped at its timeout of %dms", registrable_domain(url), how.timeout)
        raise out_of_time(how, "loading: the load was stopped")
    return task.result()


def is_raw(ctype):
    """A response passed through as text: JSON, plain text, XML and feeds, not XHTML."""
    lowered = (ctype or "").lower()
    return "xhtml" not in lowered and any(
        t in lowered
        for t in ("application/json", "text/plain", "application/xml", "text/xml", "+xml", "+json")
    )
