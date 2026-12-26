"""The parts of Playwright this service uses that are outside its API.

An upgrade can move or rename any of them without notice, so nothing else in the
service touches an attribute of Playwright's that starts with an underscore.
missing() names each one that is gone. `service.py --smoke` calls it, so an
image with a Playwright that moved one does not build.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from playwright.async_api import Playwright


def driver_pid(manager: Any) -> int | None:
    """The pid of Playwright's driver, the process a launched browser runs under. None
    when the manager, a camoufox AsyncCamoufox, has not started one yet."""
    try:
        return manager._connection._transport._proc.pid
    except AttributeError:
        return None


def driver_end(manager: Any) -> asyncio.Future | None:
    """The future Playwright settles, with an error, when its driver ends without being
    asked to. None when the manager has not started one yet."""
    try:
        return manager._connection._transport.on_error_future
    except AttributeError:
        return None


def report_closed(browser: Any) -> None:
    """Have a browser report itself disconnected, as Playwright does when its driver says
    that the browser has closed. A driver that was killed says nothing."""
    browser._impl_obj._on_close()


def playwright_of(browser: Any) -> Playwright:
    """The Playwright a browser was launched on. camoufox's manager keeps no name for
    it, and a browser's type does."""
    return Playwright(browser.browser_type._impl_obj._playwright)


def landing(download: Any) -> str | None:
    """The file the browser is writing a download to, or None when it does not say.

    The API gives a download's path once it has ended. The artifact beneath it
    carries the path from the start, which is the one way to see the file grow."""
    try:
        return download._impl_obj._artifact.absolute_path or None
    except AttributeError:
        return None


def missing(manager: Any, browser: Any, download: Any) -> list[str]:
    """Which functions here no longer work with the Playwright installed, each with what
    it is for. Give it a launched manager, its browser and a download from it."""

    def works(check: Callable[[], object]) -> bool:
        try:
            return bool(check())
        except (AttributeError, TypeError):
            return False

    checks: dict[str, Callable[[], object]] = {
        "driver_pid: killing a stuck browser": lambda: driver_pid(manager),
        "driver_end: noticing a driver that was killed": lambda: asyncio.isfuture(driver_end(manager)),
        "report_closed: relaunching after it": lambda: callable(browser._impl_obj._on_close),
        "playwright_of: launching the VNC view's browser": lambda: playwright_of(browser).firefox.name,
        "landing: stopping a download over FILE_MAX_BYTES": lambda: landing(download),
    }
    return [what for what, check in checks.items() if not works(check)]
