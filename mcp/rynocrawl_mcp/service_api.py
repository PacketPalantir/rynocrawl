"""Requests to the service, on its /v2 API or its session API: api() and its failures,
rule 1's allowlisted post(), the /v2 API's key, the words for each refusal, and the
limits GET / reports."""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .errors import NoAnswer, ToolError
from .pinning import OPENER, PinMismatch, session_opener
from .settings import ALLOW, API, API_KEY_FILE, API_KEY_MAX, API_KEY_RE, LOG, PATHS, SESSION_API
from .state import PROFILE
from .tokens import session_token


# The service's /v2 limits, as GET / reports them (its api_limits()): a whole crawl
# and a whole map, in seconds, and the most URLs a map returns. Read when the client starts, with the
# search flag below, or else by the first call that needs them; until a read
# succeeds, the service's defaults.
API_LIMITS = {"crawlS": 300, "mapS": 100, "mapUrls": 5000}
_api_limits: dict[str, float] = {}
# Seconds a call waits past the service's own bound, for the reply to be made and sent.
MARGIN_S = 30
# Whether the service offers search, as its GET / said when this client started. It
# decides the tool list and the instructions once, before the first tools/list. Search
# stays on when GET / could not be read or did not say: every service before 0.2.0
# offered it, and its GET / has no search field.
_service: dict[str, bool] = {"search": True}
# Seconds the client waits for that GET / before it answers initialize without it.
START_READ_S = 10


def read_root(timeout):
    """GET / on the API: its body when it answers 200, else {}. Keeps the limits it reports.
    A service that cannot be reached raises the ToolError a call would have."""
    status, data = api("GET", "/", None, timeout, Port(API) if API else v2_port())
    if status != 200:
        return {}
    got = data.get("limits")
    if isinstance(got, dict):
        for k in API_LIMITS:
            v = got.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 10**7:
                _api_limits[k] = v
    return data


def service_limits():
    """The service's /v2 limits, read once. A service that cannot be reached raises the
    ToolError the call would have; one that answers GET / without limits gets the defaults."""
    if not _api_limits:
        read_root(25)
    return {**API_LIMITS, **_api_limits}


def read_service():
    """At start: whether the service offers search, and its limits, from one GET /.

    Only "search": false in a 200 turns search off. A service that is down keeps it,
    and the first call that needs the limits reads GET / again."""
    try:
        data = read_root(START_READ_S)
    except ToolError as e:
        print(f"rynocrawl-mcp: GET / at start: {e} Search stays on.", file=LOG, flush=True)
        return
    if data.get("search") is False:
        _service["search"] = False
        print("rynocrawl-mcp: search is off: the service's GET / says it has none", file=LOG, flush=True)


def offers_search():
    """Whether to offer the search tool and speak of search."""
    return _service["search"]


def wait_s(bound):
    """The seconds a call waits for a service bound of bound seconds."""
    return int(bound) + 1 + MARGIN_S


# --- talking to the service ---------------------------------------------------


@dataclass(frozen=True)
class Port:
    """Where a call goes: a base URL, the headers it carries there, and the opener that
    reaches it (OPENER when None). api() goes to the /v2 API when it is given none."""

    base: str
    # Kept out of repr: the headers carry a key or a token.
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    opener: urllib.request.OpenerDirector | None = None


def api_key():
    """The /v2 API's key from RYNOCRAWL_API_KEY_FILE, or None when the setting is unset.
    ToolError, naming the file and never its contents, when it holds no key. The file is
    read on every /v2 call, so a call sends the key the file holds when it starts."""
    if not API_KEY_FILE:
        return None
    path = os.path.expanduser(API_KEY_FILE)
    try:
        with open(path, encoding="ascii") as f:
            key = f.read(API_KEY_MAX + 2).strip()
    except OSError as e:
        # A key pasted into the setting passes as an absolute path when it starts with /.
        # This error names the setting and never quotes its value.
        raise ToolError(
            "Could not read the API key from the file RYNOCRAWL_API_KEY_FILE names "
            f"({e.strerror or type(e).__name__}). Tell the user."
        ) from None
    except UnicodeError:
        key = ""
    if len(key) > API_KEY_MAX or not API_KEY_RE.fullmatch(key):
        raise ToolError(
            f"{path} does not hold an API key: one line of at most {API_KEY_MAX} letters, digits "
            "and -._~+/, with any = at its end. Tell the user; nothing was sent."
        )
    return key


def v2_port():
    """Where a /v2 call goes: the API, with its key in Authorization when one is set. With no
    RYNOCRAWL_API_URL, the session port, which answers /v2 for a token API_CALLERS names."""
    if not API:
        return Port(SESSION_API, {"Authorization": f"Bearer {session_token()}"}, session_opener())
    key = api_key()
    return Port(API, {"Authorization": f"Bearer {key}"} if key else {})


def api(method, path, body=None, timeout=60, port=None):
    port = port or Port(API)
    base = port.base
    data = json.dumps(body).encode() if body is not None else None
    # The service's front door refuses a POST that is not application/json, and any request
    # with an Origin header. These two headers come last, so no port's headers replace them,
    # and urllib adds no Origin.
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={**port.headers, "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with (port.opener or OPENER).open(req, timeout=timeout) as r:
            return r.status, parse(r.read())
    except urllib.error.HTTPError as e:
        with e:
            if 300 <= e.code < 400:
                # The Location is not named: it is whatever answered's own text.
                raise ToolError(
                    f"rynocrawl ({base}) answered {e.code}, a redirect, which this client never "
                    "follows: the request went nowhere else. The service does not redirect, so "
                    "either the setting names something in front of it or something on the path "
                    "is answering in its place. Tell the user; do not retry."
                ) from None
            return e.code, parse(e.read())
    except urllib.error.URLError as e:
        # urllib wraps a failure to connect or to send; the service never had the request.
        raise unreachable(base, timeout, e.reason) from None
    except TimeoutError:
        raise NoAnswer(
            f"rynocrawl ({base}) did not answer within {timeout} s. Either it is down, "
            "the page is still loading, or this host cannot reach it."
        ) from None
    except (OSError, http.client.HTTPException) as e:
        raise NoAnswer(f"rynocrawl ({base}) dropped the connection before it answered ({e}).") from None


def unreachable(base, timeout, reason):
    """The ToolError for a request that never reached the service."""
    if isinstance(reason, TimeoutError):
        return ToolError(
            f"rynocrawl ({base}) did not answer within {timeout} s. Either it is "
            "down or this host cannot reach it."
        )
    if isinstance(reason, PinMismatch):
        return ToolError(
            f"rynocrawl's session port ({base}) is not the one this client pins: "
            f"{reason}. Nothing was sent. Either the service has a new key and "
            "RYNOCRAWL_SESSION_PIN needs its pin, or something on the path is "
            "answering in its place. Tell the user; do not work around it."
        )
    if PROFILE["relay"] and base == PROFILE["relay"]:
        return ToolError(
            f"The browser relay at {base} refused the connection ({reason}): the "
            "relay on this host is not running. The browser is unavailable; carry "
            "on without it."
        )
    return ToolError(
        f"rynocrawl ({base}) refused or dropped the connection ({reason}). Either "
        "the service is down or this host cannot reach it."
    )


def parse(raw):
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        return {"error": raw[:300].decode("utf-8", "replace")}
    return data if isinstance(data, dict) else {"data": data}


def post(endpoint, body, timeout):
    extra = set(body) - set(ALLOW[endpoint])
    if extra:
        raise ToolError(
            f"Internal error: {sorted(extra)} is outside the {endpoint} allowlist; nothing was sent."
        )
    status, data = api("POST", PATHS[endpoint], body, timeout, v2_port())
    if status >= 400 or data.get("success") is False:
        raise ToolError(explain(status, data))
    return data


def explain(status, data):
    """Rule 4: name the real cause."""
    details = data.get("details") if isinstance(data.get("details"), list) else []
    unknown = [
        k
        for d in details
        if isinstance(d, dict) and d.get("code") == "unrecognized_keys"
        for k in d.get("keys", [])
    ]
    if unknown:
        return (
            f"rynocrawl does not accept {', '.join(f'`{k}`' for k in unknown)}. Its API has "
            "changed under this client: run `server.py --self-test` and update the allowlist."
        )
    gate = gate_refusal(status, data, "RYNOCRAWL_API_URL") or key_refusal(status, data)
    if gate:
        return gate
    error = str(data.get("error") or "no message")
    code = f"{data['code']}: " if data.get("code") else ""
    if status == 400:
        issues = (
            "; ".join(
                f"{'.'.join(str(x) for x in d.get('path') or []) or 'body'}: {d.get('message')}"
                for d in details
                if isinstance(d, dict)
            )
            or error
        )
        return f"rynocrawl rejected the request: {issues}"
    if status == 408:
        return f"rynocrawl timed out loading the page (HTTP 408): {code}{error}"
    if status == 429:
        return (
            f"rynocrawl refused it as rate limited (HTTP 429): {error}. Do not retry; wait, "
            "or do without this site."
        )
    return f"rynocrawl answered HTTP {status}: {code}{error}"


# The refusals of the service's front door, which judges a request by its headers
# before it reads the body. Each is a fault in how this client reaches the service.
GATE = {
    "HOST_REFUSED": (
        "the request's Host is neither an IP address nor a name in the service's API_HOSTS. "
        "{setting} names the service by a host name it does not list: give its address there, "
        "or add the name to API_HOSTS"
    ),
    "ORIGIN_REFUSED": (
        "the request carried an Origin header, as a request from a web page does. This client "
        "sends none, so something between it and the service added one"
    ),
}
UNSUPPORTED = (
    "the request's Content-Type is not application/json. This client always sends "
    "application/json, so something between it and the service changed it"
)


def gate_refusal(status, data, setting):
    """The words for a request the service's front door refused, or None for any other answer."""
    code = data.get("code") if isinstance(data.get("code"), str) else ""
    if status == 403 and code in GATE:
        why = GATE[code].format(setting=setting)
    elif status == 415:
        why = UNSUPPORTED
    else:
        return None
    said = f" It said: {data['error']}." if data.get("error") else ""
    return (
        f"rynocrawl refused the request at its front door (HTTP {status}{' ' + code if code else ''}): "
        f"{why}.{said} The cause is the configuration between this client and the service. The "
        "site is fine, and every request will be refused the same way until the configuration "
        "changes. Do not retry; tell the user."
    )


def key_refusal(status, data):
    """The words for a /v2 call refused for its key or token, or None for any other answer."""
    if status == 403 and data.get("code") == "API_REFUSED":
        return (
            f"rynocrawl refused the request (HTTP 403 API_REFUSED): {data.get('error')}. The site is "
            "fine, and every request will be refused the same way until the service's API_CALLERS "
            "names this client's token. Do not retry; tell the user."
        )
    if status != 401:
        return None
    if not API:
        why = "the service does not know this client's session token. Its SESSION_CALLERS holds the hash"
    elif API_KEY_FILE:
        why = (
            f"the service does not take the key in {os.path.expanduser(API_KEY_FILE)}. Either the "
            "key in that file or the service's API_KEYS changed"
        )
    else:
        why = (
            "the service requires an API key, and this client sends none. RYNOCRAWL_API_KEY_FILE "
            "names the file that holds it"
        )
    code = data.get("code") if isinstance(data.get("code"), str) else ""
    said = f" It said: {data['error']}." if data.get("error") else ""
    return (
        f"rynocrawl refused the request (HTTP 401{' ' + code if code else ''}): {why}.{said} The "
        "site is fine, and every request will be refused the same way until the key is right. Do "
        "not retry; tell the user."
    )
