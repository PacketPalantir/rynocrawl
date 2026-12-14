"""An API request's body, checked against Firecrawl's field names and types."""

import ipaddress
import re
from urllib.parse import urlsplit

import soupsieve

from .base import ApiError, valid_url
from .loading import Load
from .guard import is_hostname
from .document import Shape


FORMATS = ("markdown", "html", "rawHtml", "links")


FORMATS_ELSEWHERE = (
    "screenshot",
    "screenshot@fullPage",
    "json",
    "summary",
    "changeTracking",
    "images",
    "branding",
    "attributes",
)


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
    """http or https to a host Firecrawl would take: a dotted name or an IP literal."""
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
    """A request body checked as Firecrawl's schema checks it, every problem at once.

    A key Firecrawl does not know is unrecognized_keys. A Firecrawl feature not
    offered here is an issue that says so. Each reader returns the value, or its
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
        return v

    def formats(self, key):
        v = self.of(key, list, "array")
        if v is MISSING:
            return ["markdown"]
        out = []
        for i, item in enumerate(v):
            name = item.get("type") if isinstance(item, dict) else item
            if not isinstance(name, str):
                self.add("invalid_type", [key, i], "Expected a format name or {type: name}")
            elif name in FORMATS:
                if name not in out:
                    out.append(name)
            elif name in FORMATS_ELSEWHERE:
                self.add(
                    "custom",
                    [key, i],
                    "the %s format is not offered here; this service "
                    "makes markdown, html, rawHtml and links" % name,
                )
            else:
                self.add(
                    "invalid_enum_value",
                    [key, i],
                    "Invalid enum value. Expected %s, received '%s'"
                    % (" | ".join("'%s'" % f for f in FORMATS), name),
                    options=list(FORMATS),
                )
        return out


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
    "jsonOptions": "the json format is not offered here",
    "changeTrackingOptions": "the changeTracking format is not offered here",
}


def common(b):
    """The caller's origin, for the log lines, cut to characters a log line can carry as
    one word: a newline or a space in it cannot start a line of its own."""
    b.str("integration", max_len=200)
    return re.sub(r"[^\w.@:+-]", "", b.str("origin", max_len=200) or "", flags=re.ASCII)[:64] or "-"


def scrape_options(b):
    """What a scrape honours, read from b: how to load the page and what to make of it.
    An API load moves like a person. Firecrawl's knobs that change nothing here (the
    cache, ads, mobile, the proxy tier) are checked for type and dropped."""
    shape = Shape(
        formats=tuple(b.formats("formats")),
        only_main=b.bool("onlyMainContent", True),
        include=tuple(b.strings("includeTags", soupsieve.compile, "a CSS selector this service reads")),
        exclude=tuple(b.strings("excludeTags", soupsieve.compile, "a CSS selector this service reads")),
    )
    how = Load(
        wait_after_load=b.int("waitFor", 0, 0, 60000),
        timeout=b.int("timeout", 30000, 1000, 300000),
        headers=b.headers("headers"),
        skip_tls=b.bool("skipTlsVerification", False),
        human=True,
    )
    for key in ("removeBase64Images", "mobile", "blockAds", "fastMode", "storeInCache", "zeroDataRetention"):
        b.bool(key, None)
    b.int("maxAge", 0, 0, 10**12)
    b.enum("proxy", None, ("basic", "stealth", "enhanced", "auto"))
    b.of("location", dict, "object")
    b.of("parsers", list, "array")
    return how, shape
