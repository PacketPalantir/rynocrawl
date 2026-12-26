"""The human handoff: a person finishes, in their own browser, what an agent's
session cannot, such as a CAPTCHA, and hands the session back.

The agent asks for one on a session it holds, and the person opens a link to
the handoff port. They see the session one of two ways, each a View:

  live   the session's own tab, streamed to the person's page, with their
         clicks and keys relayed into it. In every image.
  vnc    the session moved into a headed browser on an X server of its own,
         reached through noVNC. Only in the -vnc image, built with
         --build-arg VNC=on, and only with HANDOFF_VNC on.

This module holds a handoff's life: its link, its claim, its limits and how it
ends. Its parts are modules of their own:

  handoff_settings.py  the settings, and the checks that stop the service at start
  handoff_view.py      the View interface the two views implement
  handoff_sweep.py     the secret sweep, which masks what the person types
  handoff_shown.py     whether a secret the agent typed shows on the page, and what a
                       person typed before a claim from the agent's own address
  handoff_jar.py       the cookies of a wall the person cleared, kept in the site's jar

handoff_port.py is the door the person's browser comes through, and
session_port.py the agent's side. With no HANDOFF_PORT the service is what it
was. A bad value stops the service at start, naming the setting.

What stands between a link and the session:

  - The link's token is 32 random bytes, kept here only as its sha256, and
    spent by the first claim. It opens one handoff of one session.
  - The claim gives the claiming browser a cookie, kept the same way and bound
    to the address that claimed. Nothing else opens the view.
  - Every way a handoff ends forgets the token and the cookie, closes the
    view's socket, and closes the port when no other handoff is live.
  - HANDOFF_SOURCES names only the devices people use. The service refuses to
    start when it overlaps UNATTENDED_CALLERS, and the address that asked for
    a handoff may not claim it when its session browses only or it runs
    unattended: such an agent would otherwise take the person's place. Behind
    a TLS proxy every claim comes from the proxy, and neither check can tell
    who claims, so HANDOFF_BROWSE_POSTS is refused with HANDOFF_TLS off.
  - A session has HANDOFFS_PER_SESSION handoffs in its life, one at a time. A
    new one asked for while a link is unclaimed replaces that link.
  - While one is live the agent is locked out (session_port answers 409), so
    what a person types is read by nobody until sweep() has masked it.
"""

import asyncio
import contextlib
import functools
import hashlib
import hmac
import re
import secrets
import time
from typing import Any, Protocol

from aiohttp import web

from .base import ApiError, log, log_line, registrable_domain
from .browser import jar_path
from .loading import challenged, finishable, title_of
from .outcomes import (
    HandoffLine,
    handoff_result,
    log_handoff,
    log_handoff_outcome,
    token,
    wall_of,
)
from .pacing import pacer
from .handoff_settings import (
    HANDOFF_PORT,
    HANDOFF_URL,
    HANDOFF_SOURCES,
    HANDOFF_CALLERS,
    HANDOFF_VNC,
    HANDOFF_BROWSE_POSTS,
    HANDOFF_TLS,
    HANDOFF_TLS_CERT,
    HANDOFF_TLS_KEY,
    HANDOFF_OPEN_S,
    HANDOFF_IDLE_S,
    HANDOFF_TTL_S,
    HANDOFF_VNC_MAX,
)
from .handoff_view import PAGE_ASSETS, VIEWS, VIEW_MODULES, View, view_named
from .handoff_sweep import SWEEP_S, UNSWEPT, Typed, still_focused, sweep, swept, watch_focus
from .handoff_shown import EARLIER_REFUSAL, SHOWN_REFUSAL, Earlier, shows_earlier, shows_secret
from .handoff_jar import merge_jar, wall_cookies

# The names the rest of the service reads as handoff.<name> and this module does
# not use itself. Each is defined in one of the modules imported above. A test
# that changes one for the readers of handoff.<name> changes it here. The module
# that defines it reads its own. HANDOFF_VNC is read here by a test alone:
# handoff_view.py imports it from handoff_settings.
__all__ = [
    "HANDOFF_PORT",
    "HANDOFF_SOURCES",
    "HANDOFF_CALLERS",
    "HANDOFF_VNC",
    "HANDOFF_TLS",
    "HANDOFF_TLS_CERT",
    "HANDOFF_TLS_KEY",
    "HANDOFF_VNC_MAX",
    "PAGE_ASSETS",
    "VIEWS",
    "VIEW_MODULES",
    "view_named",
    "SWEEP_S",
    "Typed",
    "still_focused",
    "watch_focus",
]


# -- one handoff --------------------------------------------------------------------


# How many handoffs one session may have in its life.
HANDOFFS_PER_SESSION = 3


# The states a handoff is live in: its link made and unclaimed, then claimed.
LIVE = ("pending", "open")


# How often a handoff's limits, and what its tabs show, are looked at.
WATCH_S = 0.5


# How long a view may take to open, and to close.
VIEW_OPEN_S = 60


VIEW_CLOSE_S = 30


# How long a socket is given to close, and a view's serve() to return after it.
SOCKET_CLOSE_S = 5


# The longest reason an agent may give, which the person's page shows as text.
REASON_MAX = 500


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def digest(secret):
    """What is kept of a token or a cookie: its sha256, so nothing read from memory
    or a core file opens a handoff.

    A caller's token or cookie may hold half a surrogate pair, which is no
    text UTF-8 can write. It is hashed as it stands and matches nothing, so it
    is refused as any wrong token is, and counted as one."""
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


class Listener(Protocol):
    """The handoff port, as the core uses it. handoff_port.py sets `listener`."""

    async def up(self) -> None: ...

    def settle(self) -> None: ...


listener: Listener | None = None


# The live handoffs, by the id in their link. An ended one is not here, so its
# link, its cookie and its socket's path all answer as ones that never were.
handoffs: dict[str, "Handoff"] = {}


# Every handoff each open session has had, oldest first, by the session's id.
history: dict[str, list["Handoff"]] = {}


class Handoff:
    """One handoff of one session: pending until its link is claimed, open while the
    person holds it, then one of ENDS."""

    def __init__(self, session, view, reason, asker=None, unattended=False):
        self.id = secrets.token_urlsafe(16)
        self.asker = asker  # the address the agent asked from
        self.unattended = unattended  # that address is one nobody watches
        self.session = session
        self.view_type = view
        self.view: View | None = None
        self.reason = reason
        self.state = "pending"
        self.made = time.monotonic()
        self.claimed: float | None = None
        self.ready: float | None = None  # when the view finished opening: the idle clock starts here
        self.finished: float | None = None
        self.token: str | None = None  # the link token's sha256, until it is claimed or revoked
        self.cookie: str | None = None  # the cookie's sha256, from the claim until the end
        self.address: Any = None  # the address that claimed
        self.socket: web.WebSocketResponse | None = None
        self.serving = asyncio.Lock()  # one socket is served at a time
        self.opening = asyncio.Lock()  # held while the view opens, so it is never closed mid-open
        self.changed = asyncio.Event()
        self.ending: asyncio.Future | None = None
        self.watch: asyncio.Task | None = None
        self.site: str | None = None  # the walled site it was asked for, or None
        self.on: str = "-"  # the site of the page it was asked on, walled or not
        self.replaced = False  # ended for a new link: the next handoff keeps the site's hold
        self.seen: dict | None = None  # the page at the end, as an outcome line reads one
        self.own_mode: str | None = None  # the session's mode, while the handoff changed it
        self.loads = session.requested
        self.last_url: str | None = None
        self.error: str | None = None  # why it failed, in words for the agent

    # -- what it is --------------------------------------------------------

    @property
    def live(self):
        """Pending or open, its teardown included: the agent stays out until it is over."""
        return self.state in LIVE

    def ends_in(self, now=None):
        """Seconds until the limit that would end it next, as things stand."""
        now = time.monotonic() if now is None else now
        left = self.made + HANDOFF_TTL_S - now
        if self.state == "pending":
            left = min(left, self.made + HANDOFF_OPEN_S - now)
        elif self.state == "open" and self.ready is not None:
            left = min(left, self.touched() + HANDOFF_IDLE_S - now)
        return max(0.0, left)

    def lasts_for(self, now=None):
        """Seconds until HANDOFF_TTL_S ends it, whatever the person does."""
        now = time.monotonic() if now is None else now
        return max(0.0, self.made + HANDOFF_TTL_S - now)

    def touched(self):
        """When the person last did anything, the view's opening included: a view takes up
        to VIEW_OPEN_S to open, the VNC view about 25 s, and none of it is idle time."""
        seen = self.view.last_input if self.view is not None else 0.0
        return max(seen, self.ready or self.claimed or self.made)

    def described(self):
        """What the agent is told of it. Never the link, which only the reply that made it carries."""
        out = {"state": self.state, "view": self.view_type.name, "left": handoffs_left(self.session)}
        if self.live:
            now = time.monotonic()
            # Until the limit that ends it next, and until the last of them.
            out["expiresS"] = int(self.ends_in(now))
            out["endsS"] = int(self.lasts_for(now))
        else:
            out["heldS"] = int((self.finished or self.made) - (self.claimed or self.finished or self.made))
            if self.error:
                out["error"] = self.error
        return out

    def notify(self):
        """Wake every long poll: the state changed."""
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    async def wait(self, seconds):
        """Return when the state changes, or after seconds, or at once if it has ended."""
        if not self.live or seconds <= 0:
            return
        changed = self.changed
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), seconds)

    # -- the person's side -------------------------------------------------

    def takes(self, link_token):
        """Whether link_token is this handoff's unspent link token."""
        return (
            self.state == "pending"
            and self.ending is None
            and self.token is not None
            and hmac.compare_digest(digest(link_token), self.token)
        )

    def typed_before(self):
        """Whether a person may have typed in this session before this handoff: one typed on
        a page of it, or held it in an earlier handoff and its fields are still unread."""
        s = self.session
        held = any(h is not self and h.claimed is not None for h in history.get(s.id, ()))
        return bool(s.typed_urls) or (held and s.unswept)

    def asked_from(self, address):
        """Whether address is the one the agent asked for this handoff from."""
        return self.asker is not None and hmac.compare_digest(str(address), str(self.asker))

    def agents_own(self, address):
        """Whether a claim from address would be the agent's own, where the agent gains
        by it. The link goes to the agent, which shares an address with the
        person when both are on one machine. An agent with a token that acts
        gains nothing by claiming: its view is held to the agent's own
        screenshot and copy rules for what a person typed before the claim
        (Earlier). One that browses only would gain the person's posts
        (HANDOFF_BROWSE_POSTS), and one nobody watches has no person beside it
        to claim at all."""
        return self.asked_from(address) and (
            self.session.mode == "browse" or self.own_mode == "browse" or self.unattended
        )

    def holds(self, cookie):
        """Whether cookie is the one this handoff's claim set, and it is still open."""
        return (
            self.state == "open"
            and self.ending is None
            and self.cookie is not None
            and hmac.compare_digest(digest(cookie), self.cookie)
        )

    async def claim(self, address):
        """Spend the link for the browser at address, and open the view. Returns the
        cookie's value, which only that browser is ever given.

        The token is gone before the first await, so of two claims the first wins
        and the second finds nothing to take."""
        self.token = None
        value = secrets.token_urlsafe(32)
        self.cookie = digest(value)
        self.address = address
        self.claimed = time.monotonic()
        self.state = "open"
        s = self.session
        if HANDOFF_BROWSE_POSTS and s.mode == "browse":
            # The person's own form posts go through while they hold it. The
            # agent is locked out throughout, and _finish() puts the mode back.
            self.own_mode, s.mode = s.mode, "act"
        failure: Exception | None = None
        async with self.opening:
            if self.ending is None:
                self.view = self.view_type(s, functools.partial(sweep, s))
                # Every password field the page holds is watched from here on,
                # before the person can switch one to show what they type. The
                # person has typed nothing yet, so a page that cannot be read
                # now costs nothing: each click's sweep, and the end's, follow.
                # What was typed in an earlier handoff is another matter, when
                # the claim may be the agent's: it must be read to be withheld.
                # A view with a browser of its own loads the page again there and
                # looks at every frame itself, a challenge's included.
                read = True
                try:
                    await sweep(s)
                except Exception:
                    read = False
                try:
                    if self.asked_from(address):
                        if not read and not self.view_type.chrome and self.typed_before():
                            raise ApiError(409, UNSWEPT)
                        # The agent's own address: what a person typed before
                        # now, as the sweep has it.
                        self.view.earlier = await Earlier.at_claim(s)
                    # Strict for the page as it is; see begin() for a view that moves it.
                    chrome = self.view_type.chrome
                    why = await withheld(s, self.view.earlier, strict=not chrome, chrome=chrome)
                    if why is not None:
                        raise ApiError(409, why)
                    await asyncio.wait_for(self.view.open(), VIEW_OPEN_S)
                    self.ready = time.monotonic()
                except Exception as exc:
                    failure = exc
        if failure is not None:
            log.warning("handoff of session %s: the view did not open: %s", s.tag, log_line(failure))
            said = str(failure) if isinstance(failure, ApiError) else "the view could not be opened"
            self.error = "the %s view did not open: %s" % (self.view_type.name, said)
            await self.end("failed")
            status = failure.status if isinstance(failure, ApiError) else 502
            raise ApiError(status, "The handoff could not be opened, and has ended: %s." % said)
        if not self.live or self.ending is not None:
            raise ApiError(409, "The handoff ended while it was opening. Ask for a new link.")
        log.info("handoff of session %s opened from %s after %ds", s.tag, address, self.claimed - self.made)
        self.notify()
        return value

    async def serve(self, ws):
        """Give the view one WebSocket of the claimed page. A second one, from a reload,
        closes the first and waits for the view to let go of it. A socket the handoff
        ends over stays open until its end is known, so the view can tell the page
        how it ended: a closing sweep that fails ends it as failed."""
        old, self.socket = self.socket, ws
        if old is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(old.close(code=4001, message=b"opened again"), SOCKET_CLOSE_S)
        handed = ending = False
        async with self.serving:
            try:
                if (
                    self.socket is ws
                    and self.state == "open"
                    and self.ending is None
                    and self.view is not None
                ):
                    await self.view.serve(ws)
            except Exception as exc:
                log.warning("handoff of session %s: the view stopped: %s", self.session.tag, log_line(exc))
            finally:
                handed = self.view is not None and self.view.handed_back and self.live
                ending = self.ending is not None and self.socket is ws
                if not handed and not ending:
                    await self._let_go(ws)
        if handed:
            await self.end("completed")
        elif self.ending is not None:
            await asyncio.shield(self.ending)
        if handed or ending:
            await self._let_go(ws)

    async def _let_go(self, ws):
        """Close one socket of the person's page, and forget it."""
        if self.socket is ws:
            self.socket = None
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(), SOCKET_CLOSE_S)

    # -- its limits --------------------------------------------------------

    def overdue(self, now):
        """How it should end now, or None while it may go on."""
        if not self.session.alive():
            return "failed"
        if now - self.made >= HANDOFF_TTL_S:
            return "expired"
        if self.state == "pending" and now - self.made >= HANDOFF_OPEN_S:
            return "expired"
        if self.state == "open" and self.ready is not None and now - self.touched() >= HANDOFF_IDLE_S:
            return "abandoned"
        return None

    async def watching(self):
        """End the handoff at the first of its limits, or when its browser is gone. A watch
        that fails ends the handoff as failed: none goes on with nothing to hold
        it to its limits."""
        try:
            while self.live and self.ending is None:
                end = await self.due()
                if end is not None:
                    await self.end(end)
                    return
                await asyncio.sleep(min(WATCH_S, max(0.05, self.ends_in())))
        except Exception as exc:
            log.warning("handoff of session %s: its watch failed: %s", self.session.tag, log_line(exc))
            self.error = self.error or "the service lost track of the handoff's limits"
            await self.end("failed")

    async def due(self):
        """How the handoff should end now, by its limits and by what its tabs show, or None."""
        end = self.overdue(time.monotonic())
        if end == "failed":
            self.error = "the session's browser was gone"
        elif end is None and self.state == "open":
            earlier = self.view.earlier if self.view is not None else None
            why = await withheld(self.session, earlier, strict=False, chrome=self.view_type.chrome)
            if why is not None:
                # The page brought it into view under the person: the stream stops.
                end, self.error = "failed", why
        return end

    # -- its end -----------------------------------------------------------

    async def end(self, end):
        """End it as end, one of ENDS, and return once nothing of it is left. The first
        call decides how it ended, and a later one waits for the same teardown.

        The token and the cookie are forgotten before the first await, so no
        request that arrives during the teardown opens anything."""
        if self.ending is None:
            if not self.live:
                return
            self.token = self.cookie = None
            handoffs.pop(self.id, None)
            self.ending = asyncio.ensure_future(self._finish(end))
        # Shielded: a caller that is stopped must not stop the teardown.
        await asyncio.shield(self.ending)

    async def _finish(self, end):
        """The teardown. It fails closed on the sweep: a closing sweep that fails ends the
        handoff as failed, whatever end it was asked for, and while the last one
        has failed the session is unswept, so the agent is answered nothing of
        its pages until a sweep succeeds (session_port.swept_or_refused).

        The pages are withheld, where they could have been blanked instead.
        Blanking needs the browser to act on a tab that has just failed to
        answer, and throws away the page the handoff was for. Withholding needs
        nothing of the browser, and the session goes on from the same page once
        it can be read."""
        s = self.session
        cleared = False
        # Until the last sweep says otherwise: a teardown that stops short of it
        # has not read what the person typed.
        unswept = self.view is not None
        early = False  # the sweep before the view closed failed
        try:
            async with self.opening:
                view = self.view
                if view is not None:
                    with contextlib.suppress(Exception):
                        self.last_url = view.url()
                    if not s.closed:
                        # While the fields the person typed into are still there.
                        if not await self._swept():
                            early, end = True, "failed"
                        cleared = await self._keep_clearance()
                    # Nothing the person does reaches the page from here on.
                    try:
                        await asyncio.wait_for(view.close(end), VIEW_CLOSE_S)
                    except Exception as exc:
                        log.warning("handoff of session %s: the view did not close: %s", s.tag, log_line(exc))
                        # Its socket may still carry input, which the last sweep must follow.
                        await self._hang_up()
            if view is not None and not s.closed and s.alive():
                # Again, for a key that arrived between the sweep and the close.
                unswept = not await self._swept()
        except Exception as exc:  # the teardown goes on: the state below must be reached
            log.warning("handoff of session %s: its teardown failed: %s", s.tag, log_line(exc))
        finally:
            if unswept and not s.closed:
                s.unswept = True
                end, self.error = "failed", self.error or UNSWEPT
            elif early:
                self.error = self.error or (
                    "a check of the page's fields for what the person typed failed as the handoff "
                    "ended; the one after it succeeded"
                )
            if self.own_mode is not None:
                s.mode, self.own_mode = self.own_mode, None
            # However it ended: what the person copied is not the agent's to paste.
            s.clipboard = ""
            try:
                await self._tell(end)
            finally:
                self._settle(end, cleared)

    async def _swept(self):
        """Run a closing sweep. False when it failed, which sweep() has logged."""
        try:
            await sweep(self.session)
        except Exception:
            return False
        return True

    async def _tell(self, end):
        """Have the view tell the person's page how it ended, once no sweep can change
        that, then close the page's socket."""
        if self.view is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.view.tell(end), SOCKET_CLOSE_S)
        await self._hang_up()

    async def _hang_up(self):
        """Close the person's socket and wait for the view to let go of it."""
        ws = self.socket
        if ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(code=1000, message=b"the handoff ended"), SOCKET_CLOSE_S)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SOCKET_CLOSE_S):
                async with self.serving:
                    pass

    async def _keep_clearance(self):
        """Whether the wall the handoff was asked for is gone. When it is, the wall's own
        cookies for the site go into the site's jar, so a scrape starts cleared."""
        s = self.session
        page = s.current
        if self.site is None or page is None or page.is_closed():
            return False
        try:
            if registrable_domain(page.url) != self.site:
                return False
            doc = s.docs.get(page)
            walled = challenged(doc, await asyncio.wait_for(title_of(page), SOCKET_CLOSE_S))
            wall = await asyncio.wait_for(wall_of(page, doc), SOCKET_CLOSE_S)
            self.seen = {"wall": wall, "status": doc.status if doc is not None else None}
            if walled:
                return False
            cookies = wall_cookies(await asyncio.wait_for(s.context.cookies(), SOCKET_CLOSE_S), self.site)
            if cookies:
                await asyncio.to_thread(merge_jar, jar_path(self.site), cookies)
                log.info(
                    "handoff of session %s: %d wall cookie%s kept in %s's jar",
                    s.tag,
                    len(cookies),
                    "" if len(cookies) == 1 else "s",
                    token(self.site),
                )
        except Exception as exc:
            log.warning("handoff of session %s: the jar was not written: %s", s.tag, log_line(exc))
            return False
        return True

    def _settle(self, end, cleared):
        """The last of the teardown, with no await: the clocks, the lines, the state."""
        s = self.session
        now = self.finished = time.monotonic()
        if self.watch is not None and self.watch is not asyncio.current_task():
            self.watch.cancel()
        # A handoff's time is the person's, and does not count against the
        # session's SESSION_MAX_S or its idle limit.
        s.opened += now - self.made
        s.used = now
        lasted = (now - self.made) * 1000
        # A page that was never walled has no wall left: handed, once a person opened it.
        result = handoff_result(self.claimed is not None, self.site is not None and not cleared)
        if self.site is not None:
            # The wall's own closing line, and the site's rest: none when the
            # page is clear, and from now when it is not. A link replaced by a
            # new one leaves the hold to the handoff that follows.
            log_handoff_outcome(self.site, s.caller, lasted, result, self.seen)
            if not self.replaced:
                pacer.release(self.site, s.id, cleared)
        waited = ((self.claimed or now) - self.made) * 1000
        log_handoff(
            HandoffLine(
                self.on, s.caller, self.view_type.name, end, result, waited, s.requested - self.loads, lasted
            )
        )
        if not s.closed:
            # Masked before it is cut, so a cut never leaves half a secret.
            where = (
                " The person was last on %s." % s.scrub(CONTROL.sub(" ", self.last_url))[:300]
                if self.last_url
                else ""
            )
            s.note("the handoff ended: %s.%s" % (end, where))
        self.state = end
        self.notify()
        if listener is not None:
            listener.settle()


# -- every handoff ------------------------------------------------------------------


def latest(session):
    """The session's last handoff, live or ended, or None."""
    past = history.get(session.id)
    return past[-1] if past else None


def live_for(session):
    """The handoff a person holds session through, pending or open, or None."""
    h = latest(session)
    return h if h is not None and h.live else None


def any_live():
    return any(h.live for past in history.values() for h in past)


def live_handoffs(view=None):
    """The live handoffs, or those of one view by its name, for a view's refusal() to count."""
    return [
        h for past in history.values() for h in past if h.live and (view is None or h.view_type.name == view)
    ]


def handoffs_left(session):
    return max(0, HANDOFFS_PER_SESSION - len(history.get(session.id, ())))


def typed_into(session):
    """Whether a person has opened a handoff of session, or a sweep watches a field of it.
    From then on the sweep runs before each of the agent's actions and before
    each action's reply."""
    held = session.swept_fields or session.typed_urls
    claimed = any(h.claimed is not None for h in history.get(session.id, ()))
    return bool(held or swept.get(session.id) or claimed)


async def withheld(session, earlier, strict, chrome=False):
    """Why a view may not show session's tabs now, or None. A tab shows a secret the
    agent typed (SHOWN_REFUSAL). Or the view was claimed from the agent's own
    address, and a tab shows what a person typed before the claim, earlier,
    where the agent's own screenshot is refused for it (EARLIER_REFUSAL). With
    no secret in the session, and nothing noted at the claim, this asks the
    page nothing. strict and chrome are shows_secret()'s: chrome is the view's."""
    if not session.secrets and not earlier:
        return None
    if await shows_secret(session, strict, chrome):
        return SHOWN_REFUSAL
    if await shows_earlier(session, earlier, strict, chrome):
        return EARLIER_REFUSAL
    return None


def cleaned_reason(reason):
    """The agent's reason as the person's page may show it: one line of text, or None."""
    if reason is None:
        return None
    if not isinstance(reason, str) or len(reason) > REASON_MAX:
        raise ApiError(
            400, "`reason` is a line of at most %d characters, for the person to read" % REASON_MAX
        )
    return CONTROL.sub(" ", reason).strip() or None


def unclaimed(session):
    """The session's live handoff, which a new link may replace, or None. One whose link a
    person has opened is theirs: a 409."""
    current = live_for(session)
    if current is not None and current.state == "open":
        raise ApiError(
            409,
            "a person has this session's handoff open; wait for it, or cancel it first",
            code="HANDOFF_LIVE",
            handoff=current.described(),
        )
    return current


async def port_up(port, session, h):
    """Open port, the handoff's Listener, for h, a handoff of session just listed. Raises
    when it cannot open, and when h has ended meanwhile."""
    try:
        await port.up()
    except Exception as exc:
        handoffs.pop(h.id, None)
        if h in history.get(session.id, ()):  # a close meanwhile forgot them all
            history[session.id].remove(h)
        log.warning("the handoff port could not open: %s", log_line(exc))
        raise ApiError(503, "the handoff port could not open; the service's log says why") from None
    # A close or a cancel takes no lock, so either can have ended it while the port
    # opened. A hold taken now would outlast it, with no end left to release it.
    if session.closed:
        raise ApiError(410, "the session was closed; open another")
    if not h.live:
        raise ApiError(409, "the handoff was cancelled while it started; ask for another")


async def begin(session, view, reason, asker=None, unattended=False):
    """Start a handoff of session with view, a View's class, asked for from the address
    asker, which nobody watches when unattended. Returns (the handoff, its link).

    Called holding the session's lock, so no action is in hand and no second
    handoff starts beside it. The link is returned here and kept nowhere."""
    if HANDOFF_URL is None or listener is None:
        raise ApiError(501, "the handoff is off: this service has no HANDOFF_PORT", code="HANDOFF_OFF")
    unclaimed(session)
    if not handoffs_left(session):
        raise ApiError(
            429,
            "this session has had its %d handoffs; close it and open another" % HANDOFFS_PER_SESSION,
            code="HANDOFF_LIMIT",
        )
    # A view with a browser of its own loads the page again there, and looks at every
    # frame before it shows a pixel (Vnc.clear_to_show). A frame that only the
    # headless browser cannot read, a challenge's, is no reason to refuse it.
    if await shows_secret(session, strict=not view.chrome, chrome=view.chrome):
        raise ApiError(
            409, SHOWN_REFUSAL + "; leave the page, or clear the field, first", code="SECRET_SHOWN"
        )
    on, site = await walled_site(session)
    # Asked again after those awaits, which the session's lock does not cover: the
    # person may have opened the old link meanwhile, and it is theirs now.
    current = unclaimed(session)
    if current is not None:
        # The old link dies with its handoff. Its site's hold goes on to the new
        # one when that is for the same walled site. Otherwise the old one's end
        # releases it, as any end does.
        current.replaced = current.site is not None and current.site == site
        await current.end("cancelled")
    try:
        if session.closed:
            # Its close has forgotten its handoffs, and would never end this one.
            raise ApiError(410, "the session was closed; open another")
        h = Handoff(session, view, reason, asker, unattended)
        # What the agent copied is not the person's to paste. The agent is out from here on.
        session.clipboard = ""
        link_token = secrets.token_urlsafe(32)
        h.token = digest(link_token)
        h.on, h.site = on, site
        # Asked again, with no await between the answer and the handoff taking its
        # place: view_named() asked before this call's awaits, and two requests that
        # both passed there would both start. A view counts the live handoffs
        # (live_handoffs), and this one is counted from the next line on.
        why = view.refusal()
        if why:
            raise ApiError(409, why, code="VIEW_REFUSED")
        history.setdefault(session.id, []).append(h)
        handoffs[h.id] = h
        await port_up(listener, session, h)
    except BaseException:
        if current is not None and current.replaced:
            # No handoff takes the hold over. It ends as the old one's end would have.
            pacer.release(current.site, session.id, False)
        raise
    if h.site is not None:
        # Only this session loads the walled site until the handoff ends. An agent
        # that asked after its grace ran out gets the hold late. A site held for
        # another session stays that session's, and refuses the person's loads.
        until = h.made + HANDOFF_TTL_S
        if not pacer.hold_for(h.site, session.id, until):
            pacer.hold_late(h.site, session.id, until)
    h.watch = asyncio.ensure_future(h.watching())
    log.info("handoff of session %s asked: view %s, %s", session.tag, view.name, h.site or "no wall")
    return h, "%s/h/%s#%s" % (HANDOFF_URL.origin, h.id, link_token)


async def walled_site(session):
    """(the site of the session's page, or "-"; that site again when the page reads as a
    bot wall's, else None). A rate limit, or a site that is down, is no wall: a person
    cannot get past it, so a handoff holds nothing for it."""
    page = session.current
    if page is None or page.is_closed() or not page.url.startswith("http"):
        return "-", None
    try:
        site = registrable_domain(page.url) or "-"
        doc, title = session.docs.get(page), await asyncio.wait_for(title_of(page), SOCKET_CLOSE_S)
        if challenged(doc, title) and finishable(doc, title):
            return site, site
    except Exception:  # a page that cannot be read is no wall anyone can name
        return "-", None
    return site, None


async def close_for(session):
    """End the session's handoff, if one is live, and forget every handoff it had.
    Called as the session closes, before its context does."""
    current = live_for(session)
    if current is not None:
        await current.end("cancelled")
    for h in history.pop(session.id, ()):
        handoffs.pop(h.id, None)
    swept.pop(session.id, None)
