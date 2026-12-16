"""One browser session: its own context in the shared browser, behind its own
Guard, driven one step at a time.
"""

import asyncio
import contextlib
import json
import secrets
import os
import random
import re
import string
import threading
import time
from urllib.parse import quote, quote_plus, urlsplit

from . import session_scan, urls
from .base import ApiError, DATA_DIR, first_line, log, log_line, registrable_domain, span, whole
from .browser import holder, jar_path
from .pacing import BLOCK_COOLDOWN_S, MAX_QUEUE_MS, Cooling, Refused, named, pacer, site_gap
from .loading import (
    CHALLENGE_WAIT_MS,
    SETTLE_MS,
    challenged,
    failed_as,
    log_outcome,
    title_of,
    token,
    wait_out,
    wall_of,
)
from .engines import refusal as results_refusal
from .guard import Guard, literal_refusal


SESSION_MAX_TABS = whole("SESSION_MAX_TABS", 4, 1, 100)


NAV_TIMEOUT_MS = whole("SESSION_NAV_TIMEOUT_MS", 30000, 1000, 3_600_000)


ACTION_TIMEOUT_MS = 10000


# The longest wait_out takes: a challenge waited out, its load, the settle.
WAIT_OUT_S = (CHALLENGE_WAIT_MS + SETTLE_MS) / 1000 + 15


# No action, and no open, takes longer than this from request to answer,
# whatever its steps add up to: a client that gives up first would report a
# timeout while the service still acted. The port stops an action STOPPED_S
# short of it, which is the time it then has to say so, and the waits inside an
# action end REPLY_S before that, which leaves the reply its title and snapshot.
# At least 100, which leaves typing 66 characters beside its other steps.
SESSION_ACTION_MAX_S = whole("SESSION_ACTION_MAX_S", 140, 100, 3600)


STOPPED_S = 5


REPLY_S = 25


# How long a session's navigation waits for its turn at the Pacer. A scrape's
# MAX_QUEUE_MS is too long to fit an action with its load and its reply.
SESSION_QUEUE_MS = min(MAX_QUEUE_MS, whole("SESSION_QUEUE_MS", 30000, 0, 86_400_000))


GOTO_TIMEOUT_MS = NAV_TIMEOUT_MS + SESSION_QUEUE_MS


# Typing at a person's pace takes up to KEY_S a character. TYPED_MAX is what
# fits in one action beside its click, its clearing of the field, its Enter and
# AFTER_TYPED_S for the load a submit starts.
KEY_S = 0.15


AFTER_TYPED_S = 30


TYPED_MAX = max(
    1,
    int((SESSION_ACTION_MAX_S - STOPPED_S - REPLY_S - 3 * ACTION_TIMEOUT_MS / 1000 - AFTER_TYPED_S) / KEY_S),
)


REF = re.compile(r"[A-Za-z0-9_-]{1,24}")


READ_METHODS = ("GET", "HEAD", "OPTIONS")


# What a screenshot could show: every frame's text, and the value of every
# field that is not a password field, inside open shadow roots too. Read in the
# page, compared here, so the secrets themselves are never handed to a page or a
# frame. A closed shadow root cannot be read from the page; shows_secret also
# reads the aria snapshot, which is the browser's own view of what is shown.
SHOWN_JS = """() => {
  const out = [document.body ? document.body.innerText : ""];
  const walk = (root) => {
    for (const e of root.querySelectorAll("*")) {
      if ((e.localName === "input" || e.localName === "textarea")
          && e.type !== "password" && e.type !== "hidden") out.push(e.value);
      if (e.shadowRoot) {
        out.push(e.shadowRoot.textContent || "");
        walk(e.shadowRoot);
      }
    }
  };
  walk(document);
  return out.join("\\n");
}"""


SHOWS_DOTS_JS = "e => e.localName === 'input' && e.type === 'password'"


SNAPSHOT_REF = re.compile(r"\[ref=([A-Za-z0-9_-]{1,24})\]")


# A field a concealed value was typed into is masked by what it is, whatever its
# value has become: a page reformats a card number, upper-cases a code or cuts a
# value at maxlength, and no list of forms holds those. FIELD_JS reads one such
# field: whether it shows dots, whether it holds anything, and whether it names
# a role of its own.
FIELD_JS = """e => e.isConnected
  ? [e.localName === "input" && e.type === "password", !!e.value, e.hasAttribute("role")]
  : null"""


# The roles a snapshot gives a field's line.
FIELD_ROLES = ("textbox", "searchbox", "spinbutton", "combobox")


# How many snapshot lines are asked whether they are such a field. Past it, a
# line that could be one is masked unasked.
FIELD_LINES_MAX = 200


# A ref inside a frame starts with the frame's number.
FRAME_REF = re.compile(r"f[0-9]+e")


# The longest snapshot a reply carries, in characters. A longer one is cut at
# the end of a line, with a note, before it is masked and scanned.
SNAPSHOT_MAX = 2_000_000


# The most notes kept between two replies. A page can earn a note a request.
NOTES_MAX = 40


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def one_line(text):
    """text for a log line: its control characters and line ends as spaces, at most 300 long."""
    return CONTROL.sub(" ", str(text))[:300]


# How many snapshot lines are read for fields between two looks at whether the
# reply still wants them.
FIELD_LINES_STEP = 256


def field_lines(text, stop):
    """(a snapshot's lines, [(index, field_line)] for each that has one). Run in a thread:
    it reads every line, and raises session_scan.Stopped once stop, an event, is set."""
    lines = text.split("\n")
    found = []
    for i, raw in enumerate(lines):
        if not i % FIELD_LINES_STEP and stop.is_set():
            raise session_scan.Stopped
        field = field_line(raw)
        if field is not None:
            found.append((i, field))
    return lines, found


def fields_masked(lines, wanted, hits):
    """The snapshot with the value of each wanted line that is a hit as [secret]. Run in a
    thread: wanted can be most of a long snapshot's lines."""
    for (i, f), hit in zip(wanted, hits, strict=True):
        if hit:
            lines[i] = lines[i][: f[2]] + " [secret]"
    return "\n".join(lines)


def field_line(raw):
    """(role, ref, where the value starts) of a snapshot line that has a ref and a value, else None."""
    item = session_scan.ITEM.match(raw)
    if item is None:
        return None
    rest = item.group(2)
    quoted = session_scan.QUOTED_KEY.match(rest)
    key, after = (quoted.group(1), quoted.group(2)) if quoted else (rest, None)
    parts = session_scan.KEY.match(key)
    if parts is None:
        return None
    role, _, attrs, tail = parts.groups()
    value = after if after is not None else tail
    ref = SNAPSHOT_REF.search(attrs)
    if ref is None or not value.startswith(":") or not value[1:].strip():
        return None
    return role, ref.group(1), len(raw) - len(value) + 1


# The forms a typed secret can come back in. Each set is what Firefox leaves
# unencoded, read off the wire and off page.url by tests/session_many_test.py:
# a form field keeps only * - . _ and sends a space as +; a query or a fragment
# set by script encodes only a space, " < > and `; a path encodes { } ^ as well
# and turns a backslash into a slash. The others are what a page's own script or
# its server is likely to write: encodeURIComponent, and everything encoded.
QUERY_SAFE = "".join(c for c in string.punctuation if c not in '"<>`')


PATH_SAFE = "".join(c for c in QUERY_SAFE if c not in "{}^")


COMPONENT_SAFE = "-_.!~*'()"


def lower_hex(text):
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), text)


def secret_forms(value):
    """The forms of value a reply is masked in: as typed, as a URL or a form carries
    it, and each of those as the aria snapshot's YAML escapes it. A page that
    writes the value another way, such as base64, is not masked."""
    urls = {
        value,
        quote_plus(value, safe="*").replace("~", "%7E"),  # a form field, GET or POST
        quote(value, safe="*").replace("~", "%7E"),
        quote(value, safe=QUERY_SAFE),
        quote(value, safe=QUERY_SAFE.replace("'", "")),
        quote(value, safe=PATH_SAFE),
        quote(value.replace("\\", "/"), safe=PATH_SAFE),
        quote(value, safe=COMPONENT_SAFE),
        quote(value, safe=""),
        quote_plus(value),
    }
    urls |= {lower_hex(u) for u in urls}
    forms = set()
    for u in urls:
        # A snapshot value is double-quoted with JSON's escapes. A name is that
        # inside a single-quoted key, where each ' is doubled.
        for text in (u, json.dumps(u)[1:-1], json.dumps(u, ensure_ascii=False)[1:-1]):
            forms.add(text)
            forms.add(text.replace("'", "''"))
    return forms


# A browse-only session's rule covers requests, and a WebSocket's frames are not
# requests: context.route never sees one. context.route_web_socket does not help
# here. It works by an init script that replaces the page's WebSocket, and
# Camoufox runs init scripts outside the page's own world, so the handler never
# runs and the socket stays the browser's (tests/session_many_test.py shows it).
# The Guard still decides where a WebSocket may connect.
#
# What a browse-only session may still send something other than a GET to: a bot
# wall's challenge answer, which acts on no site. host matches the host and its
# subdomains, * the site of the page that sends it; /path is a prefix. Others
# (Akamai posts to an obfuscated first-party path) are added as a browse session
# is found stuck.
#
# The rule reads the request as the page sent it. A 307 or 308 answer sends the
# same method and body on to wherever it names, and no route handler is asked
# about a redirect, so a site can pass its own challenge answer on to another.
CHALLENGE_POSTS = (
    "*/cdn-cgi/challenge-platform/",  # Cloudflare, under the page's own site
    "challenges.cloudflare.com",  # Turnstile
    "captcha-delivery.com",
    "datadome.co",
    "hcaptcha.com",
    "recaptcha.net",
    "www.google.com/recaptcha/",
    "px-cloud.net",
    "perimeterx.net",
)


def challenge_post(url, page_url):
    """Whether a request to url, from the page at page_url, is a bot wall's challenge
    answer, which a browse session may send."""
    try:
        parts = urlsplit(url)
        own = registrable_domain(url)
        own = bool(own) and own == registrable_domain(page_url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    path = parts.path or "/"
    for rule in CHALLENGE_POSTS:
        where, _, prefix = rule.partition("/")
        if where == "*":
            if not own:
                continue
        elif where != host and not host.endswith("." + where):
            continue
        if path.startswith("/" + prefix):
            return True
    return False


def sender(request):
    """The URL of the page a request came from, or "" when Playwright cannot name it."""
    try:
        return request.frame.page.url
    except Exception:
        # A new tab's first request has no frame yet, and so no page to name.
        return ""


def account_path(caller, account):
    return os.path.join(DATA_DIR, "accounts", caller, account + ".json")


# Contexts being closed that no session holds, each task kept until it is done.
discarding: set[asyncio.Task] = set()


async def discard(context):
    """Close a context no session holds. One whose browser died is already gone."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(context.close(), ACTION_TIMEOUT_MS / 1000)


def unwanted(making):
    """A context was asked for by a session that no longer wants it: close it once it is made."""
    if making.cancelled() or making.exception() is not None:
        return
    task = asyncio.ensure_future(discard(making.result()))
    discarding.add(task)
    task.add_done_callback(discarding.discard)


class Halted(Exception):
    """The navigation's action was stopped while it waited for its turn."""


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
        self.refused = 0  # refusals of any request, a page's own included
        self.unsaid = 0  # notes left out since the last reply, past NOTES_MAX
        self.secrets = []  # values type_secret typed; memory only, gone at close
        self.masks = []  # those values in every form secret_forms knows, longest first
        self.fields = []  # (page, element, in the main frame) a concealed value was typed into
        self.closing = set()  # tasks closing a tab over the limit, held until done
        self.flagged = None  # the last injection report logged, so a reread logs once
        self.until = None  # when the waits inside the action in hand must be over
        self.halts = 0  # times halt() stopped the tabs' loading

    @property
    def tag(self):
        """caller/id, which names this session in a log line."""
        return "%s/%s" % (self.caller, self.id)

    def left(self, seconds):
        """seconds, or what is left of the action in hand if that is less. The port stops an
        action at its bound; a wait that ends first leaves time for the reply."""
        if self.until is None:
            return seconds
        return max(0.1, min(seconds, self.until - time.monotonic()))

    def hide(self, value):
        """Mask value in everything this session sends back from now on."""
        if value in self.secrets:
            return
        self.secrets.append(value)
        self.masks = sorted(set(self.masks) | secret_forms(value), key=len, reverse=True)

    def scrub(self, text):
        if not self.masks or not isinstance(text, str):
            return text
        for form in self.masks:
            text = text.replace(form, "[secret]")
        return text

    async def conceal(self, page, handle, main):
        """Remember the element a concealed value is about to be typed into. The handle is
        kept, so the element is known again whatever the page does to its value."""
        for _, known, _ in self.fields:
            # Another frame's element cannot be compared, and is another element.
            with contextlib.suppress(Exception):
                if await known.evaluate("(a, b) => a === b", handle):
                    await handle.dispose()
                    return
        self.fields.append((page, handle, main))

    async def concealed_fields(self, page):
        """(element, in the main frame, shows dots, has a role of its own) of each remembered
        field on page that holds a value. A field whose document is gone is forgotten."""
        held, gone = [], []
        for entry in list(self.fields):
            where, handle, main = entry
            if where.is_closed():
                gone.append(entry)
            elif where is page:
                try:
                    seen = await handle.evaluate(FIELD_JS)
                except Exception:  # its document went with a navigation
                    gone.append(entry)
                    continue
                if seen and seen[1]:
                    held.append((handle, main, seen[0], seen[2]))
        self.fields = [e for e in self.fields if e not in gone]
        return held

    async def is_field(self, page, ref, held):
        """Whether the element behind ref is one of held. One that cannot be asked counts."""
        inner = FRAME_REF.match(ref) is not None
        target = page.locator("aria-ref=" + ref)
        for handle, main, _, _ in held:
            if main == inner:
                continue
            try:
                if await target.evaluate("(e, field) => e === field", handle, timeout=ACTION_TIMEOUT_MS):
                    return True
            except Exception:
                return True
        return False

    async def mask_fields(self, page, text):
        """text, a snapshot of page, with the value of each concealed field as [secret]."""
        held = await self.concealed_fields(page) if self.fields else []
        if not held:
            return text
        # Every line of the snapshot is read, which for a long one takes long
        # enough to hold up every other caller: off the event loop, and stopped
        # with the reply as the scan is. Only the questions to the page stay here.
        stop = threading.Event()
        try:
            lines, found = await asyncio.to_thread(field_lines, text, stop)
            # A field's line has a field's role, unless the page gave the field another.
            wanted = [(i, f) for i, f in found if f[0] in FIELD_ROLES]
            if any(own for _, _, _, own in held):
                wanted += [(i, f) for i, f in found if f[0] not in FIELD_ROLES]
            asked = wanted[:FIELD_LINES_MAX]
            hits = await asyncio.gather(*(self.is_field(page, f[1], held) for _, f in asked))
            hits = [*hits, *(f[0] in FIELD_ROLES for _, f in wanted[FIELD_LINES_MAX:])]
            return await asyncio.to_thread(fields_masked, lines, wanted, hits)
        finally:
            stop.set()

    async def shows_secret(self, page):
        """Whether a secret typed in this session can be seen on page, in any frame."""
        if not self.secrets:
            return False
        # A field a secret went into that no longer shows dots, or never did,
        # shows what it holds, whatever the page has made of the value.
        if any(not dots for _, _, dots, _ in await self.concealed_fields(page)):
            return True
        for frame in page.frames:
            if frame.is_detached():
                continue
            try:
                shown = await frame.evaluate(SHOWN_JS)
            except Exception:  # a frame that cannot be read might show it
                return True
            if any(value in (shown or "") for value in self.secrets):
                return True
        return await self.snapshot_shows_secret(page)

    async def snapshot_shows_secret(self, page):
        """Whether the aria snapshot carries a secret anywhere but as a password field's
        value, which the screen shows as dots."""
        try:
            snap = await page.aria_snapshot(mode="ai", timeout=ACTION_TIMEOUT_MS)
        except Exception:  # a page that cannot be read might show it
            return True
        for line in snap.split("\n"):
            if self.scrub(line) == line:
                continue
            ref = SNAPSHOT_REF.search(line)
            if ref is None or self.scrub(line[: ref.start()]) != line[: ref.start()]:
                return True
            try:
                field = page.locator("aria-ref=" + ref.group(1))
                if not await field.evaluate(SHOWS_DOTS_JS, timeout=ACTION_TIMEOUT_MS):
                    return True
            except Exception:
                return True
        return False

    # -- events, all synchronous except routing -------------------------------

    def note(self, text):
        """Keep text for the next reply. Past NOTES_MAX the reply says how many were left out."""
        if len(self.notes) < NOTES_MAX:
            self.notes.append(text)
        else:
            self.unsaid += 1

    def refuse(self, why, counts=True):
        # A refusal that counts tells an action its navigation was stopped. A
        # script's request does not count: pages send beacons all the time, and
        # each would read as the action having moved.
        if counts:
            self.stopped += 1
        self.refused += 1
        note = "refused: " + why
        if note not in self.notes:
            self.note(note)
        log.info("session %s refused: %s", self.tag, one_line(urls.bare(str(why))))

    def on_guard_refusal(self, host, why):
        # The Guard sees a host and no more: an image or a script's request as
        # often as the page's own. A main-frame navigation it refuses fails,
        # which on_failed counts.
        self.refuse(why, counts=False)

    def on_page(self, page):
        if page in self.tabs:
            return
        if len(self.tabs) >= SESSION_MAX_TABS:
            self.note("a new tab was closed: a session has at most %d" % SESSION_MAX_TABS)
            # Its navigation will never commit, so the action that opened it stops waiting.
            self.stopped += 1
            task = asyncio.ensure_future(page.close())
            self.closing.add(task)
            task.add_done_callback(self.closing.discard)
            return
        self.tabs.append(page)
        if self.current is not None:
            self.note(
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
        # Masked before it is shortened, so a cut never leaves half a secret.
        said = self.scrub(dialog.message)[:200]
        self.note("the page showed a %s dialog, dismissed: %s" % (dialog.type, said))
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
            nav = request.is_navigation_request()
            main = False
            if nav:
                try:
                    main = request.frame.parent_frame is None
                except Exception:
                    # Playwright cannot name the frame of a new tab's first
                    # request, which is that tab's main frame.
                    main = True
            why = literal_refusal(request.url)
            if why:
                # Only the page's own navigation stops the action that started it.
                self.refuse(why, counts=main)
                await route.abort("blockedbyclient")
                return
            if main:
                # A search engine's results page, from the navigate action or from the
                # page: a link, a form or a script. A site's HTTP redirect asks no route
                # handler, so one to a results page loads. A request's URL is the
                # browser's own reading, so urls.refusal is a backstop here: goto
                # refuses the navigate action's URL as the caller wrote it.
                why = urls.refusal(request.url) or results_refusal(request.url)
                if why:
                    self.refuse(why)
                    await route.abort("blockedbyclient")
                    return
                self.requested += 1
            if (
                self.mode == "browse"
                and request.method not in READ_METHODS
                and not challenge_post(request.url, sender(request))
            ):
                self.refuse(
                    "%s %s to %s: this caller's token browses only"
                    % ("a form" if nav else "a script's", request.method, urlsplit(request.url).hostname),
                    counts=nav,
                )
                await route.abort("blockedbyclient")
                return
            if main and not await self.in_turn(route, request):
                return
            await route.continue_()
        except Exception as exc:
            # Never leave a request hanging, and never let one through unchecked.
            log.warning(
                "session %s: routing %s failed: %s",
                self.tag,
                token(urlsplit(request.url).hostname),
                one_line(log_line(exc)),
            )
            # The page or the session closed under it.
            with contextlib.suppress(Exception):
                await route.abort("failed")

    # -- pacing and loading ----------------------------------------------------

    async def in_turn(self, route, request):
        """Wait for a main-frame navigation's turn at the Pacer. False when it gets none,
        with the request aborted: the site was busy, cooling or rate limited, or the
        navigation's action was stopped meanwhile."""
        try:
            # The Pacer refuses at SESSION_QUEUE_MS itself; this is the backstop.
            await asyncio.wait_for(self.turn(request.url), SESSION_QUEUE_MS / 1000 + 2)
        except TimeoutError:
            site = registrable_domain(request.url)
            log_outcome(site, "session", self.caller, SESSION_QUEUE_MS, "busy")
            busy_s = SESSION_QUEUE_MS // 1000
            self.refuse("%s was busy with other loads for %ds" % (named(site), busy_s))
            await route.abort("blockedbyclient")
            return False
        except Refused as exc:
            if isinstance(exc, Cooling):
                log_outcome(registrable_domain(request.url), "session", self.caller, 0, "cooling")
            self.refuse(str(exc))
            await route.abort("blockedbyclient")
            return False
        except Halted:
            # Its action was stopped and has been answered, so there is no
            # one to tell. The page has mostly given the request up already.
            host = token(urlsplit(request.url).hostname)
            log.info("session %s: a load of %s was stopped before its turn", self.tag, host)
            with contextlib.suppress(Exception):
                await route.abort("aborted")
            return False
        return True

    async def turn(self, url):
        """A main-frame navigation waits its turn through the same Pacer as a scrape.

        The site's lock is held for the wait alone: the page loads after it. A
        refusal's outcome line is written here, but for a cooling site's, which
        on_route writes.

        A navigation whose action was stopped while it waited is never sent. It
        gives back what its turn took, as an API load that was never made does,
        and raises Halted: no load is counted or logged.
        """
        site = registrable_domain(url)
        halts = self.halts
        # A session waits SESSION_QUEUE_MS for its turn, so the Pacer refuses at
        # once a wait that would run past it, naming the reason.
        deadline = time.monotonic() + SESSION_QUEUE_MS / 1000
        self.waiting += 1
        try:
            async with pacer.hold(site, deadline) as took:
                if self.halts != halts:
                    pacer.refund(took)
                    raise Halted
        except Refused as exc:
            if exc.kind != "cooling":
                log_outcome(site, "session", self.caller, 0, exc.kind)
            raise
        finally:
            self.waiting -= 1
        self.let_through = time.monotonic()
        holder.session_loaded()
        log.info("session %s loads %s", self.tag, token(urlsplit(url).hostname))

    def mark(self):
        return (self.requested, self.commits, self.stopped, self.failed, self.answered, self.refused)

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
        deadline = time.monotonic() + self.left(GOTO_TIMEOUT_MS / 1000)
        while time.monotonic() < deadline and self.pending(before):
            await asyncio.sleep(0.1)
        if await self.failed_since(before) or self.commits == before[1]:
            return
        target = self.last_commit or page
        wait = self.left(NAV_TIMEOUT_MS / 1000)
        try:
            await target.wait_for_load_state("load", timeout=wait * 1000)
        except Exception:
            self.note("the page had not finished loading after %ds" % wait)
        await self.after_load(target, paced=self.requested != before[0])

    async def after_load(self, page, paced=True):
        """Wait out a challenge like a scrape does, then let the page settle. A paced
        load, one that went to the site, logs its outcome line."""
        if page.is_closed() or not page.url.startswith("http"):
            return
        try:
            waited = wait_out(page, lambda: self.docs.get(page), human=True)
            began = await asyncio.wait_for(waited, self.left(WAIT_OUT_S))
        except TimeoutError:
            began = False
            self.note("the page was still settling when the action's time ran out")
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
            self.note(
                "%s still reads as blocked (status %s); the service leaves it alone "
                "for %s" % (site, doc.status if doc else "?", span(BLOCK_COOLDOWN_S))
            )
        if paced:
            # The gap runs from the end of a load, as it does for scrapes.
            pacer.site_next[site] = max(pacer.site_next.get(site, 0), time.monotonic() + site_gap())

    async def goto(self, page, url):
        # A URL the browser and urlsplit read differently is refused before the
        # browser is given it, so no turn is taken for a site it does not load.
        why = urls.refusal(url) or literal_refusal(url)
        if why:
            self.refuse(why)
            return
        before = self.mark()
        failure = None
        try:
            await page.goto(url, wait_until="load", timeout=GOTO_TIMEOUT_MS)
        except Exception as exc:
            # A refusal has its own note, and is no outcome of the site's.
            if self.refused == before[5]:
                failure = first_line(exc)
                self.note("navigation failed: %s" % failure)
        if await self.failed_since(before) or self.commits == before[1]:
            # A navigation the Pacer let go that failed is the site's outcome. One
            # the Pacer refused leaves failure unset; a cooling refusal has its line.
            if failure and self.requested != before[0]:
                ms = self.since_let_through()
                log_outcome(registrable_domain(url), "session", self.caller, ms, failed_as(failure))
            return
        await self.after_load(page, paced=self.requested != before[0])

    async def halt(self):
        """Stop every tab's loading, as a person presses Stop: a navigation that has not
        committed is given up, and so is whatever a page was still fetching. It raises
        when a tab cannot be told. A navigation still waiting for its turn learns of it
        from the count, in turn()."""
        self.halts += 1
        for page in list(self.tabs):
            for attempt in (1, 2):
                if page.is_closed():
                    break
                try:
                    await page.evaluate("window.stop()")
                    break
                except Exception:  # the document went with a commit: stop the one that came
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.2)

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
        elif url and not urls.refusal(url):
            jar = jar_path(registrable_domain(url))
            state = jar if os.path.exists(jar) else None
        making = asyncio.ensure_future(
            browser.new_context(
                proxy={"server": "socks5://127.0.0.1:%d" % self.guard.port},
                service_workers="block",
                accept_downloads=False,
                storage_state=state,
            )
        )
        try:
            context = await asyncio.shield(making)
        except asyncio.CancelledError:
            # The open was stopped. The browser makes the context all the same,
            # and nothing else would ever close it.
            making.add_done_callback(unwanted)
            raise
        if self.closed:
            # Closed while the browser made it, when there was no context to close.
            await discard(context)
            raise ApiError(410, "the session was closed while it opened; open another")
        self.context = context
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

    async def state(self, snapshot, drain=True, cut=False):
        """What every reply carries. Every string the page controls goes through scrub.
        cut is set for a caller no human watches, and is this call's alone: two
        callers may read one session at once."""
        # Taken before the first await: a note the page earns while the reply is
        # put together is kept for the next one. A reply that is never finished
        # gives its notes back.
        if drain:
            notes, self.notes = self.notes, []
            unsaid, self.unsaid = self.unsaid, 0
        else:
            notes, unsaid = self.notes, self.unsaid
        try:
            return await self.reply(snapshot, list(notes), unsaid, cut)
        except BaseException:
            if drain:
                self.notes[:0] = notes
                self.unsaid += unsaid
            raise

    async def reply(self, snapshot, notes, unsaid, cut):
        """state()'s reply, with the notes state() took for it."""
        page = self.current
        doc = self.docs.get(page) if page is not None else None
        if unsaid:
            notes.append("%d more notes were left out" % unsaid)
        out = {
            "id": self.id,
            "mode": self.mode,
            "url": page.url if page is not None else None,
            "title": await title_of(page) if page is not None else "",
            "status": doc.status if doc is not None else None,
            "tab": self.tabs.index(page) + 1 if page in self.tabs else None,
            "tabs": len(self.tabs),
            "notes": notes,
        }
        if snapshot and page is not None:
            text = await self.snapshot(page)
            if len(text) > SNAPSHOT_MAX:
                # Cut at the end of a line, so no half of a line, or of a secret, is left.
                kept = text[: text.rfind("\n", 0, SNAPSHOT_MAX + 1) + 1].rstrip("\n")
                out["notes"].append(
                    "the snapshot was cut: the first %d of its %d characters are here"
                    % (len(kept), len(text))
                )
                text = kept
            out["snapshot"] = await self.mask_fields(page, text)
        # Masking and scanning a long snapshot take long enough to hold up every
        # other caller, so they run off the event loop. A thread cannot be
        # cancelled: when this call is stopped, at its action's bound, the
        # scan is told and ends at its next look at the rules.
        stop = threading.Event()
        try:
            url, report = await asyncio.to_thread(self.cleaned, out, cut, stop)
        finally:
            stop.set()
        seen = (url, report) if report else None
        if seen and seen != self.flagged:
            session_scan.log_injection(self.tag, url, report)
        self.flagged = seen
        return out

    def cleaned(self, out, cut, stop=None):
        """Mask the secrets in a reply, then flag what reads as a prompt injection in it and,
        with cut, remove it. The page's address as masked, and the report or None.
        The scan raises session_scan.Stopped once stop, an event, is set."""
        for key in ("url", "title", "snapshot"):
            if key in out:
                out[key] = self.scrub(out[key])
        out["notes"] = [self.scrub(n) for n in out["notes"]]
        url = out["url"]
        with session_scan.stoppable(stop):
            return url, session_scan.scan(out, cut)
