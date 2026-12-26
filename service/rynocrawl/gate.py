"""The API's front door: what a request must look like before its body is read.

The API's callers are programs. Each names the service by its address, sends
JSON and sends no Origin. A web page open in a browser on the same network can
reach the API too. The browser lets it send a form or text/plain POST without
asking first, and with DNS rebinding the page can read the reply under a name
of its own. Each such request differs from a program's in one header, and the
gate refuses it on that header:

  - Host must be an IP literal, or a name listed in API_HOSTS. A rebinding page
    sends its own name.
  - Origin must be absent. A browser sends it on every cross-origin POST.
  - A POST must be application/json. A browser sends any other type without a
    preflight, and the preflight itself carries Origin.

With API_KEYS in the environment, the gate first requires a key on every request
but GET / and HEAD /, in the header Firecrawl's clients send: Authorization:
Bearer <key>. GET / stays open for the image's health check and outside monitors.
To a caller without a key it reports the service's health, version and limits, and
whether it has search. Without API_KEYS, the API
takes no key.

The gate is the API's first middleware. A refused request never reaches a
handler, and its body is never read.
"""

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import sys
import time

from aiohttp import hdrs, web
from aiohttp.http_exceptions import HttpProcessingError

from . import urls
from .base import ApiError, log


class ParserQuote(logging.Filter):
    """Keep the line aiohttp's parser failed on out of the log.

    A request the parser refuses never reaches the gate. aiohttp logs it on
    aiohttp.server, with an error that quotes the line it failed on. That line can
    be an Authorization header with an API key or a session token in it, or a
    request line whose URL holds a password. The record keeps the parser's reason,
    up to its first colon, and loses the quote and the traceback. The logger is
    every port's, so this covers the session and handoff ports too."""

    def filter(self, record):
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, HttpProcessingError):
            lines = str(exc.message).splitlines() or [""]
            reason = lines[0].split(":", 1)[0][:100]
            record.msg = "%s: %s %d %s" % (record.getMessage(), type(exc).__name__, exc.code, reason)
            record.args = None
            record.exc_info = None
            record.exc_text = None
        return True


logging.getLogger("aiohttp.server").addFilter(ParserQuote())


# Names the API answers to besides an address, space separated, such as the
# name of a reverse proxy that passes Host through. Unset, a caller names the
# service by its address.
API_HOSTS = frozenset(h.lower().rstrip(".") for h in os.environ.get("API_HOSTS", "").split())


# A key's name: the same names as SESSION_CALLERS takes.
KEY_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
DIGEST = re.compile(r"[0-9a-fA-F]{64}")


def entry_fault(item):
    """What is wrong with one API_KEYS entry, or None for name:<sha256 hex>."""
    name, colon, digest = item.partition(":")
    if not colon:
        return "it has no colon"
    if not KEY_NAME.fullmatch(name):
        return "its name is not 1 to 32 lowercase letters, digits and hyphens"
    if ":" in digest:
        return "it has a second colon, and API_KEYS takes no mode"
    if not DIGEST.fullmatch(digest):
        return "its hash is not 64 hex digits"
    return None


def parse_keys(text):
    """API_KEYS: name:sha256-of-key, space separated. {name: hash in lowercase hex}.

    Any fault raises ValueError naming the setting: a malformed entry, a name or
    a hash given twice, or no entry at all. SESSION_CALLERS leaves a bad entry
    out and starts. A key left out here would shut its caller out with nothing
    said. A key under two names would outlive the removal of one of them.

    The error names an entry by its place, and by its name when the name is
    well formed. It never quotes the rest. An operator who pastes a key where
    its hash goes must not find the key in the log.
    """
    items = text.split()
    if not items:
        raise ValueError(
            "API_KEYS is set and holds no key. Leave it out of the environment for an API that "
            "takes no key, or give name:<sha256 hex> entries separated by spaces."
        )
    keys: dict[str, str] = {}
    owner: dict[str, str] = {}
    for n, item in enumerate(items, 1):
        fault = entry_fault(item)
        name, _, digest = item.partition(":")
        if fault:
            shown = " (%s)" % name if ":" in item and KEY_NAME.fullmatch(name) else ""
            raise ValueError(
                "API_KEYS entry %d of %d%s is not name:<sha256 hex>: %s." % (n, len(items), shown, fault)
            )
        digest = digest.lower()
        if name in keys:
            raise ValueError("API_KEYS names %s twice. Each name holds one key." % name)
        if digest in owner:
            raise ValueError(
                "API_KEYS gives %s and %s the same key. Each name needs a key of its own."
                % (owner[digest], name)
            )
        keys[name] = digest
        owner[digest] = name
    return keys


def keys_setting():
    """API_KEYS from the environment, or {} when it is not there. A fault stops the
    service at start, naming the setting. An empty API_KEYS is a fault: Compose
    writes a missing ${API_KEYS} as one, and that must never leave the API open."""
    if "API_KEYS" not in os.environ:
        return {}
    try:
        return parse_keys(os.environ["API_KEYS"])
    except ValueError as exc:
        sys.exit(str(exc))


# name -> the sha256 of its key, in hex. Empty, the API takes no key.
API_KEYS = keys_setting()

KEY_REQUIRED = "this API requires a key: send it as Authorization: Bearer <key>"
KEY_WRONG = "the API key is wrong"


# How often one kind of refusal is logged, in seconds, with a count of the ones held
# back, so a page that loops cannot flood the log. The gate's 403s and 415s count
# together for all callers, and every other refusal for each caller.
LOG_EVERY_S = 60

# The most kinds of refusal the log remembers. Most hold a caller's address, so there
# can be as many as there are callers. Past this, the one whose line is oldest
# is forgotten first, and its next refusal writes a line at once.
LOGGED_MAX = 4096


HOST = re.compile(r"(?:\[(?P<v6>[^\]]+)\]|(?P<name>[^:\[\]]+))(?::[0-9]{1,5})?")


def host_allowed(value):
    """Whether a Host header's value is an IP literal, or a name in API_HOSTS, with or without a port."""
    m = HOST.fullmatch(value)
    if m is None:
        return False
    try:
        if m["v6"] is not None:
            ipaddress.IPv6Address(m["v6"])
        else:
            ipaddress.IPv4Address(m["name"])
    except ValueError:
        return m["name"] is not None and m["name"].lower().rstrip(".") in API_HOSTS
    return True


def is_json(value):
    """Whether a Content-Type is application/json, with or without parameters such as charset."""
    return value.partition(";")[0].strip().lower() == "application/json"


def shown(values):
    return repr(values[0][:100]) if values else "(none)"


class Unauthorized(ApiError):
    """A 401 for a request that brings no key the API takes. why names the reason's
    class for the log line alone. It holds nothing of the header."""

    def __init__(self, message, why):
        super().__init__(401, message, code="UNAUTHORIZED")
        self.why = why


def open_path(request):
    """GET / and its HEAD, which take no key: the image's health check and outside
    monitors call them."""
    return request.method in (hdrs.METH_GET, hdrs.METH_HEAD) and request.path == "/"


def check_key(request):
    """Raise Unauthorized unless the request's Authorization is Bearer and a key in API_KEYS.

    The key's sha256 is compared with every stored hash, each by compare_digest,
    so the time taken does not say which entry, if any, it matched."""
    values = request.headers.getall(hdrs.AUTHORIZATION, [])
    if not values:
        raise Unauthorized(KEY_REQUIRED, "no Authorization header")
    if len(values) > 1:
        raise Unauthorized(KEY_REQUIRED, "more than one Authorization header")
    scheme, _, key = values[0].partition(" ")
    if scheme.lower() != "bearer":
        raise Unauthorized(KEY_REQUIRED, "not a Bearer key")
    key = key.strip()
    if not key:
        raise Unauthorized(KEY_REQUIRED, "an empty key")
    # A header byte that is not UTF-8 arrives as a lone surrogate, which a strict
    # encode would raise on.
    digest = hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()
    matched = False
    for want in API_KEYS.values():
        matched |= hmac.compare_digest(digest, want)
    if not matched:
        raise Unauthorized(KEY_WRONG, "an unknown key")


def keyed(request):
    """Whether the request brings a key API_KEYS holds. Without API_KEYS, every request
    does. GET / asks, and gives a request without one its open fields alone. That is
    no refusal, and it writes no log line."""
    if not API_KEYS:
        return True
    try:
        check_key(request)
    except Unauthorized:
        return False
    return True


def check(request):
    """Raise ApiError when the gate refuses the request."""
    if API_KEYS and not open_path(request):
        check_key(request)
    hosts = request.headers.getall(hdrs.HOST, [])
    if len(hosts) != 1 or not host_allowed(hosts[0]):
        raise ApiError(
            403,
            "Host %s is refused: call the API by its IP address, or add the name to API_HOSTS" % shown(hosts),
            code="HOST_REFUSED",
        )
    if hdrs.ORIGIN in request.headers:
        raise ApiError(
            403,
            "a request with an Origin header comes from a web page, and the API refuses it",
            code="ORIGIN_REFUSED",
        )
    if request.method == hdrs.METH_POST:
        types = request.headers.getall(hdrs.CONTENT_TYPE, [])
        if len(types) != 1 or not is_json(types[0]):
            raise ApiError(
                415,
                "a POST must be Content-Type application/json, and this one is %s" % shown(types),
                code="CONTENT_TYPE_REFUSED",
            )


class Logged(dict[object, tuple[float, int]]):
    """key -> (when its last line was written, refusals since), oldest line first.
    swept is when forget() last ran."""

    swept = 0.0


_logged = Logged()


def refusal(exc):
    """A refusal as its log line words it: the status, the code and the message. A
    body's issues are named by field and code alone, since their messages can quote
    what the caller sent."""
    code = exc.body.get("code")
    text = str(exc)
    issues = exc.body.get("details") or []
    if issues:
        text += " at " + ", ".join(
            "%s (%s)" % (".".join(str(p) for p in i.get("path") or []) or "the body", i.get("code") or "-")
            for i in issues[:5]
        )
    # A message can quote a URL. Its userinfo goes before the cut.
    return "%d%s: %s" % (exc.status, " " + code if code else "", urls.bare(text)[:300])


def forget(now):
    """Drop the keys whose window has passed and that held no refusal back, once per
    LOG_EVERY_S: a refusal for one would write a line at once anyway. A key that
    held some back is kept, so its next line counts them."""
    if now - _logged.swept < LOG_EVERY_S:
        return
    _logged.swept = now
    for key in [k for k, (last, held) in _logged.items() if not held and now - last >= LOG_EVERY_S]:
        del _logged[key]


def logged_path(request):
    """The request's path for a log line or a refusal's message. It is the path as the
    request line sent it, still percent-encoded, cut at 100 characters. request.path
    is decoded, so an encoded line break in it would start a second log line. The
    relative URL holds no query, and no user name or password from an absolute-form
    request line."""
    return request.rel_url.raw_path[:100]


def note(request, exc, key=None, face="api", why=None):
    """Log a refusal, at most once per key in LOG_EVERY_S. The key is the refusal's
    code unless the caller names another. why, when given, ends the line in
    brackets."""
    key = exc.body["code"] if key is None else key
    now = time.monotonic()
    forget(now)
    last, held = _logged.get(key, (now - LOG_EVERY_S, 0))
    if now - last < LOG_EVERY_S:
        _logged[key] = (last, held + 1)
        return
    # Written now, so last in the order: the oldest line is first to go past LOGGED_MAX.
    _logged.pop(key, None)
    _logged[key] = (now, 0)
    while len(_logged) > LOGGED_MAX:
        del _logged[next(iter(_logged))]
    log.warning(
        "%s refused %s %s from %s: %s%s%s",
        face,
        request.method,
        logged_path(request),
        request.remote,
        refusal(exc),
        " [%s]" % why if why else "",
        " (%d more since the last line like this)" % held if held else "",
    )


@web.middleware
async def gate(request, handler):
    try:
        check(request)
    except Unauthorized as exc:
        # Counted per caller and reason, so each caller without a good key is named.
        note(request, exc, key=(exc.body["code"], exc.why, request.remote), why=exc.why)
        return web.json_response(
            {"success": False, **exc.body},
            status=exc.status,
            headers={hdrs.WWW_AUTHENTICATE: "Bearer"},
        )
    except ApiError as exc:
        note(request, exc)
        return web.json_response({"success": False, **exc.body}, status=exc.status)
    return await handler(request)
