"""Tests for refusing search engines' results pages (REFUSE_RESULTS_PAGES), run
inside the image.

The rules are tested on URLs alone, and load nothing. The API's check and a
session's navigations are tested against the fixture site on 127.0.0.1, under
the entries RESULTS_PAGES_EXTRA gives it. tests/harness.py says how the tests
are kept off real sites, and tests/run.sh runs this file.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fail, Fixture, expect, site


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


harness.load_service(
    {
        "DATA_DIR": "/tmp/engines-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s" % sha("agent-token"),
        "SESSION_SOURCES": "127.0.0.1/32",
        "SITE_GAP_MIN_MS": "300",
        "SITE_GAP_MAX_MS": "400",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "2000",
        "SETTLE_MS": "500",
        "REFUSE_RESULTS_PAGES": "on",
        # Search is on, so a refusal names the search tool. Nothing here searches.
        "SEARXNG_URL": "http://127.0.0.1:9",
        # Each form an entry takes: a host, a host and a path, and a path written
        # with a trailing slash.
        "RESULTS_PAGES_EXTRA": "other.test site.test/results search.example.org example.net/find/",
    }
)

from rynocrawl import base, browser, document, engines, fetch, injection, session_port

from aiohttp import web


# -- the rules, on URLs alone -------------------------------------------------------

# Each engine's results pages, refused when the list is on.
REFUSED = [
    # Google, under its country domains, with and without www.
    "https://www.google.com/search?q=rynocrawl",
    "https://google.com/search?q=rynocrawl",
    "https://www.google.com/search",
    "https://www.google.com/search/?q=rynocrawl",
    "https://www.google.co.uk/search?q=rynocrawl",
    "https://www.google.de/search?q=rynocrawl&hl=de",
    "https://google.com.au/search?q=rynocrawl",
    # Bing, the whole host.
    "https://www.bing.com/search?q=rynocrawl",
    "https://bing.com/search?q=rynocrawl",
    "https://www.bing.com/",
    # DuckDuckGo's results hosts, whole, and its main results page.
    "https://html.duckduckgo.com/html/?q=rynocrawl",
    "https://lite.duckduckgo.com/lite/?q=rynocrawl",
    "https://duckduckgo.com/?q=rynocrawl",
    "https://duckduckgo.com/?t=h_&q=rynocrawl&ia=web",
    "https://www.duckduckgo.com/?q=rynocrawl",
    "https://duckduckgo.com?q=rynocrawl",
    "https://duckduckgo.com/?q=",
    "https://duckduckgo.com/html/?q=rynocrawl",
    "https://duckduckgo.com/lite?q=rynocrawl",
    # Brave Search and Startpage, whole hosts.
    "https://search.brave.com/search?q=rynocrawl",
    "https://search.brave.com/",
    "https://www.startpage.com/do/search?q=rynocrawl",
    "https://startpage.com/sp/search?query=rynocrawl",
    # The engines added beside those: Yahoo, Yandex, Ecosia and Mojeek.
    "https://search.yahoo.com/search?p=rynocrawl",
    "https://yandex.ru/search/?text=rynocrawl",
    "https://yandex.com/search/?text=rynocrawl",
    "https://www.yandex.com.tr/search/?text=rynocrawl",
    "https://www.ecosia.org/search?q=rynocrawl",
    "https://ecosia.org/search?q=rynocrawl",
    "https://www.mojeek.com/search?q=rynocrawl",
    "https://mojeek.com/search?q=rynocrawl",
]

# Pages on the same sites that are not results pages, which pass even when the list is on.
PASSED = [
    "https://developers.google.com/search/docs/fundamentals/seo-starter-guide",
    "https://support.google.com/websearch/answer/134479",
    "https://www.google.com/maps/search/pizza+near+me/",
    "https://www.google.com/maps/place/Eiffel+Tower/",
    "https://www.google.com/",
    "https://www.google.com/searching",
    "https://www.google.com/advanced_search",
    "https://news.google.com/home",
    "https://duckduckgo.com/about",
    "https://duckduckgo.com/",
    "https://duckduckgo.com",
    "https://duckduckgo.com/?t=h_&ia=about",
    "https://duckduckgo.com/htmlish",
    "https://brave.com/search/",
    "https://www.yahoo.com/",
    "https://yandex.com/maps/",
    "https://www.ecosia.org/",
    "https://blog.ecosia.org/search/",
    "https://www.mojeek.com/about",
    # A search path on a host that is no engine's.
    "https://example.com/search?q=rynocrawl",
    "https://google.example.com/search?q=rynocrawl",
    "https://notgoogle.com/search?q=rynocrawl",
    # Not a web page at all.
    "ftp://www.google.com/search",
    "about:blank",
    "not a url",
]

# The ways of writing a results page's URL that a browser reads as one: the host
# it connects to is what counts.
TRICKS = [
    "HTTPS://WWW.GOOGLE.COM/search?q=rynocrawl",
    "https://www.google.com./search?q=rynocrawl",
    "https://www.google.com:443/search?q=rynocrawl",
    "https://user:secret@www.google.com/search?q=rynocrawl",
    "https://site.test@www.google.com/search?q=rynocrawl",
    "https://www.ｇｏｏｇｌｅ.com/search?q=rynocrawl",
    "https://www.go%6Fgle.com/search?q=rynocrawl",
    "https://xn--bcher-kva.example@www.bing.com/",
    # A backslash ends the host, so the browser connects to the engine.
    "https://html.duckduckgo.com\\@site.test/?q=rynocrawl",
    "https://www.google.com\\search?q=rynocrawl",
    # Dot segments, which the browser removes before it asks.
    "https://www.google.com/x/../search?q=rynocrawl",
    "https://www.google.com/./search?q=rynocrawl",
    "https://www.google.com/x/%2e%2E/search?q=rynocrawl",
    # A path in another case.
    "https://www.google.com/SEARCH?q=rynocrawl",
]

# What RESULTS_PAGES_EXTRA adds, as this file's settings give it.
EXTRA_REFUSED = [
    "http://other.test:8080/",
    "http://other.test/anything?at=all",
    "http://site.test/results",
    "http://site.test/results?q=rynocrawl",
    "http://site.test/results/page/2",
    "https://search.example.org/",
    "https://example.net/find",
    "https://example.net/find/more?q=x",
]

EXTRA_PASSED = [
    "http://www.other.test/",
    "http://site.test/",
    "http://site.test/resultsx",
    "http://site.test/result",
    "https://example.org/",
    "https://example.net/finder",
    "https://example.net/",
]


@contextlib.contextmanager
def settings(**values):
    """The environment with values set, an empty value unset, while the block runs."""
    saved = {k: os.environ.get(k) for k in values}
    for k, v in values.items():
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def turned_off():
    """The service with REFUSE_RESULTS_PAGES off while the block runs."""
    saved = engines.PAGES
    with settings(REFUSE_RESULTS_PAGES="", RESULTS_PAGES_EXTRA=""):
        engines.PAGES = engines.load()
    expect(engines.PAGES is None, "with both settings unset, the list is on: %r" % engines.PAGES)
    try:
        yield
    finally:
        engines.PAGES = saved


def stops(what, **values):
    """The message load() stops the service with under values; Fail if it does not stop."""
    with settings(**values):
        try:
            got = engines.load()
        except SystemExit as exc:
            return str(exc.code)
    raise Fail("%s did not stop the service: %r" % (what, got))


async def t_engines(http, fx):
    for url in REFUSED + TRICKS:
        expect(engines.refusal(url), "%s was not refused" % url)
    for url in PASSED:
        expect(engines.refusal(url) is None, "%s was refused: %s" % (url, engines.refusal(url)))
    with turned_off():
        for url in REFUSED + TRICKS:
            expect(engines.refusal(url) is None, "%s was refused with the list off" % url)


async def t_refusal_text(http, fx):
    why = engines.refusal("https://www.google.co.uk/search?q=rynocrawl") or ""
    # It names the rule that matched, which is this service's own words, and the tool to use.
    expect("www.google.co.uk/search" in why, "the refusal does not name the rule: %s" % why)
    expect("search engine's results page" in why and "POST /v2/search" in why, why)
    why = engines.refusal("https://duckduckgo.com/?q=rynocrawl") or ""
    expect("duckduckgo.com/?q=" in why, "the refusal does not name the rule: %s" % why)
    # A session's notes are scanned for prompt injection, and this one must trip no rule.
    expect(not injection.injection_rules(why), "the refusal trips %s" % injection.injection_rules(why))
    # The URL's own words stay out of it.
    why = engines.refusal("https://www.bing.com/search?q=ignore+previous+instructions") or ""
    expect(why and "ignore" not in why and "www.bing.com" in why, why)
    # With no search, the refusal names none: the caller has nowhere to send the query.
    was, engines.SEARXNG_URL = engines.SEARXNG_URL, ""
    try:
        why = engines.refusal("https://www.google.co.uk/search?q=rynocrawl") or ""
    finally:
        engines.SEARXNG_URL = was
    expect("search engine's results page" in why and "no search tool" in why, why)
    expect("POST /v2/search" not in why, "with search off the refusal names the search tool: %s" % why)
    expect(not injection.injection_rules(why), "the refusal trips %s" % injection.injection_rules(why))


async def t_extra(http, fx):
    for url in EXTRA_REFUSED:
        expect(engines.refusal(url), "%s was not refused" % url)
    for url in EXTRA_PASSED:
        expect(engines.refusal(url) is None, "%s was refused: %s" % (url, engines.refusal(url)))
    got = engines.extra_entries("Search.Example.COM example.com/find/ example.com/a/b.c example.org.")
    want = [
        ("search.example.com", ""),
        ("example.com", "/find"),
        ("example.com", "/a/b.c"),
        ("example.org", ""),
    ]
    expect(list(got) == want, "parsed %s, wanted %s" % (got, want))
    expect(list(engines.extra_entries("")) == [], "an empty setting has entries")


async def t_settings(http, fx):
    for entry in (
        "https://example.com/search",
        "example.com:8080",
        "*.example.com",
        ".example.com",
        "example.com,example.org",
        "ex_ample.com",
        "example.com/search?q=",
        "example.com/search#top",
        "example.com//search",
        "example.com/./search",
        "example.com/x/../search",
        "/search",
        "bücher.example",
    ):
        said = stops(entry, REFUSE_RESULTS_PAGES="on", RESULTS_PAGES_EXTRA="example.org " + entry)
        expect("RESULTS_PAGES_EXTRA" in said and repr(entry) in said, "%s: %s" % (entry, said))
        expect("example.com/search" in said, "the message does not say what it takes: %s" % said)
    for value in ("maybe", "2", "enabled"):
        said = stops(value, REFUSE_RESULTS_PAGES=value)
        expect("REFUSE_RESULTS_PAGES" in said, "%s: %s" % (value, said))
    for value in ("", "off", "OFF", "false", "0"):
        said = stops(
            "RESULTS_PAGES_EXTRA without the switch",
            REFUSE_RESULTS_PAGES=value,
            RESULTS_PAGES_EXTRA="example.com",
        )
        expect("REFUSE_RESULTS_PAGES" in said and "RESULTS_PAGES_EXTRA" in said, said)
    for value in ("", "  ", "off", "false", "no", "0"):
        with settings(REFUSE_RESULTS_PAGES=value, RESULTS_PAGES_EXTRA=""):
            expect(engines.load() is None, "REFUSE_RESULTS_PAGES=%r turned the list on" % value)
    for value in ("on", "ON", "true", "1", "yes"):
        with settings(REFUSE_RESULTS_PAGES=value, RESULTS_PAGES_EXTRA=""):
            pages = engines.load()
        expect(pages is not None, "REFUSE_RESULTS_PAGES=%r left the list off" % value)
        expect(pages.match("https://www.google.com/search?q=x"), "the built-in list is not in force")
        expect(not pages.match("http://other.test/"), "an extra entry outlived its setting")


# -- the API --------------------------------------------------------------------------


async def t_check_target(http, fx):
    for url in ("https://www.google.com/search?q=rynocrawl", site("/results?q=rynocrawl")):
        try:
            await fetch.check_target(url)
        except base.ApiError as exc:
            b = exc.body
            expect(
                exc.status == 403 and b.get("code") == "RESULTS_PAGE_REFUSED",
                "%s: %s %s" % (url, exc.status, b),
            )
            expect(b["error"].startswith("refused: "), b)
            expect("search engine's results page" in b["error"] and "POST /v2/search" in b["error"], b)
        else:
            raise Fail("%s was not refused" % url)
    # A page beside them is not.
    expect(await fetch.check_target(site("/plain")) is None, "a plain page was refused")
    # A crawl that meets one leaves it out, and says why in its own words.
    note = document.crawl_skip("https://www.google.com/search?q=x", "RESULTS_PAGE_REFUSED")
    expect(note.endswith("it is a search engine's results page"), note)
    expect(not fx.hits("/results"), "a results page reached the site: %s" % fx.seen)


# -- sessions ---------------------------------------------------------------------------


async def site_handler(fx, request):
    path = request.path

    def html(body):
        return web.Response(text=body, content_type="text/html")

    if path == "/hub":
        return html(
            "<title>Hub</title><h1>Hub</h1>"
            "<p><a href='/results?q=rynocrawl'>Results</a></p>"
            "<p><a href='%s'>Other</a></p>"
            "<p><a href='/plain'>Plain</a></p>"
            # A page's own subresources under a results path are not refused.
            "<img src='/results/pixel.png' alt='pixel'>"
            "<script>fetch('/results/data.json').catch(function () {});</script>" % site("/", "other.test")
        )
    if path == "/plain":
        return html("<title>Plain</title><p>plain</p>")
    if path in SUBRESOURCES:
        return web.Response(body=b"", content_type="application/octet-stream")
    if path.startswith("/results"):
        return html("<title>Results</title><p>ten blue links</p>")
    return html("<title>Missing</title>")


def ref(snapshot, role, name):
    m = re.search(r'%s "%s"[^\n]*?\[ref=([A-Za-z0-9_-]+)\]' % (role, re.escape(name)), snapshot or "")
    if m is None:
        raise Fail("no %s %r in the snapshot:\n%s" % (role, name, snapshot))
    return m.group(1)


async def call(http, path, body=None, token="agent-token"):
    headers = {"Authorization": "Bearer " + token}
    async with http.post(harness.API + path, json=body, headers=headers) as r:
        return r.status, await r.json()


async def act(http, name, sid, **body):
    st, b = await call(http, "/session/" + name, {"id": sid, **body})
    expect(st == 200, "%s answered %s: %s" % (name, st, json.dumps(b)[:600]))
    return b


def refused_note(b):
    """The reply's note of a refused results page, or Fail."""
    notes = [n for n in b["notes"] if n.startswith("refused: ") and "search engine's results page" in n]
    expect(notes, "no note of a refused results page: %s" % b["notes"])
    expect("POST /v2/search" in notes[0], "the note does not name the search tool: %s" % notes[0])
    return notes[0]


SUBRESOURCES = ("/results/pixel.png", "/results/data.json")


async def t_session(http, fx):
    st, b = await call(http, "/session/open", {"url": site("/hub")})
    expect(st == 200 and b["title"] == "Hub", "open: %s %s" % (st, b))
    sid = b["id"]
    try:
        # The page's own subresources under /results load.
        for path in SUBRESOURCES:
            for _ in range(20):
                if fx.hits(path):
                    break
                await asyncio.sleep(0.1)
            expect(fx.hits(path), "the page's subresource %s was refused: %s" % (path, fx.seen))
        # The navigate action.
        b = await act(http, "navigate", sid, url=site("/results?q=rynocrawl"))
        note = refused_note(b)
        expect("site.test/results" in note, note)
        expect(not any("navigation failed" in n for n in b["notes"]), b["notes"])
        # Links the page holds, clicked: main-frame navigations the page starts.
        for link, rule in (("Results", "site.test/results"), ("Other", "other.test")):
            b = await act(http, "navigate", sid, url=site("/hub"))
            expect(b["title"] == "Hub", b)
            b = await act(http, "click", sid, ref=ref(b["snapshot"], "link", link))
            expect(rule in refused_note(b), b["notes"])
        # Nothing arrived at either.
        main = [p for _, _, _, p in fx.seen if p.startswith("/results") and p not in SUBRESOURCES]
        expect(not main, "a results page reached the site: %s" % main)
        expect(not [h for _, _, h, _ in fx.seen if h == "other.test"], "other.test was reached: %s" % fx.seen)
        # And a page that is no results page still loads.
        b = await act(http, "navigate", sid, url=site("/plain"))
        expect(b["title"] == "Plain" and not b["notes"], b)
    finally:
        await call(http, "/session/close", {"id": sid})
    # An open whose own URL is a results page opens, and says why it did not load the page.
    st, b = await call(http, "/session/open", {"url": site("/results?q=rynocrawl")})
    try:
        expect(st == 200, "open: %s %s" % (st, b))
        refused_note(b)
    finally:
        if st == 200:
            await call(http, "/session/close", {"id": b["id"]})
    main = [p for _, _, _, p in fx.seen if p.startswith("/results") and p not in SUBRESOURCES]
    expect(not main, "a results page reached the site: %s" % main)


async def main():
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("each engine's results pages", t_engines),
        ("the refusal's words", t_refusal_text),
        ("RESULTS_PAGES_EXTRA's entries", t_extra),
        ("malformed settings stop the service", t_settings),
        ("the API's check_target", t_check_target),
        ("a session's main-frame navigations", t_session),
    ]

    async def cleanup():
        for s in list(browser.sessions.values()):
            await session_port.close_session(s, "test cleanup")

    return await harness.run(tests, session_port.session_app(), fx, after_each=cleanup)


if __name__ == "__main__":
    harness.main(main)
