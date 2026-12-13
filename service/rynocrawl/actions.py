"""What a caller can do in a session, one action at a time, typing a secret from
its vault included.
"""

import base64
import random
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from .base import ApiError, first_line, log, valid_url
from .pacing import MAX_QUEUE_MS
from .loading import title_of
from .guard import is_hostname
from .session import ACTION_TIMEOUT_MS, NAV_TIMEOUT_MS


TYPE_MAX = 2000


TYPE_KEYS_MAX = 200  # longer text is pasted, as a person would paste it


KEY = re.compile(r"[A-Za-z0-9+]{1,32}|[ -~]")


# type_secret. A secret goes only to https; the tests add http for their
# fixture site. It goes only into a text-like input or a textarea, and a value
# shorter than SECRET_MIN cannot be masked without masking ordinary text.
SECRET_SCHEMES: tuple[str, ...] = ("https",)


SECRET_INPUTS = ("text", "password", "email", "tel", "number", "search", "url")


SECRET_MIN = 4


SECRET_MAX = 1000


ACTIONS: dict[str, Callable[..., Awaitable[dict]]] = {}


def action(name):
    def register(fn):
        ACTIONS[name] = fn
        return fn

    return register


def text_arg(body, key, limit):
    v = body.get(key)
    if not isinstance(v, str) or not v or len(v) > limit:
        raise ApiError(400, "`%s` must be a string of 1 to %d characters" % (key, limit))
    return v


def int_arg(body, key, default, lo, hi):
    v = body.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ApiError(400, "`%s` must be an integer from %d to %d" % (key, lo, hi))
    return v


@action("navigate")
async def act_navigate(s, body):
    url = body.get("url")
    if not isinstance(url, str) or not valid_url(url):
        raise ApiError(400, "`url` must be an http or https URL")
    page = s.current
    if page is None:
        page = await s.context.new_page()
        s.on_page(page)
    await s.goto(page, url)


@action("back")
async def act_back(s, body):
    page = s.page()
    before = s.mark()
    try:
        response = await page.go_back(wait_until="load", timeout=NAV_TIMEOUT_MS + MAX_QUEUE_MS)
        if response is None and s.commits == before[1]:
            s.notes.append("there is no earlier page in this tab")
    except Exception as exc:
        if s.stopped == before[2]:
            s.notes.append("back failed: %s" % first_line(exc))
    if not await s.failed_since(before) and s.commits != before[1]:
        await s.after_load(page, paced=s.requested != before[0])


@action("snapshot")
async def act_snapshot(s, body):
    s.page()


@action("click")
async def act_click(s, body):
    page = s.page()
    target = s.locate(body.get("ref"))
    before = s.mark()
    await target.click(click_count=2 if body.get("double") else 1)
    await s.settle(page, before)


@action("type")
async def act_type(s, body):
    page = s.page()
    target = s.locate(body.get("ref"))
    text = body.get("text")
    if not isinstance(text, str) or len(text) > TYPE_MAX:
        raise ApiError(400, "`text` must be a string of at most %d characters" % TYPE_MAX)
    before = s.mark()
    await target.click()
    await target.fill("")
    if len(text) <= TYPE_KEYS_MAX:
        await target.press_sequentially(
            text, delay=random.randint(40, 120), timeout=ACTION_TIMEOUT_MS + len(text) * 150
        )
    else:
        await target.fill(text)
    if body.get("submit"):
        await target.press("Enter")
    await s.settle(page, before)


@action("press")
async def act_press(s, body):
    page = s.page()
    key = body.get("key")
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ApiError(400, "`key` must be a key name such as Enter, Tab, ArrowDown or Control+a")
    before = s.mark()
    await page.keyboard.press(key)
    await s.settle(page, before)


@action("select")
async def act_select(s, body):
    page = s.page()
    target = s.locate(body.get("ref"))
    values = body.get("values")
    if isinstance(values, str):
        values = [values]
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= 20
        or not all(isinstance(v, str) and v for v in values)
    ):
        raise ApiError(400, "`values` must be a list of option values or labels")
    before = s.mark()
    await target.select_option(values)
    await s.settle(page, before)


@action("scroll")
async def act_scroll(s, body):
    page = s.page()
    before = s.mark()
    if body.get("ref") is not None:
        await s.locate(body.get("ref")).scroll_into_view_if_needed()
    else:
        dy = int_arg(body, "dy", 600, -5000, 5000)
        width, height = await page.evaluate("[window.innerWidth, window.innerHeight]")
        await page.mouse.move(random.uniform(0.3, 0.7) * width, random.uniform(0.3, 0.7) * height)
        steps = min(6, abs(dy) // 400 + 1)
        for _ in range(steps):
            await page.mouse.wheel(0, dy / steps)
            await page.wait_for_timeout(random.randint(80, 250))
    await s.settle(page, before)


@action("wait")
async def act_wait(s, body):
    page = s.page()
    if body.get("text") is not None:
        text = text_arg(body, "text", 200)
        ms = int_arg(body, "ms", 10000, 100, 30000)
        try:
            await page.get_by_text(text).first.wait_for(state="visible", timeout=ms)
        except Exception:
            raise ApiError(
                422, "%r did not appear within %dms" % (text, ms), **(await s.state(snapshot=False))
            ) from None
    else:
        await page.wait_for_timeout(int_arg(body, "ms", 1000, 0, 10000))


@action("tabs")
async def act_tabs(s, body):
    what = body.get("action", "list")
    if what in ("select", "close"):
        index = int_arg(body, "index", None, 1, max(1, len(s.tabs))) if s.tabs else None
        if index is None:
            raise ApiError(409, "no tab is open")
        page = s.tabs[index - 1]
        if what == "select":
            s.current = page
            await page.bring_to_front()
        else:
            await page.close()
    elif what != "list":
        raise ApiError(400, "`action` is list, select or close")
    return {
        "list": [
            {"tab": i, "url": s.scrub(p.url), "title": s.scrub(await title_of(p)), "current": p is s.current}
            for i, p in enumerate(s.tabs, 1)
        ]
    }


@action("screenshot")
async def act_screenshot(s, body):
    page = s.page()
    if await s.shows_secret(page):
        raise ApiError(
            409,
            "a secret typed in this session can be seen on this page, so it is not "
            "photographed; the snapshot masks it. A screenshot works again once "
            "the page no longer shows it, usually after it navigates.",
        )
    data = await page.screenshot(type="jpeg", quality=70, timeout=ACTION_TIMEOUT_MS)
    return {"screenshot": base64.b64encode(data).decode("ascii")}


def secret_site(url, hosts):
    """Whether url is https and its host is one of hosts or under one, a leading www. aside.

    Stricter than registrable_domain, which takes the last two labels: by that,
    an item for bank.co.uk would match evil.co.uk.
    """
    parts = urlsplit(url)
    if parts.scheme not in SECRET_SCHEMES:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    for h in hosts:
        base = h[4:] if h.startswith("www.") else h
        if "." in base and (host == base or host.endswith("." + base)):
            return True
    return False


@action("type_secret")
async def act_type_secret(s, body):
    """Type a value the caller read from its vault, only into the site the item is for.

    The caller sends the value and the item's hosts, never the model: the model
    names an item and a field, and its client reads both from the vault.
    """
    if s.mode != "act":
        raise ApiError(403, "this caller's token browses only, and never types a secret")
    page = s.page()
    target = s.locate(body.get("ref"))
    text = body.get("text")
    concealed = body.get("concealed", True) is not False
    shortest = SECRET_MIN if concealed else 1
    if not isinstance(text, str) or not shortest <= len(text) <= SECRET_MAX or "\n" in text or "\r" in text:
        raise ApiError(400, "`text` must be one line of %d to %d characters" % (shortest, SECRET_MAX))
    hosts = body.get("sites")
    if (
        not isinstance(hosts, list)
        or not 1 <= len(hosts) <= 20
        or not all(isinstance(h, str) and is_hostname(h) for h in hosts)
    ):
        raise ApiError(400, "`sites` must list the item's host names, 1 to 20 of them")
    hosts = [h.lower().rstrip(".") for h in hosts]
    handle = await target.element_handle(timeout=ACTION_TIMEOUT_MS)
    try:
        frame = await handle.owner_frame()
        tag, kind = await handle.evaluate("e => [e.localName, e.localName === 'input' ? e.type : '']")
    finally:
        await handle.dispose()
    frame_url = frame.url if frame is not None else ""
    for where, url in (("the page", page.url), ("the field's frame", frame_url)):
        if not secret_site(url, hosts):
            raise ApiError(
                403,
                "%s is at %s, which is not https on one of the item's sites (%s); "
                "nothing was typed" % (where, s.scrub(urlsplit(url).netloc or url[:60]), ", ".join(hosts)),
            )
    if not (tag == "textarea" or (tag == "input" and kind in SECRET_INPUTS)):
        raise ApiError(
            400,
            "that ref is a %s, not a text or password field; nothing was typed"
            % (tag + (" type=" + kind if kind else "")),
        )
    if concealed:
        s.hide(text)
    before = s.mark()
    await target.click()
    await target.fill("")
    await target.press_sequentially(
        text, delay=random.randint(40, 120), timeout=ACTION_TIMEOUT_MS + len(text) * 150
    )
    log.info("session %s at %s typed a secret", s.caller, urlsplit(frame_url).hostname)
    if body.get("submit"):
        await target.press("Enter")
    await s.settle(page, before)
    return {"typed": True}
