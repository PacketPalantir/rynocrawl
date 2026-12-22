"""The screenshot a scrape asks for: the window or the whole page, shrunk to the
browser's screen and cut at its limits.
"""

import asyncio

from .base import log, megabytes, whole


# The tallest full-page screenshot, in pixels. A taller page is cut at it.
# Firefox takes none taller than 32767.
SCREENSHOT_MAX_HEIGHT = whole("SCREENSHOT_MAX_HEIGHT", 16000, 1, 32767)


# The largest screenshot a scrape returns, as JPEG. A larger one is left out.
SCREENSHOT_MAX_BYTES = whole("SCREENSHOT_MAX_BYTES", 10 * 1024 * 1024, 1, 2**40)


# Seconds a screenshot may take, within its request's deadline. GET / reports it
# as shotS.
SHOT_S = 20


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
