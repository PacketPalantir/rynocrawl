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

The gate is the API's first middleware. A refused request never reaches a
handler, and its body is never read.
"""

import ipaddress
import os
import re
import time

from aiohttp import hdrs, web

from .base import ApiError, log


# Names the API answers to besides an address, space separated, such as the
# name of a reverse proxy that passes Host through. Unset, a caller names the
# service by its address.
API_HOSTS = frozenset(h.lower().rstrip(".") for h in os.environ.get("API_HOSTS", "").split())


# A refusal is logged once per code in this many seconds, with a count of the
# ones held back, so a page that loops cannot flood the log.
LOG_EVERY_S = 60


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


def check(request):
    """Raise ApiError when the gate refuses the request."""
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


_logged: dict[object, tuple[float, int]] = {}  # key -> (when its last line was written, refusals since)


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
    return "%d%s: %s" % (exc.status, " " + code if code else "", text[:300])


def note(request, exc, key=None, face="api"):
    """Log a refusal, at most once per key in LOG_EVERY_S. The key is the refusal's
    code unless the caller names another."""
    key = exc.body["code"] if key is None else key
    now = time.monotonic()
    last, held = _logged.get(key, (now - LOG_EVERY_S, 0))
    if now - last < LOG_EVERY_S:
        _logged[key] = (last, held + 1)
        return
    _logged[key] = (now, 0)
    log.warning(
        "%s refused %s %s from %s: %s%s",
        face,
        request.method,
        request.path[:100],
        request.remote,
        refusal(exc),
        " (%d more since the last line like this)" % held if held else "",
    )


@web.middleware
async def gate(request, handler):
    try:
        check(request)
    except ApiError as exc:
        note(request, exc)
        return web.json_response({"success": False, **exc.body}, status=exc.status)
    return await handler(request)
