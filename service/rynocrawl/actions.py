"""What a caller can do in a session, one action at a time, typing a secret from
its vault included.
"""

import base64
import random
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as PlaywrightTimeout

from .base import ApiError, first_line, log
from .body import url_shape
from .loading import title_of, token
from .guard import is_hostname
from .session import ACTION_TIMEOUT_MS, GOTO_TIMEOUT_MS, TYPED_MAX


TYPE_MAX = 2000


TYPE_KEYS_MAX = 200  # longer text is pasted, as a person would paste it


KEY = re.compile(r"[A-Za-z0-9+]{1,32}|[ -~]")


# type_secret. A secret goes only to https; the tests add http for their
# fixture site. A value shorter than SECRET_MIN cannot be masked without
# masking ordinary text.
SECRET_SCHEMES: tuple[str, ...] = ("https",)


# Where each kind of value may be typed, by the element's own type, read from
# the page at the moment of typing. The caller's client names the kind from the
# vault's own record of the field, which the model cannot change.
#   password  A password, or any field the vault conceals. Only a password
#             field: any other field on the item's site may be a comment box or
#             a search box, whose text the site shows to others.
#   code      A one-time code. It is spent once used and its fields are plain
#             ones, so it goes into those as well.
#   text      Any other field of the item, a username or a member number. Any
#             text-like field.
# A textarea takes only a value that is not masked, which is a username.
KIND_INPUTS = {
    "password": ("password",),
    "code": ("password", "text", "tel", "number"),
    "text": ("text", "password", "email", "tel", "number", "search", "url"),
}


KIND_RULES = {
    "password": "A password, or any other value the vault conceals, is typed only into a password "
    "field (input type=password): another field's text may be shown to others",
    "code": "A one-time code is typed only into a text, number or password field",
    "text": "A value is typed only into a text or password field, and only a username into a textarea",
}


# What a one-time code looks like. Anything else sent as one is refused, so a
# password cannot be typed under a code's rule.
CODE = re.compile(r"[0-9]{4,10}")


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


class Failed(Exception):
    """An action that did not do what was asked: a 422 that carries the session's state."""


def too_long_to_type(n):
    return (
        "`text` is %d characters, and at most %d can be typed at a person's pace in the "
        "time one action has, so it was not typed" % (n, TYPED_MAX)
    )


@action("navigate")
async def act_navigate(s, body):
    url = body.get("url")
    if not url_shape(url):
        raise ApiError(400, "`url` must be an http or https URL to a dotted host name or an IP address")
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
        response = await page.go_back(wait_until="load", timeout=GOTO_TIMEOUT_MS)
        if response is None and s.commits == before[1]:
            s.note("there is no earlier page in this tab")
    except Exception as exc:
        if s.refused == before[5]:
            s.note("back failed: %s" % first_line(exc))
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
    try:
        await target.click(click_count=2 if body.get("double") else 1)
    except PlaywrightTimeout:
        # Playwright's click waits for a navigation it started to commit. One that is
        # slow to is settle()'s to wait for: the click happened, and a caller told it
        # failed would click again, which is a second load.
        if not s.moved(before):
            raise
        s.note("the click's page was slow to start loading")
    await s.settle(page, before)


@action("type")
async def act_type(s, body):
    page = s.page()
    target = s.locate(body.get("ref"))
    text = body.get("text")
    if not isinstance(text, str) or len(text) > TYPE_MAX:
        raise ApiError(400, "`text` must be a string of at most %d characters" % TYPE_MAX)
    if TYPED_MAX < len(text) <= TYPE_KEYS_MAX:
        raise ApiError(400, too_long_to_type(len(text)))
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
            raise Failed("%r did not appear within %dms" % (text, ms)) from None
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
    """Whether url is https and its host is one of hosts, a leading www. aside.

    Stricter than registrable_domain: the host must be one of hosts, or one of
    them with www. added or taken away. A subdomain of one is another host,
    which may be another login or someone else's pages.
    """
    parts = urlsplit(url)
    if parts.scheme not in SECRET_SCHEMES:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    return any(host in (h, "www." + h) or h == "www." + host for h in hosts)


def host_to_add(url, hosts):
    """url's host when it is under one of hosts and is none of them, else None: the
    host a caller adds to the item when the subdomain is the same login."""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme not in SECRET_SCHEMES or secret_site(url, hosts):
        return None
    bases = [h[4:] if h.startswith("www.") else h for h in hosts]
    return host if any(host.endswith("." + b) for b in bases) else None


def wrong_field(tag, type_, kind, concealed):
    """Why a value of this kind is not typed into this element, or None when it is."""
    if tag == "input" and type_ in KIND_INPUTS[kind]:
        return None
    if tag == "textarea" and kind == "text" and not concealed:
        return None
    return "that ref is a %s. %s" % (tag + (" type=" + type_ if type_ else ""), KIND_RULES[kind])


def secret_args(body):
    """(text, kind, concealed, the item's hosts) of a type_secret body, each checked."""
    text = body.get("text")
    concealed = body.get("concealed", True) is not False
    kind = body.get("kind", "password" if concealed else "text")
    if not isinstance(kind, str) or kind not in KIND_INPUTS or (kind != "text" and not concealed):
        raise ApiError(400, "`kind` is password, code or text, and only text may be sent unconcealed")
    shortest = SECRET_MIN if concealed else 1
    if not isinstance(text, str) or not shortest <= len(text) <= SECRET_MAX or "\n" in text or "\r" in text:
        raise ApiError(400, "`text` must be one line of %d to %d characters" % (shortest, SECRET_MAX))
    if kind == "code" and not CODE.fullmatch(text):
        raise ApiError(400, "`text` is not a one-time code of 4 to 10 digits; nothing was typed")
    if len(text) > TYPED_MAX:
        raise ApiError(400, too_long_to_type(len(text)) + ". A secret is never pasted. Nothing was typed")
    hosts = body.get("sites")
    if (
        not isinstance(hosts, list)
        or not 1 <= len(hosts) <= 20
        or not all(isinstance(h, str) and is_hostname(h) for h in hosts)
    ):
        raise ApiError(400, "`sites` must list the item's host names, 1 to 20 of them")
    return text, kind, concealed, [h.lower().rstrip(".") for h in hosts]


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
    text, kind, concealed, hosts = secret_args(body)
    handle = await target.element_handle(timeout=ACTION_TIMEOUT_MS)
    kept = False
    try:
        frame = await handle.owner_frame()
        tag, type_ = await handle.evaluate("e => [e.localName, e.localName === 'input' ? e.type : '']")
        frame_url = frame.url if frame is not None else ""
        for where, url in (("the page", page.url), ("the field's frame", frame_url)):
            if not secret_site(url, hosts):
                at = s.scrub(urlsplit(url).netloc or url[:60])
                under = host_to_add(url, hosts)
                if under:
                    raise ApiError(
                        403,
                        "%s is at %s, a subdomain of one of the item's hosts (%s), and a secret is "
                        "typed only on the item's own hosts; add %s to the item if it is the same "
                        "login; nothing was typed" % (where, at, ", ".join(hosts), s.scrub(under)),
                    )
                raise ApiError(
                    403,
                    "%s is at %s, which is not https on one of the item's hosts (%s); nothing was "
                    "typed" % (where, at, ", ".join(hosts)),
                )
        why = wrong_field(tag, type_, kind, concealed)
        if why:
            raise ApiError(400, why + "; nothing was typed")
        if concealed:
            s.hide(text)
            await s.conceal(page, handle, frame is page.main_frame)
            kept = True
    finally:
        if not kept:
            await handle.dispose()
    before = s.mark()
    await target.click()
    await target.fill("")
    await target.press_sequentially(
        text, delay=random.randint(40, 120), timeout=ACTION_TIMEOUT_MS + len(text) * 150
    )
    log.info("session %s at %s typed a secret", s.tag, token(urlsplit(frame_url).hostname))
    if body.get("submit"):
        await target.press("Enter")
    await s.settle(page, before)
    return {"typed": True}
