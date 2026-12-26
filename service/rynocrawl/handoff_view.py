"""The View interface the live and VNC views implement, the files both views' pages
load, and the views by name: view_named() finds the one the agent asks for. ENDS
names the ways a handoff ends.
"""

import abc
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, ClassVar

from aiohttp import web

from .base import ApiError
from .handoff_settings import HANDOFF_VNC

if TYPE_CHECKING:
    from .handoff import Handoff
    from .handoff_shown import Earlier
    from .session import Session


# Where each view's page and the files it loads are, beside this package.
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


# The files in STATIC_DIR that both views' pages load: the script and style they
# share, and the lockup and mark in light and dark.
PAGE_ASSETS = (
    "handoff.js",
    "handoff.css",
    "lockup-light.svg",
    "lockup-dark.svg",
    "mark-light.svg",
    "mark-dark.svg",
)


# What the person is told when the sweep before an input fails and the input is dropped.
UNCHECKED = "That %s was not passed to the page, since its fields could not be checked first. Try it again."


# How a handoff ended, as the agent's long poll reports it.
ENDS = ("completed", "abandoned", "expired", "cancelled", "failed")


class View(abc.ABC):
    """How the person sees and drives a session during a handoff. live.py and
    vnc.py each implement one, and the handoff's core drives it:

    1. refusal(), before the link is made: why this view cannot open now.
    2. open(), once, after the person's link is claimed.
    3. serve(ws), for each WebSocket the claimed page opens, one at a time.
    4. close(end), once, however the handoff ends, open() failing included. No
       input reaches the page after it. The end can still change: the core sweeps
       the page once more, and a sweep that fails ends the handoff as failed.
    5. tell(end), once the end is final, while the page's socket is still open.

    A serve() that returns with handed_back set ends the handoff as completed:
    the person said they are done.

    Every method is bounded, and close() leaves no process or task of the view's
    behind. The core closes the page's socket after tell(). The session's Guard,
    Pacer and mode apply throughout.
    """

    #: The name POST /session/handoff's view field takes.
    name: ClassVar[str]

    #: The page the door serves at /h/<id>, a file's name in static_dir. The page
    #: POSTs the link's fragment to /h/<id>/claim as {"token": ...}, opens its
    #: WebSocket at /h/<id>/ws, and may POST to /h/<id>/done to hand back.
    html: ClassVar[str | None] = None

    #: The files the page loads, served at /static/<name> with no cookie: names in static_dir.
    assets: ClassVar[tuple[str, ...]] = ()

    #: Where html and assets are.
    static_dir: ClassVar[str] = STATIC_DIR

    #: Whole directories the page loads from, served at /static/<view's name>/<key>/...:
    #: a key to a directory's path. For a library of many files, as noVNC is.
    trees: ClassVar[dict[str, str]] = {}

    #: The largest message the page's WebSocket may send, in bytes.
    msg_max: ClassVar[int] = 16 * 1024

    #: Whether the person sees the browser's own window, its address bar and tab
    #: titles with the page, as the VNC view shows them. A secret is looked for
    #: there too.
    chrome: ClassVar[bool] = False

    def __init__(self, session: "Session", sweep: Callable[[], Awaitable[None]]):
        self.session = session
        # The core's secret sweep: every password and one-time-code field the
        # session's pages hold, masked. Awaited before each relayed click or
        # Enter, and by the core at the end.
        self.sweep = sweep
        # When the person last clicked, typed or moved: the idle limit counts from it.
        self.last_input = time.monotonic()
        # Set by serve() when the person says they are done.
        self.handed_back = False
        # Set by the core when the view was claimed from the address that asked
        # for the handoff: what a person had typed by then. The view shows none
        # of it where the agent's own screenshot is refused for it, and the
        # person's copy keeps to the agent's copy rule.
        self.earlier: Earlier | None = None
        # What say() was given and the person's page has not been sent.
        self.notes: deque[str] = deque(maxlen=16)

    def say(self, text: str) -> None:
        """Have serve() show the person text, once however often it is said meanwhile."""
        if text not in self.notes:
            self.notes.append(text)

    @classmethod
    def refusal(cls, replacing: "Handoff | None" = None) -> str | None:
        """Why a handoff with this view cannot start now, in words for the agent, or None.
        replacing is the session's own unclaimed handoff, which the new one ends: it
        holds nothing the new one would need, and does not count."""
        return None

    @abc.abstractmethod
    async def open(self) -> None:
        """Make the view ready for the person. Raises ApiError when it cannot."""

    @abc.abstractmethod
    async def serve(self, ws: web.WebSocketResponse) -> None:
        """Carry one WebSocket from the claimed page until it closes, setting last_input."""

    @abc.abstractmethod
    async def close(self, end: str) -> None:
        """End the view, end being one of ENDS. Safe to call more than once. Raises when
        the person's input may still reach the page."""

    async def tell(self, end: str) -> None:
        """Tell the person's page how the handoff ended. This tells it nothing: a page that
        hands back at the door has the end in the door's answer."""
        return None

    @abc.abstractmethod
    def url(self) -> str | None:
        """The URL the person is on, for the agent's note, or None."""


# -- the views ----------------------------------------------------------------------


# The views this build has, by name. view_named() imports live.py or vnc.py the
# first time its view is asked for, and finds the View the module defines.
VIEWS: dict[str, type[View]] = {}


def register(cls):
    """Add a view under its name, in place of the module's own. A test's stand-in does."""
    VIEWS[cls.name] = cls
    return cls


# The modules that hold a view, by the view's name.
VIEW_MODULES = {"live": "live", "vnc": "vnc"}


def view_named(name, replacing=None):
    """The view POST /session/handoff asked for, or an ApiError that says why not.
    replacing is refusal()'s."""
    if name not in VIEW_MODULES:
        raise ApiError(400, "`view` is %s" % " or ".join(VIEW_MODULES))
    if name == "vnc" and not HANDOFF_VNC:
        raise ApiError(
            409, "the VNC view is off in this service (HANDOFF_VNC); the live view is `live`", code="VIEW_OFF"
        )
    if name not in VIEWS:
        module = "%s.%s" % (__package__, VIEW_MODULES[name])
        try:
            __import__(module)
        except ModuleNotFoundError as exc:
            if exc.name != module:  # the view is there, and something it needs is not
                raise
        for found in View.__subclasses__():
            if found.__module__ == module and getattr(found, "name", None) == name:
                VIEWS[name] = found
    cls = VIEWS.get(name)
    if cls is None:
        raise ApiError(501, "this build has no %s view" % name, code="VIEW_MISSING")
    why = cls.refusal(replacing)
    if why:
        raise ApiError(409, why, code="VIEW_REFUSED")
    return cls
