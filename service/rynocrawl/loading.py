"""One page load and its outcome: input like a person's, waiting out a challenge,
taking a PDF or a download, and rendering a scrape.
"""

import asyncio
import contextlib
import os
import random
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .base import log, megabytes, registrable_domain, whole, write_json
from .browser import MAX_PAGES, holder, pages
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


# Seconds to close a page or its context before the browser is given up on.
CLOSE_S = 10


# Seconds a load may take beyond the waits it was asked for, before render()
# stops it: see hard_limit().
HARD_MARGIN_S = 45


# The tallest full-page screenshot, in pixels. A taller page is cut at it.
# Firefox takes none taller than 32767.
SCREENSHOT_MAX_HEIGHT = whole("SCREENSHOT_MAX_HEIGHT", 16000, 1, 32767)


# The largest screenshot a scrape returns, as JPEG. A larger one is left out.
SCREENSHOT_MAX_BYTES = whole("SCREENSHOT_MAX_BYTES", 10 * 1024 * 1024, 1, 2**40)


# Seconds a screenshot may take. A load asked for one may run this much past its
# hard limit, and GET / reports it as shotS.
SHOT_S = 20


# What every load may take besides its navigation steps and its waitFor: the
# challenge wait, wait_out()'s 10 s for a cleared challenge to finish loading,
# the settle, and HARD_MARGIN_S. GET / reports it, so a client can work out how
# long a load may take.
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

    Times are in milliseconds. jar is the site's cookie file, kept across loads;
    proxy the port of the Guard the load goes through. files is the API's: XML
    stays raw, a PDF or a download comes back as bytes. The visitor wanders and
    scrolls when human is true, by default when there is a jar. judge false is
    for a load whose block says nothing of the site: it leaves the jar alone.
    shot is the screenshot a scrape asked for, taken once the page is read.
    """

    headers: dict[str, str] = field(default_factory=dict)
    skip_tls: bool = False
    timeout: int = 30000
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


async def wait_out(page, doc_of, human):
    """Wait out a challenge, then let the page settle. True when the page began as one.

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
    if SETTLE_MS > 0:
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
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
    reached no page it is the word: cooling (refused while the site is left
    alone after a block), timeout or error. The line carries the registrable
    domain only: no path, query or page text.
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


async def take_file(doc):
    """A PDF the browser showed in its viewer: the main response's own bytes, so no second request."""
    if doc is None:
        return None
    headers = await doc.all_headers()
    ctype = headers.get("content-type") or ""
    if "application/pdf" not in ctype.lower():
        return None
    if header_size(headers) > FILE_MAX_BYTES:
        raise FileProblem(
            "the PDF is %s; this service reads files up to %s"
            % (megabytes(header_size(headers)), megabytes(FILE_MAX_BYTES))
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


async def take_download(doc, downloads, timeout):
    """A response the browser saved instead of showing (an attachment, a .gz): its bytes,
    from the same load."""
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
    try:
        path = await asyncio.wait_for(download.path(), timeout / 1000)
    except TimeoutError:
        await download.cancel()
        # Worded as Playwright words its own, so UNREACHABLE maps it to a 504.
        raise RuntimeError("Timeout %dms exceeded while downloading" % timeout) from None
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


async def salvage(exc, seen, url, timeout):
    """What a failed API load still brought: a download the page started, or a PDF
    whose bytes arrived though pdf.js held the load event at its password prompt, so
    a locked PDF is a 422 that says so, not a 504. Otherwise the failure, as LoadFailed."""
    if "Download is starting" in str(exc):
        return await take_download(seen.doc, seen.downloads, timeout)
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
    if header_size(headers) > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(header_size(headers)))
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
    the main frame's navigations so a refused redirect can be named."""
    seen = Watch(page, how.files)
    try:
        first = await page.goto(url, wait_until="load", timeout=how.timeout)
    except Exception as exc:
        if not how.files:
            raise
        return await salvage(exc, seen, url, how.timeout)
    if seen.doc is None:
        seen.doc = first
    if how.files:
        found = await take_file(seen.doc)
        if found is not None:
            return found
    began = await wait_out(page, seen.current, how.humanlike)
    if how.humanlike:
        await act_human(page)
    if how.wait_after_load > 0:
        await page.wait_for_timeout(how.wait_after_load)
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
            log.warning("could not seed cookies: %s", exc)


def hard_limit(how):
    """Seconds one load may hold its page slot: every wait how allows, one after
    another, HARD_MARGIN_S for the visitor's wandering and the reads between them,
    and SHOT_S for a screenshot when one is asked for.

    HOOK, for after 2026-12-26: how.timeout becomes the deadline of
    the whole request, and this becomes what is left of it. Until then timeout
    bounds each navigation step alone (the load, a download), and this is the one bound on their sum.
    """
    steps = 1 + bool(how.files)
    shot = SHOT_S if how.shot is not None else 0
    return (how.timeout * steps + how.wait_after_load) / 1000 + LOAD_BASE_S + shot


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
        for closable in (page, context):
            if closable is not None:
                try:
                    await asyncio.wait_for(closable.close(), CLOSE_S)
                except TimeoutError:
                    # What will not close stays in the browser, so the browser goes
                    # as soon as nothing else is using it.
                    holder.spoiled = True
                    log.warning("a page of %s would not close", registrable_domain(url))
                except Exception as exc:  # a dead browser has nothing left to close
                    log.debug("closing a page of %s: %s", registrable_domain(url), exc)


async def render(url, how, deadline=None):
    """One page load in its own context, within the browser-wide page limit.

    With a deadline (a monotonic time), a load that cannot have a page slot by
    then is refused as busy, so it never waits without bound holding its site's
    turn.

    With a jar, the context starts from the site's saved cookies and storage and
    saves them back afterwards. A blocked page saves nothing, and discards the
    jar unless how.judge is false.

    The load is stopped at hard_limit(how) whatever the page is doing, so no
    page can keep a page slot or, through the caller, its site's lock. The stop
    is worded as a navigation timeout and answered the same way.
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
        # holder.begin() checks the browser's age and counts this load as open
        # in one step, so a recycle never closes the browser under a load.
        browser = await holder.begin()
        limit = hard_limit(how)
        try:
            return await asyncio.wait_for(visit(browser, url, how), limit)
        except TimeoutError:
            log.warning("load of %s stopped after %ds", registrable_domain(url), limit)
            raise RuntimeError("Timeout %dms exceeded: the load was stopped" % (limit * 1000)) from None
        finally:
            holder.end()
    finally:
        pages.release()


def is_raw(ctype):
    """A response passed through as text: JSON, plain text, XML and feeds, not XHTML."""
    lowered = (ctype or "").lower()
    return "xhtml" not in lowered and any(
        t in lowered
        for t in ("application/json", "text/plain", "application/xml", "text/xml", "+xml", "+json")
    )
