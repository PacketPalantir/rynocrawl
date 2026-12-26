"""One browser session: its own context in the shared browser, behind its own
Guard, driven one step at a time.
"""

import asyncio
import contextlib
import secrets
import os
import random
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from . import handoff, session_scan, urls
from .base import ApiError, DATA_DIR, at_pace, first_line, log, log_line, registrable_domain, span, whole
from .browser import discard, discarding, dropped, holder, jar_path, kept_state, make_context
from .pacing import BLOCK_COOLDOWN_S, MAX_QUEUE_MS, Cooling, Refused, named, pacer, site_gap
from .loading import CHALLENGE_WAIT_MS, SETTLE_MS, challenged, finishable, title_of, wait_out
from .outcomes import failed_as, log_outcome, token, wall_of
from .engines import refusal as results_refusal
from .guard import Guard, literal_refusal
from .session_mask import (
    CLEAR_FIELD_JS,
    FIELD_JS,
    FIELD_LINES_MAX,
    FIELD_ROLES,
    FIELD_TEXT_JS,
    FIELD_TEXT_MAX,
    IS_FIELD_JS,
    SHOWN_JS,
    SHOWS_DOTS_JS,
    field_lines,
    fields_masked,
    frame_of,
    line_parts,
    secret_forms,
    shown_weights,
    spaced,
)


SESSION_MAX_TABS = whole("SESSION_MAX_TABS", 4, 1, 100)


NAV_TIMEOUT_MS = whole("SESSION_NAV_TIMEOUT_MS", 30000, 1000, 3_600_000)


ACTION_TIMEOUT_MS = 10000


# The longest wait_out takes: a challenge waited out, its load, the settle.
WAIT_OUT_S = (CHALLENGE_WAIT_MS + SETTLE_MS) / 1000 + 15


# No action, and no open, takes longer than this from request to answer,
# whatever its steps add up to: a client that gives up first would report a
# timeout while the service still acted. The port stops an action STOPPED_S
# short of it. In that time it halts the tabs, scans the fields and reads the
# state for the reply (session_port.stopped). The waits inside an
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


# The longest snapshot a reply carries, in characters. A longer one is cut at
# the end of a line, with a note, before it is masked and scanned.
SNAPSHOT_MAX = 2_000_000


# The most notes kept between two replies. A page can earn a note a request.
NOTES_MAX = 40


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def one_line(text):
    """text for a log line: its control characters and line ends as spaces, at most 300 long."""
    return CONTROL.sub(" ", str(text))[:300]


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
# (some walls post to an obfuscated path on the site itself) are added as a
# browse session is found stuck.
#
# The rule reads the request as the page sent it. A 307 or 308 answer sends the
# same method and body on to wherever it names, and no route handler is asked
# about a redirect, so a site can pass its own challenge answer on to another.
CHALLENGE_POSTS = (
    "*/cdn-cgi/challenge-platform/",
    "challenges.cloudflare.com",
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


def from_https(request):
    """Whether a navigation was started by an https page. A new tab's first request has no
    page to name. Its Origin, or else its Referer, is then an http address when an http
    page sent it, and browsers send "null" or nothing from https to http."""
    page = sender(request)
    if page:
        return page.startswith("https:")
    headers = request.headers
    return not (headers.get("origin") or headers.get("referer") or "").startswith("http:")


def account_path(caller, account):
    return os.path.join(DATA_DIR, "accounts", caller, account + ".json")


# Main-frame navigations a page may start by itself between two actions. A sign-in can
# redirect once or twice from a script after its click has been answered. Without a
# limit, a page that reloads on a timer uses up GLOBAL_PER_HOUR for every caller.
UNASKED_MAX = 3


class Halted(Exception):
    """The navigation's action was stopped while it waited for its turn."""


def tab_of(request):
    """The tab a main-frame navigation loads in, or None for a new tab's first request,
    whose frame Playwright cannot name."""
    try:
        return request.frame.page
    except Exception:
        return None


class Session:
    """One caller's browser context, its tabs, its Guard and what happened since the last reply."""

    def __init__(self, caller, mode, account):
        self.id = secrets.token_urlsafe(12)
        self.caller = caller
        self.mode = mode
        self.account = account
        self.opening = None  # the name its client gave the open, to close it by with no id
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
        # Refusals that stop an action's navigation, and tabs closed over the limit. moved()
        # and pending() read it, so a script's refused request does not raise it.
        self.stopped = 0
        self.failed = 0  # main-frame navigations that failed on the network
        self.waiting = 0  # navigations held by the Pacer right now
        self.last_commit = None
        self.let_through = 0.0  # when the Pacer last let a main-frame navigation go
        self.closed = False
        self.refused = 0  # refusals of any request, a page's own included
        self.unsaid = 0  # notes left out since the last reply, past NOTES_MAX
        self.secrets = []  # values type_secret typed; memory only, gone at close
        self.masks = []  # those values in every form secret_forms knows, longest first
        # The values masked only because a person typed them through a handoff's
        # view (handoff.Typed), which may be a user name or a search. They are
        # masked in every reply as any secret is. They are no bar to that
        # person's own copy and paste, which goes by field_masks: the forms of
        # every other value.
        self.typed = set()
        self.field_masks = []
        self.fields = []  # (page, element, in the main frame) a concealed value was typed into
        # (frame, element, typed) of the fields above that a handoff's sweep or its
        # view found: a person's, where every other one was filled by the agent's
        # type_secret. typed says the field is known only because the person typed
        # into it or the agent pasted into it: no secret by its kind.
        self.swept_fields = []
        # The addresses, with no fragment, of the documents a person typed on
        # through a handoff's view. Every filled text field of a document at one
        # of them is watched (handoff_sweep.watch_typed).
        self.typed_urls = set()
        # A handoff ended with its fields unread: nothing of the session's pages
        # is sent back until a sweep succeeds (handoff.sweep).
        self.unswept = False
        # The cooling sites claimed by loads not yet judged (load_over): each with the
        # tab that loads it, None for one not known yet, and the count of requests
        # it was made at.
        self.claims: dict[str, tuple[Any, int]] = {}
        self.clipboard = ""  # what this session copied (clipboard.py); memory only, gone at close
        self.closing = set()  # tasks closing a tab over the limit, held until done
        self.flagged = None  # the last injection report logged, so a reread logs once
        self.until = None  # when the waits inside the action in hand must be over
        self.halts = 0  # times halt() stopped the tabs' loading
        self.unasked = 0  # navigations the page started by itself since the last action began
        self.held_back = 0  # of those, the ones aborted since the last reply
        self.headed: Any = None  # the headed browser its context is in, during a VNC handoff
        self.via = "session"  # what its loads' outcome lines say made them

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

    def handoff(self):
        """The handoff a person holds this session through, its link unclaimed or claimed,
        or None. While there is one the session is the person's: the port answers
        the agent's actions 409, and the reaper leaves the session alone."""
        return handoff.live_for(self)

    def hide(self, value, typed=False):
        """Mask value in everything this session sends back from now on. typed says a
        person typed it through a view, and nothing else says it is a secret. A
        value hidden both ways is a secret."""
        known = value in self.secrets
        if known and (typed or value not in self.typed):
            return
        forms = secret_forms(value)
        if not known:
            self.secrets.append(value)
            self.masks = sorted(set(self.masks) | forms, key=len, reverse=True)
        if typed:
            self.typed.add(value)
        else:
            self.typed.discard(value)
            self.field_masks = sorted(set(self.field_masks) | forms, key=len, reverse=True)

    def scrub(self, text, typed=True):
        """text with every masked value as [secret]. With typed off, only the values
        that are more than a person's typing."""
        masks = self.masks if typed else self.field_masks
        if not masks or not isinstance(text, str):
            return text
        for form in masks:
            text = text.replace(form, "[secret]")
        return text

    async def reads(self, page, text):
        """Whether page's visible text contains text after masking. Matching the unmasked page
        would let an agent recover a masked secret one character at a time, from whether
        each guess is found. Ignores case and collapses white space, as get_by_text() does."""
        shown, _ = await page.main_frame.evaluate(SHOWN_JS)
        # Masked again once spaced: a typed value can break across two lines of the page.
        shown = self.scrub(spaced(self.scrub(shown)))
        for value in await self.field_texts(await self.concealed_fields(page)):
            shown = shown.replace(value, "[secret]")
        # The marker is this service's word. A guess at part of it is no text of the page.
        shown = shown.replace("[secret]", "\0")
        return spaced(text).casefold() in shown.casefold()

    async def conceal(self, page, handle, main):
        """Remember the element a concealed value is about to be typed into. The handle is
        kept, so the element is known again whatever the page does to its value."""
        for _, known, _ in self.fields:
            # Another frame's element cannot be compared, and is another element.
            with contextlib.suppress(Exception):
                if await known.evaluate("(a, b) => a === b", handle):
                    await handle.dispose()
                    # A field a handoff's sweep found is the agent's from here on.
                    self.swept_fields = [e for e in self.swept_fields if e[1] is not known]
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
        if gone:
            self.fields = [e for e in self.fields if e not in gone]
            lost = [handle for _, handle, _ in gone]
            self.swept_fields = [e for e in self.swept_fields if all(e[1] is not h for h in lost)]
        return held

    async def is_field(self, page, ref, held):
        """Whether the element behind ref is one of held: 1, or 2 when it is an editable
        field or inside one, else 0. One that cannot be asked counts, so held
        is given as the fields of the ref's own kind of frame alone: another
        frame's element cannot be compared, and is another element."""
        target = page.locator("aria-ref=" + ref)
        for handle, _, _, _ in held:
            try:
                kind = await target.evaluate(IS_FIELD_JS, handle, timeout=ACTION_TIMEOUT_MS)
            except Exception:
                return 1
            if kind:
                return kind
        return 0

    async def field_texts(self, held):
        """What each of held shows, spaced(), for shown_weights(). A field that cannot be
        read gives nothing, and its lines are asked in their turn."""
        texts = set()
        for handle, _, _, _ in held:
            with contextlib.suppress(Exception):
                for text in await handle.evaluate(FIELD_TEXT_JS, FIELD_TEXT_MAX):
                    if isinstance(text, str) and spaced(text):
                        texts.add(spaced(text))
        return sorted(texts)

    async def mask_fields(self, page, text):
        """text, a snapshot of page, with the value of each concealed field as [secret]."""
        held = await self.concealed_fields(page) if self.fields else []
        if not held:
            return text
        texts = await self.field_texts(held)
        # Every line of the snapshot is read, which for a long one takes long
        # enough to hold up every other caller: off the event loop, and stopped
        # with the reply as the scan is. Only the questions to the page stay here.
        stop = threading.Event()
        try:
            editable = any(own == 2 for _, _, _, own in held)
            lines, found, bare, top = await asyncio.to_thread(field_lines, text, stop, editable)
            # A field's line has a field's role, unless the page gave the field another.
            wanted = [(i, f) for i, f in found if f[0] in FIELD_ROLES]
            if any(own for _, _, _, own in held):
                wanted += [(i, f) for i, f in found if f[0] not in FIELD_ROLES]
            bare_from = len(wanted)
            if editable:
                # An editable field's own line may hold no text, with all of it under it.
                wanted += bare
            # The lines that show a field's text are asked first, those that show most
            # of it before the rest. On a long page they would come past the cap.
            weights = await asyncio.to_thread(shown_weights, lines, wanted, bare_from, texts, stop)
            order = sorted(range(len(wanted)), key=lambda k: -weights[k])
            asked = order[:FIELD_LINES_MAX]
            # Each line is asked only of the fields its frame could hold.
            outer = [h for h in held if h[1]]
            inner = [h for h in held if not h[1]]
            answers = await asyncio.gather(
                *(
                    self.is_field(page, ref, outer if frame_of(ref) == top else inner)
                    for ref in (wanted[k][1][1] for k in asked)
                )
            )
            # Past the cap, unasked: a line with a field's role, and one that shows a
            # field's text, with what is under it when it is a bare line.
            hits = [
                (2 if k >= bare_from else 1) if weights[k] else int(f[0] in FIELD_ROLES)
                for k, (_, f) in enumerate(wanted)
            ]
            for k, answer in zip(asked, answers, strict=True):
                hits[k] = answer
            return await asyncio.to_thread(fields_masked, lines, wanted, hits)
        finally:
            stop.set()

    async def shows_secret(self, page, person=False, only=None, strict=True):
        """Whether a secret typed in this session can be seen on page, in any frame.

        A value the agent typed, or a sweep read from a secret's field, counts
        wherever it shows: in a field or in the page's text. A value known only
        because a person typed it through a view (self.typed) may be a search
        or a name, and the page it leads to says it back in its text. That
        value counts only while it shows in clear in a form field: an input, a
        textarea, or something the page made editable. With person, which is
        that person's own copy asking in the view, it does not count at all.

        only, a handoff_shown.Earlier, is what a person had typed when a view
        was claimed from the agent's own address. The rule is then asked of
        its values and its fields alone. A frame that cannot be read counts as
        showing one when strict: see handoff_shown.shows_secret()."""
        known = self if only is None else only
        secret = [v for v in known.secrets if v not in known.typed]
        loose = [] if person else [v for v in known.secrets if v in known.typed]
        # A field a secret went into that no longer shows dots, or never did,
        # shows what it holds, whatever the page has made of the value.
        for handle, _, dots, _ in await self.concealed_fields(page):
            if only is not None and all(handle is not h for h in only.fields):
                continue
            typed = any(e[1] is handle and e[2] for e in self.swept_fields)
            if not dots and not (person and typed):
                return True
        # A value under SECRET_MIN is known by its field alone, checked above.
        if not secret and not loose:
            return False
        for frame in page.frames:
            if frame.is_detached():
                continue
            try:
                text, fields = await frame.evaluate(SHOWN_JS)
            except Exception:  # a frame that cannot be read might show it
                if strict:
                    return True
                continue
            if any(value in text or value in fields for value in secret):
                return True
            if any(value in fields for value in loose):
                return True
        return await self.snapshot_shows_secret(page, person, only, strict)

    async def snapshot_shows_secret(self, page, person=False, only=None, strict=True):
        """Whether the aria snapshot carries a secret anywhere but as a password field's
        value, which the screen shows as dots. What a person only typed counts
        as a form field's value alone, and with person not at all. only and
        strict are shows_secret()'s."""
        known = self if only is None else only
        try:
            snap = await page.aria_snapshot(mode="ai", timeout=ACTION_TIMEOUT_MS)
        except Exception:  # a page that cannot be read might show it
            return strict
        for line in snap.split("\n"):
            if known.scrub(line) == line:
                continue
            # Only what a person typed is in this line, when no other mask changes it.
            typed = known.scrub(line, False) == line
            if typed and person:
                continue
            # The line's own ref, from its attributes. A name that spells a ref
            # is the page's text, and may name any element it likes.
            parts = line_parts(line)
            value = parts[2] if parts is not None else ""
            before = line[: len(line) - len(value)]
            if typed:
                # The page's own text may say it. A form field's value may not.
                if parts is None or known.scrub(value) == value:
                    continue
            elif parts is None or known.scrub(before, False) != before:
                return True
            try:
                field = page.locator("aria-ref=" + parts[1])
                asked = CLEAR_FIELD_JS if typed else "e => !(%s)(e)" % SHOWS_DOTS_JS
                if await field.evaluate(asked, timeout=ACTION_TIMEOUT_MS):
                    return True
            except Exception:
                if strict:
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
        # A file input the page's click opens asks for a file. While a tab has a
        # listener, Playwright refuses the browser's own picker. Without one, a
        # headless browser opens a picker no one sees, and the tab asks for no
        # other until it closes.
        page.on(
            "filechooser", lambda chooser: self.note("the page asked for a file, and a session sends none")
        )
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

    def sends_in_clear(self, request):
        """Whether a navigation would send a form's data, or a secret in its address, from an
        https page to an http one. type_secret types only into https pages, and a person
        trusts one with a password, so neither leaves it unencrypted."""
        if not request.url.startswith("http:") or not from_https(request):
            return False
        return request.method not in READ_METHODS or self.scrub(request.url, typed=False) != request.url

    def refuse_in_clear(self, request):
        """Tell the agent, and a person who holds the session, that sends_in_clear() stopped a form."""
        self.refuse(
            "a form on an https page that sends to http on %s, unencrypted; nothing was sent"
            % named(urlsplit(request.url).hostname)
        )
        held = self.handoff()
        if held is not None and held.view is not None:
            held.view.say("That form was not sent: its address is not encrypted (http).")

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
            if nav and self.sends_in_clear(request):
                self.refuse_in_clear(request)
                # "aborted" keeps the page and what was typed in it.
                await route.abort("aborted")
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
                if not self.attended():
                    if self.unasked >= UNASKED_MAX:
                        self.held_back += 1
                        # "aborted" keeps the current page. "blockedbyclient" would replace
                        # it with Firefox's error page.
                        await route.abort("aborted")
                        return
                    self.unasked += 1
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

    def attended(self):
        """Whether an action is running or a person has a handoff open."""
        held = self.handoff()
        return self.lock.locked() or (held is not None and held.state == "open")

    async def in_turn(self, route, request):
        """Wait for a main-frame navigation's turn at the Pacer. False when it gets none,
        with the request aborted: the site was busy, cooling or rate limited, or the
        navigation's action was stopped meanwhile."""
        load = (tab_of(request), self.requested)
        try:
            # The Pacer refuses at SESSION_QUEUE_MS itself; this is the backstop.
            await asyncio.wait_for(self.turn(request.url, load), SESSION_QUEUE_MS / 1000 + 2)
        except TimeoutError:
            site = registrable_domain(request.url)
            log_outcome(site, self.via, self.caller, SESSION_QUEUE_MS, "busy")
            busy_s = SESSION_QUEUE_MS // 1000
            self.refuse("%s was busy with other loads for %ds" % (named(site), busy_s))
            await route.abort("blockedbyclient")
            return False
        except Refused as exc:
            if isinstance(exc, Cooling):
                log_outcome(registrable_domain(request.url), self.via, self.caller, 0, "cooling")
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

    async def turn(self, url, load=(None, 0)):
        """A main-frame navigation waits its turn through the same Pacer as a scrape.
        load is its tab and its place in the count of requests: see claims.

        The site's lock is held for the wait alone: the page loads after it. A
        refusal's outcome line is written here, except for a cooling site's and for
        in_turn()'s own timeout, which in_turn() writes.

        A navigation whose action was stopped, or whose session closed, while it
        waited is never sent. It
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
            async with pacer.hold(site, deadline, self.id, self.may_claim()) as took:
                if self.halts != halts or self.closed:
                    pacer.refund(took)
                    raise Halted
                if took.cooled is not None:
                    self.claims[site] = load
        except Refused as exc:
            if exc.kind != "cooling":
                log_outcome(site, self.via, self.caller, 0, exc.kind)
            raise
        finally:
            self.waiting -= 1
        self.let_through = time.monotonic()
        holder.session_loaded()
        log.info("session %s loads %s", self.tag, token(urlsplit(url).hostname))

    def mark(self):
        """Where the counts stand as an action begins. A claim a page's own load took since
        the last one, with no action to judge it, is given up here."""
        self.load_over()
        self.unasked = 0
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

    def load_over(self):
        """The action that loaded is over. A cooling site it claimed whose load was not
        judged, because it failed or never committed, is given up (Pacer.spend)."""
        for site in self.claims:
            pacer.spend(site, self.id)
        self.claims.clear()

    def claimed_by(self, page, since):
        """The cooling sites claimed by the loads page has made since the count of requests
        was since: by the action now being judged, on the way to where it ended."""
        return {s for s, (tab, asked) in self.claims.items() if asked > since and tab in (None, page)}

    async def settle(self, page, before):
        """After an action: if it started a navigation, wait for its turn and its load."""
        try:
            await self.settled(page, before)
        finally:
            self.load_over()

    async def settled(self, page, before):
        """settle()'s wait."""
        until = time.monotonic() + 0.6
        while time.monotonic() < until and not self.moved(before):
            await asyncio.sleep(0.05)
        if not self.moved(before):
            await page.wait_for_timeout(round(at_pace(random.randint(250, 600))))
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
        await self.after_load(target, before)

    def may_hand_off(self):
        """Whether this session could ask for a handoff now, which is what a site's grace
        is for: the service has a HANDOFF_PORT, the token is in HANDOFF_CALLERS, and
        the session has handoffs left."""
        allowed = handoff.HANDOFF_PORT and self.caller in handoff.HANDOFF_CALLERS
        return bool(allowed) and handoff.handoffs_left(self) > 0

    def may_claim(self):
        """Whether a load of this session's may take a cooling site's one grace
        (Pacer.claim): it could ask for a handoff, and no person holds one. A
        person's own loads settle no claim, so one would end under them."""
        return self.handoff() is None and self.may_hand_off()

    async def after_load(self, page, before):
        """Wait out a challenge like a scrape does, then let the page settle. before is the
        mark() its action began at. A paced load, one that went to the site since,
        logs its outcome line.

        A page still walled starts the site's rest. When this session's token may
        open a handoff (HANDOFF_CALLERS), the site is first held for this session
        through the Pacer's grace, so a person can finish the page, and the rest
        starts when the grace ends. A paced load with no wall within that grace
        frees the site at once. A wall it shows again inside the same window gets
        no second grace and starts the rest (Pacer.graced). A page that is no wall a
        person could finish, a plain 429 or 503, starts the rest too.

        Such a session may also load a site already cooling, once, to hand it to a
        person (Pacer.claim). When that load meets the wall, the site loads
        nothing more for it until it asks for the handoff."""
        if page.is_closed() or not page.url.startswith("http"):
            return
        paced = self.requested != before[0]
        try:
            waited = wait_out(page, lambda: self.docs.get(page), human=True)
            began = await asyncio.wait_for(waited, self.left(WAIT_OUT_S))
        except TimeoutError:
            began = False
            self.note("the page was still settling when the action's time ran out")
        site = registrable_domain(page.url)
        doc = self.docs.get(page)
        title = await title_of(page)
        blocked = challenged(doc, title)
        if paced:
            seen = {
                "blocked": blocked,
                "challenged": began,
                "status": doc.status if doc else None,
                "wall": await wall_of(page, doc),
            }
            log_outcome(site, self.via, self.caller, self.since_let_through(), seen)
        # A person who holds the session has its handoff, its last one included.
        person = self.handoff() is not None and pacer.held_left(site, self.id) > 0
        person = person or (self.may_hand_off() and finishable(doc, title))
        if blocked and person and pacer.grace(site, self.id):
            self.note(
                "%s still reads as blocked (status %s). A handoff can let a person finish it: the "
                "service holds the site for this session for %s, then leaves it alone for %s unless "
                "the handoff clears it"
                % (
                    named(site),
                    doc.status if doc else "?",
                    span(round(pacer.held_left(site, self.id))),
                    span(BLOCK_COOLDOWN_S),
                )
            )
        elif blocked:
            pacer.spend(site, self.id)  # a claimed site's rest starts now, held for no one
            pacer.block(site)
            self.note(
                "%s still reads as blocked (status %s); the service leaves it alone "
                "for %s" % (named(site), doc.status if doc else "?", span(BLOCK_COOLDOWN_S))
            )
        elif paced:
            # A claimed site that sent the load on to this one, its sign-in's say,
            # showed no wall either.
            for free in sorted({site} | self.claimed_by(page, before[0])):
                if pacer.clear_grace(free, self.id):
                    self.note(
                        "%s loaded with no wall; the service no longer holds it for this session"
                        % named(free)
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
        try:
            await self.gone_to(page, url)
        finally:
            self.load_over()

    async def gone_to(self, page, url):
        """goto()'s navigation, its load judged by after_load()."""
        before = self.mark()
        failure = None
        try:
            await page.goto(url, wait_until="load", timeout=GOTO_TIMEOUT_MS)
        except Exception as exc:
            # A refusal has its own note, and is no outcome of the site's.
            if self.refused == before[5]:
                # Masked before it is shortened, so a cut never leaves half a secret.
                failure = first_line(self.scrub(str(exc)))
                self.note("navigation failed: %s" % failure)
        if await self.failed_since(before) or self.commits == before[1]:
            # A navigation the Pacer let go that failed is the site's outcome. One
            # the Pacer refused leaves failure unset; a cooling refusal has its line.
            if failure and self.requested != before[0]:
                ms = self.since_let_through()
                log_outcome(registrable_domain(url), self.via, self.caller, ms, failed_as(failure))
            return
        await self.after_load(page, before)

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
            state = await asyncio.to_thread(kept_state, account_path(self.caller, self.account))
        elif url and not urls.refusal(url):
            state = await asyncio.to_thread(kept_state, jar_path(registrable_domain(url)))
        context = await self.context_in(browser, state)
        if self.closed:
            # Closed while the browser made it, when there was no context to close.
            await discard(context)
            raise ApiError(410, "the session was closed while it opened; open another")
        try:
            await self.adopt(context)
        except BaseException:
            # Stopped, or failed, before the context was the session's: nothing else
            # would ever close it.
            dropped(context)
            raise
        if self.closed:
            # Closed while its route went on, when the context was not yet the session's
            # for the close to find.
            self.context = None
            await discard(context)
            raise ApiError(410, "the session was closed while it opened; open another")
        page = await context.new_page()
        self.on_page(page)

    def context_in(self, browser, state):
        """A context for this session in browser, behind its Guard, holding state: a
        storage state or None."""
        return make_context(
            browser,
            proxy={"server": "socks5://127.0.0.1:%d" % self.guard.port},
            service_workers="block",
            accept_downloads=False,
            storage_state=state,
        )

    async def adopt(self, context):
        """Make context the session's, with the session's handlers on it. The route goes
        on first, so the session never holds a context whose requests it does not see."""
        await context.route("**/*", self.on_route)
        context.set_default_timeout(ACTION_TIMEOUT_MS)
        context.on("page", self.on_page)
        context.on("requestfailed", self.on_failed)
        context.on("response", self.on_response)
        self.context = context

    def alive(self):
        """Whether the session's context is in a browser that still runs: the shared
        headless one, or during a VNC handoff the headed one launched for it on
        the same driver."""
        try:
            if self.context is None or holder.browser is None or not holder.browser.is_connected():
                return False
            browser = self.context.browser
            if browser is holder.browser:
                return True
            return browser is not None and browser is self.headed and browser.is_connected()
        except Exception:
            return False

    async def move(self, browser, headed):
        """Move the session into browser, the shared headless one or, with headed, the one
        a VNC handoff launched beside it. Returns the address of the tab it was
        on, or None when that was no http page.

        The session gets a new context there, behind the same Guard, with the
        same handlers, holding the old one's cookies, local storage and
        IndexedDB, and one blank tab. Nothing is loaded. The old context is
        closed, and with it go sessionStorage, the page and what it held, its
        form's contents, its history and every other tab.

        Until the new context is made the session is where it was, so a move
        that fails or is stopped before then has changed nothing.
        """
        old, page = self.context, self.current
        if old is None:
            raise ApiError(410, "the session has no browser to move from; open another")
        url = page.url if page is not None and not page.is_closed() else ""
        url = url if url.startswith(("http://", "https://")) else None
        state = await old.storage_state(indexed_db=True)
        context = await self.context_in(browser, state)
        try:
            await self.adopt(context)
        except BaseException:
            # A task of its own, as the old context's is below. A move stopped
            # here has used its time, and a VNC view's teardown counts none for
            # this close, which waits on a browser that may not answer.
            dropped(context)
            raise
        # The old tabs are let go of before their context closes, so their
        # closing is no event of this session's.
        self.tabs, self.current, self.docs, self.fields, self.last_commit = [], None, {}, [], None
        self.swept_fields = []
        self.headed = browser if headed else None
        try:
            self.on_page(await context.new_page())
        finally:
            # The session has left the old context, so nothing else would ever
            # close it, or the cookies it holds. A task of its own: a move that
            # is stopped here cannot wait for it.
            closing = asyncio.ensure_future(discard(old))
            discarding.add(closing)
            closing.add_done_callback(discarding.discard)
        await asyncio.shield(closing)
        if not headed and url:
            self.note(
                "the session is in the headless browser again, on a blank tab, with the cookies and "
                "storage it had in the person's hands. Nothing was loaded: navigate to %s to go on "
                "from where the person finished" % one_line(url)
            )
        return url

    async def reload(self, url):
        """Load url in the current tab as a handoff's own load: the one load a VNC
        handoff makes, of the page the session was on, once it is in the headed
        browser. It waits its turn at the Pacer like any other, and its outcome
        line says via=handoff."""
        self.via = "handoff"
        try:
            await self.goto(self.page(), url)
        finally:
            self.via = "session"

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
                    return "(no snapshot: %s)" % first_line(self.scrub(str(exc)))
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
            held, self.held_back = self.held_back, 0
        else:
            notes, unsaid, held = self.notes, self.unsaid, self.held_back
        try:
            return await self.reply(snapshot, list(notes), (unsaid, held), cut)
        except BaseException:
            if drain:
                self.notes[:0] = notes
                self.unsaid += unsaid
                self.held_back += held
            raise

    async def reply(self, snapshot, notes, counts, cut):
        """state()'s reply, with the notes state() took for it and its counts: the notes
        left out, and the loads held back."""
        unsaid, held = counts
        page = self.current
        doc = self.docs.get(page) if page is not None else None
        if unsaid:
            notes.append("%d more notes were left out" % unsaid)
        if held:
            notes.append(
                "the page tried to load %d more times by itself while no action was running, and was "
                "stopped: every load counts against limits all callers share. navigate loads it again" % held
            )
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
