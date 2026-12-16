"""Tests that no log line carries a URL's userinfo, run inside the image.

A caller may load http://user:secret@site.example/, and a page may link to
one. The service's log is read by more people than the caller, so the part
before the @ stays out of it. A failed load is logged with its error's first
line, and a browser error can quote the URL it was given.

Firefox's own errors for a reset, a timeout, a download and a 204 name no URL.
So the errors that quote one are put in the browser's place here, worded as
Playwright words them, and each is driven through a real request: a scrape, a
map, a session's open and its navigation. Every line the service logs while
one runs is caught, at DEBUG. tests/harness.py says how the tests are kept off
real sites, and tests/run.sh runs this file.
"""

import hashlib
import json
import logging
import os
import sys
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import expect


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


harness.load_service(
    {
        "DATA_DIR": "/tmp/logs-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s" % sha("agent-token"),
        "SESSION_SOURCES": "127.0.0.1/32",
        "SESSION_DENY_DOMAINS": "denied.test",
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "150",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "200",
    }
)

from rynocrawl import api, base, browser, gate, session_port, urls

from aiohttp import web
from playwright.async_api import Error, Page, Route

SESSIONS = ""  # main() sets it: the base URL of the session port's app

# The userinfo every test URL carries. No log line may hold the password, or
# the start of it that a cut would leave.
USER, SECRET = "user", "s3cret"


def with_login(path, host="site.test", secret=SECRET):
    return "http://%s:%s@%s:%d%s" % (USER, secret, host, harness.SITE_PORT, path)


# A browser error that quotes the URL it was given, as Playwright words one.
# %(url)s is the URL as the caller wrote it, and %(inside)s the same URL
# escaped, as it stands in another URL's query.
WORDINGS = [
    'Page.goto: Navigation to "%(url)s" is interrupted by another navigation to "%(url)s"',
    "Page.goto: net::ERR_CONNECTION_RESET at %(url)s",
    "Page.goto: NS_ERROR_FAILURE at http://site.test/?next=%(inside)s",
    # Long enough that the cut at 300 characters lands inside the password.
    "Page.goto: " + "x" * 273 + " %(url)s",
]

quoting: list[str] = []  # the wording the browser's place answers with, when set
real_goto = Page.goto
real_continue = Route.continue_


def quoted(url):
    return quoting[0] % {"url": url, "inside": quote(url, safe="")}


async def goto(self, url, **kwargs):
    if quoting and USER in url:
        raise Error(quoted(url))
    return await real_goto(self, url, **kwargs)


class Quoting:
    """While a with block runs, a navigation to a URL with the test's userinfo fails
    with wording, the URL quoted in it."""

    def __init__(self, wording):
        self.wording = wording

    def __enter__(self):
        quoting[:] = [self.wording]
        Page.goto = goto  # type: ignore[method-assign]

    def __exit__(self, *exc):
        quoting.clear()
        Page.goto = real_goto  # type: ignore[method-assign]


class Lines(logging.Handler):
    """Every line the service logs while a with block runs, at any level."""

    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def __enter__(self):
        log = harness.service_log()
        self.was = log.level, log.propagate
        log.addHandler(self)
        log.setLevel(logging.DEBUG)
        log.propagate = False
        return self

    def __exit__(self, *exc):
        log = harness.service_log()
        log.removeHandler(self)
        log.setLevel(self.was[0])
        log.propagate = self.was[1]

    def clean(self, what, host="site.test", begins=None):
        """No line holds the userinfo, and one names host. begins is how the line
        that carries the error begins, when the test knows it is written."""
        for line in self.lines:
            low = line.lower()
            expect(SECRET[:3] not in low, "%s: a log line holds the password: %s" % (what, line))
            expect(
                USER + ":" not in low and USER + "%3a" not in low, "%s: userinfo logged: %s" % (what, line)
            )
        expect(
            any(host in line for line in self.lines), "%s: no line names %s: %s" % (what, host, self.lines)
        )
        if begins:
            found = [line for line in self.lines if line.startswith(begins)]
            expect(found, "%s: no line begins %r: %s" % (what, begins, self.lines))
            return found[0]
        return None


async def site_handler(fx, request):
    return web.Response(text="<!doctype html><title>Ok</title><p>ok</p>", content_type="text/html")


async def post(http, path, body, sessions=False):
    headers = {"Authorization": "Bearer agent-token"} if sessions else {}
    async with http.post((SESSIONS if sessions else harness.API) + path, json=body, headers=headers) as r:
        return r.status, await r.json(content_type=None)


# -- the helper, on text alone ------------------------------------------------------------


async def t_bare(http, fx):
    """Userinfo goes from each spelling of a URL, inside any message, and the host stays."""
    bare = urls.bare
    cases = {
        # As a caller writes it, alone and inside a browser's words.
        "http://user:s3cret@site.test:8080/p?q=1": "http://site.test:8080/p?q=1",
        "https://user@site.test/": "https://site.test/",
        'Navigation to "http://user:s3cret@site.test/a" is interrupted by another navigation to '
        '"http://user:s3cret@site.test/b"': 'Navigation to "http://site.test/a" is interrupted by another '
        'navigation to "http://site.test/b"',
        "net::ERR_ABORTED at http://user:s3cret@site.test/x; maybe detached?": "net::ERR_ABORTED at "
        "http://site.test/x; maybe detached?",
        "ws://user:s3cret@site.test/socket": "ws://site.test/socket",
        # A password that holds an @, written out or escaped.
        "http://user:s3@cret@site.test/": "http://site.test/",
        "http://user:s3cret%40more@site.test/": "http://site.test/",
        "http://user%3As3cret%40site.test/": "http://site.test/",
        # The backslash forms: for slashes, and before the @.
        "http:\\\\user:s3cret@site.test\\p": "http:\\\\site.test\\p",
        "http://user:s3cret\\@site.test/": "http://site.test/",
        "http://user:s3cret%5c@site.test/": "http://site.test/",
        # No slashes after the scheme, which the browser reads as the same URL.
        "http:user:s3cret@site.test/": "http:site.test/",
        # A URL inside another URL's query, escaped once and twice.
        "http://site.test/?next=http%3A%2F%2Fuser%3As3cret%40other.test%2Fp&x=1": "http://site.test/"
        "?next=http%3A%2F%2Fother.test%2Fp&x=1",
        "http://site.test/?next=http%253A%252F%252Fuser%253As3cret%2540other.test%252Fp": "http://site.test/"
        "?next=http%253A%252F%252Fother.test%252Fp",
        "http://a:b@site.test/?next=http://user:s3cret@other.test/": "http://site.test/?next=http://other.test/",
    }
    for text, want in cases.items():
        expect(bare(text) == want, "%r became %r, wanted %r" % (text, bare(text), want))
    # Text with no userinfo is left as it is.
    for text in (
        "Page.goto: NS_ERROR_NET_RESET",
        "http://site.test/@user/post?to=a@b.test",
        "site.test, at 127.0.0.1, is a private, denied or non-routable address",
        "outcome site=site.test result=error wall=- status=- via=api caller=10.0.0.5/mcp ms=12",
        "mail a@b.test at 10:30: done",
        "",
    ):
        expect(bare(text) == text, "%r became %r" % (text, bare(text)))
    # An error's line for the log is cut after the userinfo goes, never inside it.
    long = RuntimeError(
        "x" * 284 + " http://user:s3cret@site.test/\nsecond line http://user:s3cret@site.test/"
    )
    line = base.log_line(long)
    expect(line == "x" * 284 + " http://site.tes", repr(line))
    expect(base.log_line(RuntimeError("")) == "RuntimeError", base.log_line(RuntimeError("")))
    # A refusal's line, which the API and the session port write for an ApiError.
    said = gate.refusal(
        base.ApiError(500, "could not load http://user:s3cret@site.test/x", code="SCRAPE_FAILED")
    )
    expect(said == "500 SCRAPE_FAILED: could not load http://site.test/x", said)


# -- the API ----------------------------------------------------------------------------


async def t_scrape(http, fx):
    for wording in WORDINGS:
        for url in (with_login("/x"), with_login("/x", secret=SECRET + "%40more")):
            with Lines() as log, Quoting(wording):
                st, b = await post(http, "/v2/scrape", {"url": url})
            expect(st in (200, 500), "scrape: %s %s" % (st, b))
            line = log.clean(wording[:40], begins="api scrape failed site.test for ")
            expect(":" in line.split(" after ")[1], line)
            # The outcome line is as it was: the site, and a word for the result.
            outcomes = [x for x in log.lines if x.startswith("outcome ")]
            expect(len(outcomes) == 1, "outcome lines: %s" % outcomes)
            expect(
                outcomes[0].startswith("outcome site=site.test result=error wall=- status=- via=api caller="),
                outcomes[0],
            )
    expect(not fx.seen, "a load the test failed reached the site: %s" % fx.seen)


async def t_map(http, fx):
    """A map's robots.txt and sitemap are read at the start URL's own origin, userinfo and all."""
    with Lines() as log, Quoting(WORDINGS[0]):
        st, b = await post(http, "/v2/map", {"url": with_login("/"), "sitemap": "only"})
    expect(st == 200, "map: %s %s" % (st, b))
    log.clean("a map's files", begins="api map could not read robots.txt: ")


async def t_handler(http, fx):
    """An error no handler expected is logged by the API's last catch, and the session port's."""
    text = "unexpected: could not read http://%s:%s@site.test/x" % (USER, SECRET)

    async def broken(*args, **kwargs):
        raise RuntimeError(text)

    was = api.scrape_doc, session_port.first_page
    api.scrape_doc, session_port.first_page = broken, broken
    try:
        with Lines() as log:
            st, b = await post(http, "/v2/scrape", {"url": with_login("/x")})
        # What the caller is told is as it was.
        expect(st == 500 and b.get("error") == text, "scrape: %s %s" % (st, b))
        line = log.clean("the API's last catch", begins="api /v2/scrape failed: ")
        expect(line == "api /v2/scrape failed: unexpected: could not read http://site.test/x", line)
        with Lines() as log:
            st, b = await post(http, "/session/open", {"url": with_login("/x")}, sessions=True)
        expect(st == 500 and b.get("error") == text, "open: %s %s" % (st, b))
        line = log.clean("the session port's last catch", begins="session API sessionopen failed: ")
        expect(line.endswith("failed: unexpected: could not read http://site.test/x"), line)
    finally:
        api.scrape_doc, session_port.first_page = was


async def t_refused(http, fx):
    # Read two ways: refused in the service's own words.
    url = "http://%s:%s\\@site.test:%d/x" % (USER, SECRET, harness.SITE_PORT)
    gate._logged.clear()
    with Lines() as log:
        st, b = await post(http, "/v2/scrape", {"url": url})
    expect(st == 400 and b.get("code") == "URL_AMBIGUOUS", "scrape: %s %s" % (st, b))
    log.clean("a URL read two ways", host="/v2/scrape", begins="api refused POST /v2/scrape from ")
    # On the deny list: refused by name, and the name is logged.
    with Lines() as log:
        st, b = await post(http, "/v2/scrape", {"url": with_login("/x", "denied.test")})
    expect(st == 403 and b.get("code") == "TARGET_REFUSED", "scrape: %s %s" % (st, b))
    line = log.clean("a denied name", host="denied.test", begins="api refused POST /v2/scrape from ")
    expect("403 TARGET_REFUSED: refused: denied.test is on the deny list" in line, line)
    expect(not fx.seen, "a refused URL reached the site: %s" % fx.seen)


# -- sessions ---------------------------------------------------------------------------


async def t_session(http, fx):
    with Lines() as log:
        # An open whose navigation fails, the URL quoted in the browser's words.
        with Quoting(WORDINGS[0]):
            st, b = await post(http, "/session/open", {"url": with_login("/x")}, sessions=True)
        expect(st == 200, "open: %s %s" % (st, b))
        sid = b["id"]
        try:
            # The caller is told what it was told before: its own URL, in the browser's words.
            expect(
                b["notes"] == ["navigation failed: " + WORDINGS[0] % {"url": with_login("/x")}], b["notes"]
            )
            for wording in WORDINGS[1:]:
                with Quoting(wording):
                    st, b = await post(
                        http, "/session/navigate", {"id": sid, "url": with_login("/x")}, sessions=True
                    )
                expect(
                    st == 200 and any("navigation failed" in n for n in b["notes"]),
                    "navigate: %s %s" % (st, b),
                )
            # A request the session could not route, the browser's error quoting it.
            quoting[:] = [WORDINGS[0].replace("Page.goto", "Route.continue_")]

            async def broken(self, **kwargs):
                raise Error(quoted(with_login("/y")))

            Route.continue_ = broken  # type: ignore[method-assign]
            try:
                st, b = await post(
                    http, "/session/navigate", {"id": sid, "url": with_login("/y")}, sessions=True
                )
            finally:
                Route.continue_ = real_continue  # type: ignore[method-assign]
                quoting.clear()
            expect(st == 200, "navigate: %s %s" % (st, b))
            # Refusals: a URL read two ways, and a name on the deny list.
            two_ways = "http://%s:%s\\@site.test:%d/x" % (USER, SECRET, harness.SITE_PORT)
            for url in (two_ways, with_login("/x", "denied.test")):
                st, b = await post(http, "/session/navigate", {"id": sid, "url": url}, sessions=True)
                expect(
                    st == 200 and any(n.startswith("refused: ") for n in b["notes"]),
                    "navigate: %s %s" % (st, b),
                )
        finally:
            await post(http, "/session/close", {"id": sid}, sessions=True)
    line = log.clean("a session", begins="session agent/%s: routing site.test failed: " % sid)
    expect(
        line.endswith('interrupted by another navigation to "http://site.test:%d/y"' % harness.SITE_PORT),
        line,
    )
    refused = [x for x in log.lines if " refused: " in x]
    expect(
        len(refused) == 2 and "denied.test is on the deny list" in refused[1], "refusal lines: %s" % refused
    )
    expect(any(x.endswith(" loads site.test") for x in log.lines), "no line of a load: %s" % log.lines)
    expect(not fx.seen, "a navigation the test failed reached the site: %s" % fx.seen)
    print("      %d log lines read" % len(log.lines))
    if os.environ.get("SHOW"):
        print(json.dumps(log.lines, indent=1))


async def main():
    global SESSIONS
    fx = harness.Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    sessions = web.AppRunner(session_port.session_app(), access_log=None)
    await sessions.setup()
    tcp = web.TCPSite(sessions, "127.0.0.1", 0)
    await tcp.start()
    SESSIONS = "http://127.0.0.1:%d" % harness.bound_port(tcp)
    tests = [
        ("userinfo goes from every spelling of a URL", t_bare),
        ("a failed scrape's log lines", t_scrape),
        ("a map's unread file", t_map),
        ("an error no handler expected", t_handler),
        ("a refused URL's log lines", t_refused),
        ("a session's log lines", t_session),
    ]

    async def cleanup():
        fx.seen.clear()
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")

    try:
        return await harness.run(tests, api.api_app(), fx, after_each=cleanup)
    finally:
        await sessions.cleanup()


if __name__ == "__main__":
    harness.main(main)
