"""One browser session: its own context in the shared browser, behind its own
Guard, driven one step at a time.
"""

import asyncio
import contextlib
import secrets
import os
import random
import re
import time
from urllib.parse import quote, quote_plus, urlsplit

from .base import ApiError, DATA_DIR, first_line, log, registrable_domain
from .browser import holder, jar_path
from .pacing import BLOCK_COOLDOWN_S, MAX_QUEUE_MS, Cooling, Refused, pacer, site_gap
from .loading import challenged, failed_as, log_outcome, title_of, wait_out, wall_of
from .guard import Guard, literal_refusal


SESSION_MAX_TABS = int(os.environ.get("SESSION_MAX_TABS", "4"))


NAV_TIMEOUT_MS = int(os.environ.get("SESSION_NAV_TIMEOUT_MS", "30000"))


ACTION_TIMEOUT_MS = 10000


REF = re.compile(r"[A-Za-z0-9_-]{1,24}")


READ_METHODS = ("GET", "HEAD", "OPTIONS")


# What a screenshot could show: every frame's text, and the value of every
# field that is not a password field. Read in the page, compared here, so the
# secrets themselves are never handed to a page or a frame.
SHOWN_JS = """() => {
  const out = [document.body ? document.body.innerText : ""];
  for (const e of document.querySelectorAll("input, textarea"))
    if (e.type !== "password" && e.type !== "hidden") out.push(e.value);
  return out.join("\\n");
}"""


# What a browse-only session may still send something other than a GET to: a bot
# wall's challenge answer, which acts on no site. host matches the host and its
# subdomains, * any host; /path is a prefix. Others (Akamai posts to an
# obfuscated first-party path) are added as a browse session is found stuck.
CHALLENGE_POSTS = (
    "*/cdn-cgi/challenge-platform/",  # Cloudflare, under any site it fronts
    "challenges.cloudflare.com",  # Turnstile
    "captcha-delivery.com",
    "datadome.co",
    "hcaptcha.com",
    "recaptcha.net",
    "www.google.com/recaptcha/",
    "px-cloud.net",
    "perimeterx.net",
)


def challenge_post(url):
    """Whether a request to url is a bot wall's challenge answer, which a browse session may send."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    path = parts.path or "/"
    for rule in CHALLENGE_POSTS:
        where, _, prefix = rule.partition("/")
        if where not in ("*", host) and not host.endswith("." + where):
            continue
        if path.startswith("/" + prefix):
            return True
    return False


def account_path(caller, account):
    return os.path.join(DATA_DIR, "accounts", caller, account + ".json")


class Session:
    """One caller's browser context, its tabs, its Guard and what happened since the last reply."""

    def __init__(self, caller, mode, account):
        self.id = secrets.token_urlsafe(12)
        self.caller = caller
        self.mode = mode
        self.account = account
        self.opened = self.used = time.monotonic()
        self.context = None
        self.tabs = []
        self.current = None
        self.docs = {}
        self.guard = Guard(self.on_guard_refusal)
        self.lock = asyncio.Lock()
        self.notes = []
        self.requested = 0  # main-frame navigation requests seen
        self.answered = 0  # main-frame document responses, redirects included
        self.answered_at = 0.0
        self.commits = 0  # main-frame commits
        self.stopped = 0  # requests aborted or refused
        self.failed = 0  # main-frame navigations that failed on the network
        self.waiting = 0  # navigations held by the Pacer right now
        self.last_commit = None
        self.let_through = 0.0  # when the Pacer last let a main-frame navigation go
        self.closed = False
        self.secrets = []  # values type_secret typed; memory only, gone at close
        self.masks = []  # those values and their URL-encoded forms, longest first

    def hide(self, value):
        """Mask value in everything this session sends back from now on."""
        if value in self.secrets:
            return
        self.secrets.append(value)
        forms = {value, quote(value, safe=""), quote_plus(value)}
        self.masks = sorted(set(self.masks) | forms, key=len, reverse=True)

    def scrub(self, text):
        if not self.masks or not isinstance(text, str):
            return text
        for form in self.masks:
            text = text.replace(form, "[secret]")
        return text

    async def shows_secret(self, page):
        """Whether a secret typed in this session can be seen on page, in any frame."""
        if not self.secrets:
            return False
        for frame in page.frames:
            if frame.is_detached():
                continue
            try:
                shown = await frame.evaluate(SHOWN_JS)
            except Exception:  # a frame that cannot be read might show it
                return True
            if any(value in (shown or "") for value in self.secrets):
                return True
        return False

    # -- events, all synchronous except routing -------------------------------

    def refuse(self, why, counts=True):
        # A refusal that counts tells an action its navigation was stopped. A
        # script's request does not count: pages send beacons all the time, and
        # each would read as the action having moved.
        if counts:
            self.stopped += 1
        note = "refused: " + why
        if note not in self.notes:
            self.notes.append(note)
        log.info("session %s refused: %s", self.caller, why)

    def on_guard_refusal(self, host, why):
        self.refuse(why)

    def on_page(self, page):
        if page in self.tabs:
            return
        if len(self.tabs) >= SESSION_MAX_TABS:
            self.notes.append("a new tab was closed: a session has at most %d" % SESSION_MAX_TABS)
            asyncio.ensure_future(page.close())
            return
        self.tabs.append(page)
        if self.current is not None:
            self.notes.append(
                "a new tab opened (%d of %d) and is now the current tab" % (len(self.tabs), len(self.tabs))
            )
        self.current = page
        # Playwright reports a tab the page opened only once it has committed its
        # first document, so its arrival is that commit.
        self.commits += 1
        self.last_commit = page
        page.on("framenavigated", lambda frame: self.on_commit(page, frame))
        page.on("close", self.on_tab_closed)
        page.on("dialog", self.on_dialog)

    def on_commit(self, page, frame):
        if frame == page.main_frame:
            self.commits += 1
            self.last_commit = page

    def on_response(self, response):
        # A new tab's frame is not known yet.
        with contextlib.suppress(Exception):
            if response.request.is_navigation_request() and response.frame.parent_frame is None:
                self.answered += 1
                self.answered_at = time.monotonic()
                self.docs[response.frame.page] = response

    def on_tab_closed(self, page):
        if page in self.tabs:
            self.tabs.remove(page)
        self.docs.pop(page, None)
        if self.current is page:
            self.current = self.tabs[-1] if self.tabs else None

    async def on_dialog(self, dialog):
        self.notes.append("the page showed a %s dialog, dismissed: %s" % (dialog.type, dialog.message[:200]))
        # A dialog its page already closed needs no dismissing.
        with contextlib.suppress(Exception):
            await dialog.dismiss()

    def on_failed(self, request):
        if request.is_navigation_request():
            try:
                main = request.frame.parent_frame is None
            except Exception:  # a new tab's first request
                main = True
            if main:
                self.failed += 1

    async def on_route(self, route, request):
        try:
            why = literal_refusal(request.url)
            if why:
                self.refuse(why)
                await route.abort("blockedbyclient")
                return
            nav = request.is_navigation_request()
            main = False
            if nav:
                try:
                    main = request.frame.parent_frame is None
                except Exception:
                    # Playwright cannot name the frame of a new tab's first
                    # request, which is that tab's main frame.
                    main = True
                if main:
                    self.requested += 1
            if (
                self.mode == "browse"
                and request.method not in READ_METHODS
                and not challenge_post(request.url)
            ):
                self.refuse(
                    "%s %s to %s: this caller's token browses only"
                    % ("a form" if nav else "a script's", request.method, urlsplit(request.url).netloc),
                    counts=nav,
                )
                await route.abort("blockedbyclient")
                return
            if main:
                try:
                    await self.turn(request.url)
                except Refused as exc:
                    if isinstance(exc, Cooling):
                        log_outcome(registrable_domain(request.url), "session", self.caller, 0, "cooling")
                    self.refuse(str(exc))
                    await route.abort("blockedbyclient")
                    return
            await route.continue_()
        except Exception as exc:
            # Never leave a request hanging, and never let one through unchecked.
            log.warning(
                "session %s: routing %s failed: %s",
                self.caller,
                urlsplit(request.url).netloc,
                first_line(exc),
            )
            # The page or the session closed under it.
            with contextlib.suppress(Exception):
                await route.abort("failed")

    # -- pacing and loading ----------------------------------------------------

    async def turn(self, url):
        """A main-frame navigation waits its turn through the same Pacer as a scrape."""
        site = registrable_domain(url)
        deadline = time.monotonic() + MAX_QUEUE_MS / 1000
        pacer.check_cooling(site)
        self.waiting += 1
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
            finally:
                lock.release()
        finally:
            self.waiting -= 1
        self.let_through = time.monotonic()
        log.info("session %s loads %s", self.caller, urlsplit(url).netloc)

    def mark(self):
        return (self.requested, self.commits, self.stopped, self.failed, self.answered)

    def moved(self, before):
        return self.requested != before[0] or self.commits != before[1] or self.stopped != before[2]

    def pending(self, before):
        """Whether a navigation the action started may still commit."""
        if self.commits != before[1] or self.failed != before[3]:
            return False
        if self.waiting:
            return True
        if self.stopped != before[2]:
            return False
        # A response that commits does so at once; one that has not after 3 s is
        # a 204 or a download, which never will.
        return self.answered == before[4] or time.monotonic() - self.answered_at < 3

    async def settle(self, page, before):
        """After an action: if it started a navigation, wait for its turn and its load."""
        until = time.monotonic() + 0.6
        while time.monotonic() < until and not self.moved(before):
            await asyncio.sleep(0.05)
        if not self.moved(before):
            await page.wait_for_timeout(random.randint(250, 600))
            return
        deadline = time.monotonic() + (MAX_QUEUE_MS + NAV_TIMEOUT_MS) / 1000
        while time.monotonic() < deadline and self.pending(before):
            await asyncio.sleep(0.1)
        if await self.failed_since(before) or self.commits == before[1]:
            return
        target = self.last_commit or page
        try:
            await target.wait_for_load_state("load", timeout=NAV_TIMEOUT_MS)
        except Exception:
            self.notes.append("the page had not finished loading after %ds" % (NAV_TIMEOUT_MS // 1000))
        await self.after_load(target, paced=self.requested != before[0])

    async def after_load(self, page, paced=True):
        """Wait out a challenge like a scrape does, then let the page settle. A paced
        load, one that went to the site, logs its outcome line."""
        if page.is_closed() or not page.url.startswith("http"):
            return
        began = await wait_out(page, lambda: self.docs.get(page), human=True)
        site = registrable_domain(page.url)
        doc = self.docs.get(page)
        blocked = challenged(doc, await title_of(page))
        if paced:
            seen = {
                "blocked": blocked,
                "challenged": began,
                "status": doc.status if doc else None,
                "wall": await wall_of(page, doc),
            }
            log_outcome(site, "session", self.caller, self.since_let_through(), seen)
        if blocked:
            pacer.block(site)
            self.notes.append(
                "%s still reads as blocked (status %s); the service leaves it alone "
                "for %d minutes" % (site, doc.status if doc else "?", BLOCK_COOLDOWN_S // 60)
            )
        if paced:
            # The gap runs from the end of a load, as it does for scrapes.
            pacer.site_next[site] = max(pacer.site_next.get(site, 0), time.monotonic() + site_gap())

    async def goto(self, page, url):
        why = literal_refusal(url)
        if why:
            self.refuse(why)
            return
        before = self.mark()
        failure = None
        try:
            await page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS + MAX_QUEUE_MS)
        except Exception as exc:
            if self.stopped == before[2]:
                failure = first_line(exc)
                self.notes.append("navigation failed: %s" % failure)
        if await self.failed_since(before) or self.commits == before[1]:
            # A navigation the Pacer let go that failed is the site's outcome. One
            # the Pacer refused leaves failure unset; a cooling refusal has its line.
            if failure and self.requested != before[0]:
                ms = self.since_let_through()
                log_outcome(registrable_domain(url), "session", self.caller, ms, failed_as(failure))
            return
        await self.after_load(page, paced=self.requested != before[0])

    def since_let_through(self):
        return (time.monotonic() - self.let_through) * 1000 if self.let_through else 0

    async def failed_since(self, before):
        """Whether a navigation failed since before. Firefox commits its error page a
        moment after the failure; wait for it, or the next action races it."""
        if self.failed == before[3]:
            return False
        until = time.monotonic() + 2
        while time.monotonic() < until and self.commits == before[1]:
            await asyncio.sleep(0.05)
        return True

    # -- the session's life ----------------------------------------------------

    async def start(self, url):
        await self.guard.start()
        browser = await holder.ensure()
        state = None
        if self.account:
            path = account_path(self.caller, self.account)
            state = path if os.path.exists(path) else None
        elif url:
            jar = jar_path(registrable_domain(url))
            state = jar if os.path.exists(jar) else None
        self.context = await browser.new_context(
            proxy={"server": "socks5://127.0.0.1:%d" % self.guard.port},
            service_workers="block",
            accept_downloads=False,
            storage_state=state,
        )
        self.context.set_default_timeout(ACTION_TIMEOUT_MS)
        self.context.on("page", self.on_page)
        self.context.on("requestfailed", self.on_failed)
        self.context.on("response", self.on_response)
        await self.context.route("**/*", self.on_route)
        page = await self.context.new_page()
        self.on_page(page)

    def alive(self):
        try:
            return (
                self.context is not None
                and holder.browser is not None
                and holder.browser.is_connected()
                and self.context.browser is holder.browser
            )
        except Exception:
            return False

    def page(self):
        if self.current is None:
            raise ApiError(409, "no tab is open; navigate somewhere to open one")
        return self.current

    def locate(self, ref):
        if not isinstance(ref, str) or not REF.fullmatch(ref):
            raise ApiError(400, "`ref` must be a ref from the latest snapshot, such as e12")
        return self.page().locator("aria-ref=" + ref)

    async def snapshot(self, page):
        for attempt in (1, 2):
            try:
                return await page.aria_snapshot(mode="ai", timeout=ACTION_TIMEOUT_MS)
            except Exception as exc:  # mid-navigation the document can vanish
                if attempt == 2:
                    return "(no snapshot: %s)" % first_line(exc)
                await asyncio.sleep(0.5)

    async def state(self, snapshot, drain=True):
        """What every reply carries. Every string the page controls goes through scrub."""
        page = self.current
        doc = self.docs.get(page) if page is not None else None
        out = {
            "id": self.id,
            "mode": self.mode,
            "url": self.scrub(page.url) if page is not None else None,
            "title": self.scrub(await title_of(page)) if page is not None else "",
            "status": doc.status if doc is not None else None,
            "tab": self.tabs.index(page) + 1 if page in self.tabs else None,
            "tabs": len(self.tabs),
            "notes": [self.scrub(n) for n in self.notes],
        }
        if drain:
            self.notes = []
        if snapshot and page is not None:
            out["snapshot"] = self.scrub(await self.snapshot(page))
        return out
