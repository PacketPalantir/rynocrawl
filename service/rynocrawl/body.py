"""Validation of an API request's body. The fields the API accepts have Firecrawl's
names and types. It accepts only some of Firecrawl's fields."""

import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlsplit

import soupsieve

from . import extract
from .base import ApiError, valid_url
from .loading import Load, Shot
from .guard import is_hostname
from .document import Shape


FORMATS = ("markdown", "html", "rawHtml", "links")


# A scrape's screenshot, as Firecrawl's v2 names it, and as firecrawl-py names a
# full page's (screenshot_full_page), which v2 itself refuses.
SCREENSHOTS = ("screenshot", "screenshot@fullPage")


# The formats a model makes (extract.py), on a scrape alone and while EXTRACT_URL is set.
MODEL_FORMATS = ("json", "summary")


FORMATS_ELSEWHERE = (
    "changeTracking",
    "images",
    "branding",
    "attributes",
)


# Every format name this service knows, as a 400 for an unknown one lists them.
KNOWN = (*FORMATS, "screenshot", *MODEL_FORMATS)


# The headers a scrape takes. A header set on a page goes with every request it
# makes, to other sites and along redirects, so only these are taken: a Cookie,
# which the browser keeps to its own site, a User-Agent, which is ignored, and
# Accept-Language, which a browser sends everywhere anyway.
HEADERS = ("Cookie", "User-Agent", "Accept-Language")


MISSING = object()


def kind_of(v):
    return {
        bool: "boolean",
        int: "number",
        float: "number",
        str: "string",
        list: "array",
        dict: "object",
        type(None): "null",
    }.get(type(v), type(v).__name__)


def url_shape(url):
    """Whether url is http or https to a dotted host name or an IP literal."""
    if not isinstance(url, str) or not valid_url(url):
        return False
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname or "", parts.port
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    return is_hostname(host)


class Body:
    """A request body, validated in full before it is refused, so that one 400 lists every
    problem under `details` with Firecrawl's issue codes. A json format's schema is
    checked afterwards, in a worker process, and its problem comes in a 400 of its own.

    A key this API does not know is unrecognized_keys, including one that Firecrawl
    accepts, such as regexOnFullURL. A Firecrawl feature this API names but does not
    offer is an issue that says so. Each reader returns the value, or its
    default when the value is missing, null or wrong, and records what was wrong.
    Readers called only to check a key that changes nothing here keep the schema
    strict without pretending to honour it.
    """

    def __init__(self, raw, known, elsewhere=None, path=(), issues=None):
        self.issues = [] if issues is None else issues
        self.path = list(path)
        elsewhere = elsewhere or {}
        if not isinstance(raw, dict):
            self.add("invalid_type", [], "Expected object, received %s" % kind_of(raw))
            raw = {}
        self.raw = raw
        unknown = [k for k in raw if k not in known and k not in elsewhere]
        if unknown:
            self.issues.append(
                {
                    "code": "unrecognized_keys",
                    "keys": unknown,
                    "path": self.path,
                    "message": "Unrecognized key(s) in object: %s" % ", ".join("'%s'" % k for k in unknown),
                }
            )
        for k in raw:
            if k in elsewhere:
                self.add("custom", [k], elsewhere[k])

    def add(self, code, path, message, **extra):
        self.issues.append({"code": code, "path": self.path + list(path), "message": message, **extra})

    def done(self):
        if self.issues:
            raise ApiError(400, "Bad Request", details=self.issues)

    def value(self, key):
        v = self.raw.get(key)
        return MISSING if v is None else v

    def wrong(self, key, expected, v):
        self.add(
            "invalid_type",
            [key],
            "Expected %s, received %s" % (expected, kind_of(v)),
            expected=expected,
            received=kind_of(v),
        )

    def bool(self, key, default):
        v = self.value(key)
        if v is MISSING:
            return default
        if not isinstance(v, bool):
            self.wrong(key, "boolean", v)
            return default
        return v

    def int(self, key, default, lo, hi):
        v = self.value(key)
        if v is MISSING:
            return default
        if isinstance(v, bool) or not (isinstance(v, int) or (isinstance(v, float) and v.is_integer())):
            self.wrong(key, "integer", v)
            return default
        v = int(v)
        if v < lo:
            self.add("too_small", [key], "Number must be greater than or equal to %d" % lo, minimum=lo)
            return default
        if v > hi:
            self.add("too_big", [key], "Number must be less than or equal to %d" % hi, maximum=hi)
            return default
        return v

    def str(self, key, default=None, required=False, max_len=1000):
        v = self.value(key)
        if v is MISSING:
            if required:
                self.add("invalid_type", [key], "Required", expected="string", received="undefined")
            return default
        if not isinstance(v, str):
            self.wrong(key, "string", v)
            return default
        if required and not v.strip():
            self.add("too_small", [key], "String must contain at least 1 character(s)", minimum=1)
            return default
        if len(v) > max_len:
            self.add(
                "too_big", [key], "String must contain at most %d character(s)" % max_len, maximum=max_len
            )
            return default
        return v

    def url(self, key):
        v = self.str(key, required=True, max_len=8192)
        if v is None:
            return None
        if not url_shape(v):
            self.add("invalid_string", [key], "Invalid URL", validation="url")
            return None
        return v

    def enum(self, key, default, choices):
        v = self.value(key)
        if v is MISSING:
            return default
        if v not in choices:
            self.add(
                "invalid_enum_value",
                [key],
                "Invalid enum value. Expected %s, received '%s'"
                % (" | ".join("'%s'" % c for c in choices), v),
                options=list(choices),
            )
            return default
        return v

    def of(self, key, kind, name):
        v = self.value(key)
        if v is not MISSING and not isinstance(v, kind):
            self.wrong(key, name, v)
            return MISSING
        return v

    def strings(self, key, check=None, what="", max_items=50, max_len=500):
        """A list of strings, each passed to check, which raises ValueError for a bad one."""
        v = self.of(key, list, "array")
        if v is MISSING:
            return []
        if len(v) > max_items:
            self.add("too_big", [key], "Array must contain at most %d element(s)" % max_items)
            return []
        out = []
        for i, item in enumerate(v):
            if not isinstance(item, str) or not item or len(item) > max_len:
                self.add("invalid_type", [key, i], "Expected a string of 1 to %d characters" % max_len)
                continue
            if check:
                try:
                    check(item)
                except Exception:  # soupsieve and re raise their own kinds
                    self.add("custom", [key, i], "%r is not %s" % (item, what))
                    continue
            out.append(item)
        return out

    def headers(self, key):
        v = self.of(key, dict, "object")
        if v is MISSING:
            return {}
        if len(v) > 30 or not all(
            isinstance(k, str) and isinstance(x, str) and len(k) < 200 and len(x) < 4000 for k, x in v.items()
        ):
            self.add("custom", [key], "headers must be at most 30 string names and values")
            return {}
        unlisted = sorted(k for k in v if k.lower() not in [h.lower() for h in HEADERS])
        if unlisted:
            self.add(
                "custom",
                [key],
                "headers refuses %s. It takes %s only. A login is sent as Cookie"
                % (", ".join(unlisted), ", ".join(HEADERS[:-1]) + " and " + HEADERS[-1]),
            )
            return {}
        return v

    def formats(self, key, scrape=False):
        """(The format names asked for, each once, in order; the Shot asked for, or None;
        the extract.Ask for a model, or None). A screenshot, json and summary are
        offered where scrape is true. json and summary are left out of the names,
        since a model makes them after the document."""
        v = self.of(key, list, "array")
        if v is MISSING:
            return ["markdown"], None, None
        out, shot = [], None
        model: dict[str, Any] = {"formats": []}
        for i, item in enumerate(v):
            name = item.get("type") if isinstance(item, dict) else item
            if not isinstance(name, str):
                self.add("invalid_type", [key, i], "Expected a format name or {type: name}")
            elif name in FORMATS:
                if name not in out:
                    out.append(name)
            elif name in SCREENSHOTS and not scrape:
                self.add("custom", [key, i], "the screenshot format is offered on /v2/scrape only")
            elif name in SCREENSHOTS:
                if shot is not None:
                    self.add("custom", [key, i], "You may only specify one screenshot format")
                    continue
                shot = self.shot(item, [key, i], name == "screenshot@fullPage")
                out.append("screenshot")
            elif name in MODEL_FORMATS:
                self.model_format(name, item, [key, i], scrape, model)
            elif name in FORMATS_ELSEWHERE:
                self.add(
                    "custom",
                    [key, i],
                    "the %s format is not offered here; this service makes markdown, html, "
                    "rawHtml, links, screenshot, json and summary" % name,
                )
            else:
                self.add(
                    "invalid_enum_value",
                    [key, i],
                    "Invalid enum value. Expected %s, received '%s'"
                    % (" | ".join("'%s'" % f for f in KNOWN), name),
                    options=list(KNOWN),
                )
        if not model["formats"]:
            return out, shot, None
        return (
            out,
            shot,
            extract.Ask(
                tuple(model["formats"]), model.get("schema"), model.get("prompt"), model.get("where", ())
            ),
        )

    def model_format(self, name, item, path, scrape, model):
        """Read a json or summary format into model, the fields of an extract.Ask."""
        if not scrape:
            self.add("custom", path, "the %s format is offered on /v2/scrape only" % name)
        elif not extract.EXTRACT_URL:
            self.add("custom", path, extract.OFF % name)
        elif name == "summary":
            if isinstance(item, dict):
                Body(item, ("type",), path=self.path + path, issues=self.issues)
            if name not in model["formats"]:
                model["formats"].append(name)
        elif name in model["formats"]:
            self.add("custom", path, "You may only specify one json format")
        else:
            model["schema"], model["prompt"] = self.json_format(item, path)
            model["where"] = (*path, "schema")
            model["formats"].append(name)

    def json_format(self, item, path):
        """(schema, prompt) of the json format: {"type": "json", "schema": {...}, "prompt": "..."},
        with a schema, a prompt or both. The schema is checked as JSON Schema later, by
        extract.schema_problem in a worker."""
        if not isinstance(item, dict):
            self.add(
                "custom",
                path,
                'the json format takes an object: {"type": "json", "schema": {...}, "prompt": "..."}, '
                "with a schema, a prompt or both",
            )
            return None, None
        before = len(self.issues)
        j = Body(item, ("type", "schema", "prompt"), path=self.path + path, issues=self.issues)
        prompt = j.str("prompt", max_len=extract.PROMPT_MAX)
        schema = j.of("schema", dict, "object")
        schema = None if schema is MISSING else schema
        prompt = prompt if prompt and prompt.strip() else None
        if schema is not None:
            # The body's parser takes NaN and Infinity. JSON has neither. A strict model
            # API refuses a request that holds them.
            try:
                size = len(json.dumps(schema, separators=(",", ":"), allow_nan=False))
            except ValueError:
                j.add("custom", ["schema"], "the schema holds NaN or Infinity, which JSON does not allow")
                schema = None
            else:
                if size > extract.SCHEMA_MAX_BYTES:
                    j.add(
                        "too_big",
                        ["schema"],
                        "the schema is over %d KB as JSON" % (extract.SCHEMA_MAX_BYTES >> 10),
                        maximum=extract.SCHEMA_MAX_BYTES,
                    )
                    schema = None
        elif prompt is None and len(self.issues) == before:
            j.add("custom", [], "the json format needs a schema, a prompt or both")
        return schema, prompt

    def shot(self, item, path, full_page):
        """The Shot a screenshot format asks for: "screenshot", or an object with fullPage,
        quality (1 to 100) and viewport ({width, height}, up to Firecrawl's 7680x4320)."""
        if not isinstance(item, dict):
            return Shot(full_page=full_page)
        b = Body(item, ("type", "fullPage", "quality", "viewport"), path=self.path + path, issues=self.issues)
        full_page = b.bool("fullPage", full_page)
        quality = b.int("quality", Shot.quality, 1, 100)
        size = b.of("viewport", dict, "object")
        if size is MISSING:
            return Shot(full_page, quality)
        v = Body(size, ("width", "height"), path=b.path + ["viewport"], issues=self.issues)
        for k in ("width", "height"):
            if v.value(k) is MISSING:
                v.add("invalid_type", [k], "Required", expected="number", received="undefined")
        width, height = v.int("width", None, 1, 7680), v.int("height", None, 1, 4320)
        return Shot(full_page, quality, (width, height) if width and height else None)


COMMON_KEYS = ("origin", "integration")


SCRAPE_KEYS = (
    "formats",
    "onlyMainContent",
    "includeTags",
    "excludeTags",
    "waitFor",
    "timeout",
    "headers",
    "skipTlsVerification",
    "removeBase64Images",
    "mobile",
    "blockAds",
    "fastMode",
    "storeInCache",
    "zeroDataRetention",
    "maxAge",
    "proxy",
    "location",
    "parsers",
)


SCRAPE_ELSEWHERE = {
    "actions": "actions are not offered here; a browser session (browser_open) clicks and types",
    "jsonOptions": (
        "jsonOptions is Firecrawl's v1 field. In v2 the json format carries its own schema "
        'and prompt: {"type": "json", "schema": {...}, "prompt": "..."}'
    ),
    "changeTrackingOptions": "the changeTracking format is not offered here",
}


def common(b):
    """The caller's origin, for the log lines, cut to characters a log line can carry as
    one word: a newline or a space in it cannot start a line of its own."""
    b.str("integration", max_len=200)
    return re.sub(r"[^\w.@:+-]", "", b.str("origin", max_len=200) or "", flags=re.ASCII)[:64] or "-"


def scrape_options(b, scrape=False):
    """What a scrape honours, read from b: how to load the page, what to make of it, and
    what to ask a model for (an extract.Ask, or None). An API load moves like a
    person. Firecrawl's knobs that change nothing here (the cache, ads, mobile, the
    proxy tier) are checked for type and dropped. scrape offers the screenshot,
    json and summary formats, which only a scrape takes."""
    formats, shot, ask = b.formats("formats", scrape)
    shape = Shape(
        formats=tuple(formats),
        only_main=b.bool("onlyMainContent", True),
        include=tuple(b.strings("includeTags", soupsieve.compile, "a CSS selector this service reads")),
        exclude=tuple(b.strings("excludeTags", soupsieve.compile, "a CSS selector this service reads")),
        extract=ask is not None,
    )
    how = Load(
        wait_after_load=b.int("waitFor", 0, 0, 60000),
        timeout=b.int("timeout", 30000, 1000, 300000),
        headers=b.headers("headers"),
        skip_tls=b.bool("skipTlsVerification", False),
        human=True,
        shot=shot,
    )
    for key in ("removeBase64Images", "mobile", "blockAds", "fastMode", "storeInCache", "zeroDataRetention"):
        b.bool(key, None)
    b.int("maxAge", 0, 0, 10**12)
    b.enum("proxy", None, ("basic", "stealth", "enhanced", "auto"))
    b.of("location", dict, "object")
    b.of("parsers", list, "array")
    return how, shape, ask
