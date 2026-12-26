"""Tests for a URL whose host the browser and Python read differently, run
inside the image.

Firefox reads a URL by the WHATWG standard, and urlsplit reads it another way:
to Firefox the backslash in http://a.example\\@b.example/ ends the host, and to
urlsplit it is part of the userinfo. Pacing, a blocked site's cooldown and the
cookie jar are keyed on the site, so the site has to be the one the browser
loads, and a URL the two read differently is refused before any load.

The browser's own reading is the test's measure: each case is put to
new URL() in a blank page, which loads nothing. The API's and a session's
refusals are tested against the fixture site on 127.0.0.1. tests/harness.py
says how the tests are kept off real sites, and tests/run.sh runs this file.
"""

import contextlib
import importlib
import ipaddress
import json
import os
import re
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fixture, Outcomes, expect, post, ref, sha, site


harness.load_service(
    {
        "DATA_DIR": "/tmp/urls-test",
        "SESSION_PORT": "0",
        "SESSION_CALLERS": "agent:act:%s" % sha("agent-token"),
        "SESSION_SOURCES": "127.0.0.1/32",
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "150",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "200",
        "CRAWL_MAX_PAGES": "5",
    }
)

from rynocrawl import api, base, browser, crawling, engines, fetch, psl, session_port
from rynocrawl.loading import Load

from aiohttp import web

SESSIONS = ""  # main() sets it: the base URL of the session port's app

# -- the cases ------------------------------------------------------------------------

# URLs the browser and urlsplit read differently, or that the browser reads as
# no host at all. Each is refused. The comment says what each of them reads.
REFUSED = [
    # A backslash in the authority. The browser ends the host at it.
    "http://a.example\\@b.example/",  # browser a.example, urlsplit b.example
    "https://a.example\\@b.example/",
    "http://a.example\\b.example/",  # browser a.example, urlsplit a.example\b.example
    "http://a.example\\.b.example/",
    "http://u@a.example\\@b.example/",  # an @ in the userinfo as well
    "http://a.example\\@b.example\\@c.example/",  # browser a.example, urlsplit c.example
    "http://a.example:b@c.example\\@d.example",  # browser c.example, urlsplit d.example
    # The same with a tab, a line feed and a carriage return, which both remove.
    "http://a.example\\\t@b.example/",
    "http://a.exa\nmple\\@b.example/",
    "ht\rtp://a.example\\@b.example/",
    " http://a.example\\@b.example/ ",
    # No slashes, or backslashes for them: the browser reads a host, urlsplit none.
    "http:\\\\a.example/",
    "http:/a.example/",
    "http:a.example/",
    "http:///a.example/",
    # A space or a control at the end of the host, which the browser strips and
    # urlsplit keeps in the host.
    "http://a.example ",
    "http://a.example\x1f",
    # Hosts no browser loads: a space, a control or a delimiter in the name,
    # written out or as an escape.
    "http://a.example \\@b.example/",
    "http://a.example\x0b/",
    "http://a.example%2fb.example/",
    "http://a.example%5cb.example/",
    "http://a.example%40b.example/",
    "http://a.example%00.b.example/",
    "http://a.example%09.b.example/",
    "http://a.example%20.b.example/",
    "http://a.example|b.example/",
    "http://a.example<b.example/",
    "http://a.example^b.example/",
    "http://a\u200d.example/",  # a zero-width joiner with nothing to join
    # A number the browser reads as an IPv4 address and urlsplit as a name.
    "http://0x7f.1/",  # 127.0.0.1
    "http://2130706433/",  # 127.0.0.1
    "http://127.1/",  # 127.0.0.1
    "http://1.1.257/",  # 1.1.1.1
    "http://010.1.1.1/",  # 8.1.1.1
    "http://%31.1.1.1/",  # 1.1.1.1
    # Parts int() reads and a browser does not: a sign, an underscore.
    "http://0x-1.1/",
    "http://0x+1.1/",
    "http://0x1_0.1/",
    "http://01_0.1/",
    "http://1.1.1.1\uff0e/",  # 1.1.1.1, with a full-width dot after it
]

# URLs both read as one host: (the URL, the site the Pacer, the cooldown and the
# jar key on). Each passes unchanged.
PASSED = [
    ("http://a.example/", "a.example"),
    ("HTTP://A.Example./", "a.example"),
    ("http://a.example../", "a.example"),
    ("http://a.example:80/", "a.example"),
    ("http://a.example:/", "a.example"),
    ("http://sub.a.example:8080/p?q=1#f", "a.example"),
    ("http://a.b_c.example/", "b_c.example"),
    # Userinfo, with one @ and with more.
    ("http://user:pw@a.example:8080/p", "a.example"),
    ("http://u@v@a.example/", "a.example"),
    ("http://a.example;@b.example/", "b.example"),
    ("http://a.example\x0c@b.example/", "b.example"),
    ("http://a.example\u2044@b.example/", "b.example"),
    # An escaped delimiter in the userinfo is no delimiter to either.
    ("http://a.example%2f@b.example/", "b.example"),
    ("http://a.example%5c@b.example/", "b.example"),
    ("http://a.example%23@b.example/", "b.example"),
    ("http://a.example%3fx@b.example/", "b.example"),
    # An @ or a backslash after the host has ended.
    ("http://a.example?@b.example/", "a.example"),
    ("http://a.example#@b.example/", "a.example"),
    ("http://a.example/p\\@b.example/", "a.example"),
    ("http://a.example/?q=\\@b.example", "a.example"),
    # Tab, CR and LF, which both remove, and C0 controls and spaces at the ends.
    ("http://a.exa\tmple/", "a.example"),
    ("http://a.example\t@b.example/", "b.example"),
    ("http://a.example\n/@b.example/", "a.example"),
    ("ht\ntp://a.example/", "a.example"),
    ("http://a.example\r\n.b.example/", "b.example"),
    (" http://a.example/ ", "a.example"),
    ("\x00http://a.example/", "a.example"),
    ("\x01\x1fhttp://a.example/\x1f", "a.example"),
    # A name written with escapes or letters outside ASCII is one name to both.
    ("http://%61.example/", "a.example"),
    ("http://a%2eexample/", "a.example"),
    ("http://b\u00fccher.example/", "xn--bcher-kva.example"),
    ("http://b%C3%BCcher.example/", "xn--bcher-kva.example"),
    ("http://xn--bcher-kva.example/", "xn--bcher-kva.example"),
    ("http://\uff41.example/", "a.example"),
    ("http://\u24b6.example/", "a.example"),
    ("http://a\u3002example/", "a.example"),
    ("http://a%E3%80%82example/", "a.example"),
    ("http://a.example\u00ad.b.example/", "b.example"),
    ("http://\u2603.example/", "xn--n3h.example"),
    ("http://\U0001f600.example/", "xn--e28h.example"),
    ("http://a.EXAMPLE\u0130.example/", "xn--examplei-v0e.example"),
    # The browser keeps a sharp s, where Python's own idna codec writes ss.
    ("http://stra\u00dfe.example/", "xn--strae-oqa.example"),
    ("http://%c3%9f.example/", "xn--zca.example"),
    ("http://\u1e9e.example/", "xn--zca.example"),
]

# Address literals both read as one address: (the URL, the site).
ADDRESSES = [
    ("http://192.0.2.7/", "192.0.2.7"),
    ("http://192.0.2.7./", "192.0.2.7"),
    ("http://u:p@192.0.2.7:8080/", "192.0.2.7"),
    ("http://[2001:db8::1]/", "2001:db8::1"),
    ("http://[2001:DB8:0:0:0:0:0:1]:8080/", "2001:db8::1"),
    ("http://[::ffff:192.0.2.7]/", "::ffff:c000:207"),
]

HOST_OF = "u => { try { return new URL(u).hostname; } catch (e) { return null; } }"


def plain(host):
    """A host as the tests compare it: no brackets, no dots at its end, and one
    spelling for each address."""
    host = (host or "").strip("[]").rstrip(".")
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(host).exploded
    return host


def python_host(url):
    """urlsplit's host of url, or None when it reads none."""
    try:
        return plain(urlsplit(url).hostname) or None
    except ValueError:
        return None


async def browser_hosts(urls):
    """The host the browser reads in each of urls, by new URL() in a blank page,
    or None for one it does not read. Nothing is loaded."""
    context = await (await browser.holder.ensure()).new_context()
    try:
        page = await context.new_page()
        return {url: await page.evaluate(HOST_OF, url) for url in urls}
    finally:
        await context.close()


def ambiguous(exc):
    """Whether exc is the refusal of a URL read two ways, worded as it should be."""
    if not isinstance(exc, base.ApiError) or exc.body.get("code") != "URL_AMBIGUOUS":
        return False
    expect(exc.status == 400, "URL_AMBIGUOUS answered %s" % exc.status)
    error = exc.body["error"]
    expect(error.startswith("refused: ") and "plainly" in error, error)
    # The refusal is the service's own words: none of the URL's.
    expect(not re.search(r"example|\\|@", error), "the refusal echoes the URL: %s" % error)
    return True


async def target(url):
    """check_target's verdict on url: "ambiguous", "refused" for another refusal,
    or "passed"."""
    try:
        await fetch.check_target(url)
    except base.ApiError as exc:
        return "ambiguous" if ambiguous(exc) else "refused"
    return "passed"


class PacerSites:
    """The site guarded() gives the Pacer for each URL while a with block runs.
    Nothing is loaded: the load itself is replaced."""

    def __init__(self):
        self.sites = {}

    async def paced(self, url, how, site, deadline, caller):
        self.sites[url] = site
        return {"url": url, "blocked": False, "status": 200, "challenged": False, "wall": None}, 0

    def __enter__(self):
        self.was = fetch.paced
        fetch.paced = self.paced
        return self

    def __exit__(self, *exc):
        fetch.paced = self.was


# -- URLs alone -------------------------------------------------------------------------


async def t_measure(http, fx):
    """The cases are what their comments say: the browser's own reading, against urlsplit's."""
    seen = await browser_hosts(REFUSED + [u for u, _ in PASSED + ADDRESSES])
    for url in REFUSED:
        expect(
            seen[url] is None or plain(seen[url]) != python_host(url),
            "%r reads one way: %s" % (url, seen[url]),
        )
    for url, want in PASSED + ADDRESSES:
        expect(seen[url] is not None, "the browser does not read %r" % url)
        got = psl.registrable(plain(seen[url]))
        expect(got == plain(want), "the browser reads %r as on %s, and the test says %s" % (url, got, want))


async def t_refused(http, fx):
    for url in REFUSED:
        got = await target(url)
        expect(got == "ambiguous", "%r %s" % (url, got))
    expect(not harness.PUBLIC, "a refused URL's host was resolved: %s" % harness.PUBLIC)


async def t_passed(http, fx):
    for url, _ in PASSED:
        got = await target(url)
        expect(got == "passed", "%r %s" % (url, got))
    # An address is refused, or not, as an address. The test's addresses are
    # documentation ranges, which the Guard refuses as it refuses any other.
    urls = importlib.import_module("rynocrawl.urls")
    for url, _ in PASSED + ADDRESSES:
        expect(urls.refusal(url) is None, "%r is refused: %s" % (url, urls.refusal(url)))


async def t_site_key(http, fx):
    """The site each key is made of is the site of the host the browser loads."""
    seen = await browser_hosts([u for u, _ in PASSED + ADDRESSES])
    for url, want in PASSED + ADDRESSES:
        got = plain(base.registrable_domain(url))
        expect(got == plain(want), "%r is on %s, wanted %s" % (url, got, want))
        expect(
            got == psl.registrable(plain(seen[url])),
            "%r: %s, and the browser loads %s" % (url, got, seen[url]),
        )
    # A jar's name comes from the same site.
    jar = browser.jar_path(base.registrable_domain("http://stra\u00dfe.example/"))
    expect(jar.endswith("/sites/xn--strae-oqa.example.json"), jar)


async def t_browser_view(http, fx):
    """engines.browser_view, which lane #140 reads a results page's host with, gives
    the browser's host for every case the browser reads, and no host for the rest."""
    cases = REFUSED + [u for u, _ in PASSED + ADDRESSES]
    seen = await browser_hosts(cases)
    for url in cases:
        view = engines.browser_view(url)
        if seen[url] is None:
            expect(view is None, "%r: no host to the browser, %s to browser_view" % (url, view))
        else:
            expect(
                view is not None and plain(view[0]) == plain(seen[url]),
                "%r: the browser reads %s, browser_view %s" % (url, seen[url], view),
            )


async def t_pacer_site(http, fx):
    """No URL check_target accepts gives the Pacer a site other than the browser's.

    Every case is tried, and each again with the pieces that made the refused
    ones put where another host can follow them."""
    pieces = ["\\", "\\@", "@", "\t", "\n", " ", "%5c", "%2f", "%40", "/", ":", "\\\\", "\uff0f", "."]
    made = ["http://a.example%sb.example/" % p for p in pieces]
    made += ["http://a.example%s@b.example/" % p for p in pieces]
    made += ["http://u@a.example%sb.example%sc.example/" % (p, q) for p in pieces for q in pieces]
    made += ["http:%sa.example%sb.example/" % (p, q) for p in ("", "/", "\\", "//", "\\/") for q in pieces]
    cases = REFUSED + [u for u, _ in PASSED] + made
    seen = await browser_hosts(cases)
    accepted = 0
    with PacerSites() as pacer:
        for url in cases:
            if await target(url) != "passed":
                continue
            accepted += 1
            expect(seen[url] is not None, "%r was accepted, and the browser reads no host in it" % url)
            await fetch.guarded(url, Load())
            want = psl.registrable(plain(seen[url]))
            expect(
                pacer.sites[url] == want,
                "%r: the Pacer is given %s, and the browser loads %s" % (url, pacer.sites[url], want),
            )
            view = engines.browser_view(url)
            expect(
                view is not None and psl.registrable(view[0]) == pacer.sites[url],
                "%r: the Pacer is given %s, and browser_view reads %s" % (url, pacer.sites[url], view),
            )
    expect(accepted >= len(PASSED), "only %d URLs were accepted" % accepted)
    print("      %d URLs tried, %d accepted" % (len(cases), accepted))


# -- the API ----------------------------------------------------------------------------


def trap(host="other.test", then="site.test", path="/trap"):
    """A URL the browser loads from host and urlsplit reads as on then."""
    return "http://%s:%d\\@%s:%d%s" % (host, harness.SITE_PORT, then, harness.SITE_PORT, path)


async def site_handler(fx, request):
    path, host = request.path, request.host.split(":")[0]

    def html(body):
        return web.Response(text=body, content_type="text/html")

    if host == "site.test" and path == "/robots.txt":
        return web.Response(
            text="User-agent: *\nSitemap: %s\nSitemap: %s\n" % (trap(path="/trap.xml"), site("/sitemap.xml")),
            content_type="text/plain",
        )
    if host == "site.test" and path == "/sitemap.xml":
        return web.Response(
            text='<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>%s</loc></url></urlset>" % site("/plain"),
            content_type="application/xml",
        )
    if host == "site.test" and path == "/":
        return html(
            "<!doctype html><title>Front</title><main><p>The front page.</p>"
            "<p><a href='/'>Front</a> <a href='/plain'>Plain</a></p></main>"
        )
    if path == "/hub":
        return html(
            "<!doctype html><title>Hub</title><main><h1>Hub</h1>"
            "<p><a href='%s'>Trap</a></p><p><a href='/plain'>Plain</a></p></main>" % trap()
        )
    if path == "/door":
        # A link the browser itself reads: it loads site.test, and is paced as site.test.
        return html(
            "<!doctype html><title>Door</title><p><a href='%s'>Through</a></p>"
            % trap("site.test", "other.test", "/landed")
        )
    return html("<!doctype html><title>Page %s</title><main><p>page %s</p></main>" % (path, path))


def others(fx):
    """The requests that reached the fixture under other.test."""
    return [(h, p) for _, _, h, p in fx.seen if h == "other.test"]


async def t_scrape(http, fx):
    with Outcomes() as outcomes:
        st, b = await post(http, "/v2/scrape", {"url": trap()})
    expect(st == 400 and b.get("code") == "URL_AMBIGUOUS", "scrape: %s %s" % (st, b))
    expect("plainly" in b["error"] and ".test" not in b["error"], b)
    expect(not fx.seen, "a refused URL reached the site: %s" % fx.seen)
    # Refused before any Pacer turn: no load, so no outcome line.
    expect(not outcomes.lines, "a refused URL had an outcome: %s" % outcomes.lines)


async def t_crawl(http, fx):
    st, got = await post(http, "/v2/crawl", {"url": site("/hub"), "limit": 5, "crawlEntireDomain": True})
    expect(st == 200 and got.get("status") == "completed", "crawl: %s %s" % (st, json.dumps(got)[:300]))
    pages = [d["metadata"]["sourceURL"] for d in got["data"]]
    expect(pages == [site("/hub"), site("/plain")], "the crawl's pages: %s" % pages)
    expect(not others(fx), "a link read two ways was loaded from other.test: %s" % others(fx))
    # The crawl's scope is map's same_site, which takes no link read two ways, so the link
    # is left out before any load, with no note, as a map leaves it out.
    expect("reads two ways" not in (got.get("warning") or ""), "the crawl's warning: %s" % got.get("warning"))


async def t_crawl_bare_host(http, fx):
    """A start given as a bare host is its own root page, which its links name with a slash."""
    bare = site("/").rstrip("/")
    st, got = await post(http, "/v2/crawl", {"url": bare, "limit": 2, "crawlEntireDomain": True})
    pages = [d["metadata"]["url"] for d in got.get("data") or []]
    expect(st == 200 and pages == [site("/"), site("/plain")], "the crawl's pages: %s" % pages)
    # Two paths that differ by a slash are two pages everywhere else.
    scope = crawling.Scope(bare, 2)
    expect(scope.key(site("/docs")) != scope.key(site("/docs/")), "/docs and /docs/ are one page")


async def t_map(http, fx):
    st, b = await post(http, "/v2/map", {"url": site("/"), "sitemap": "only"})
    links = [x["url"] for x in b.get("links") or []]
    expect(st == 200 and links == [site("/plain")], "map: %s %s" % (st, b))
    expect(not others(fx), "a sitemap read two ways was loaded from other.test: %s" % others(fx))
    expect(not fx.hits("/trap.xml"), "the sitemap read two ways was loaded: %s" % fx.seen)
    # A start URL read two ways is refused as a scrape's is.
    st, b = await post(http, "/v2/map", {"url": trap()})
    expect(st == 400 and b.get("code") == "URL_AMBIGUOUS", "map: %s %s" % (st, b))
    st, b = await post(http, "/v2/crawl", {"url": trap()})
    expect(st == 400 and b.get("code") == "URL_AMBIGUOUS", "crawl: %s %s" % (st, b))
    expect(not others(fx), "a start URL read two ways was loaded: %s" % others(fx))


# -- sessions ---------------------------------------------------------------------------


async def call(http, path, body=None):
    headers = {"Authorization": "Bearer agent-token"}
    async with http.post(SESSIONS + path, json=body, headers=headers) as r:
        return r.status, await r.json()


def refused_note(b):
    notes = [n for n in b["notes"] if n.startswith("refused: ") and "plainly" in n]
    expect(notes, "no note of a URL read two ways: %s" % b["notes"])
    expect(".test" not in notes[0], "the note echoes the URL: %s" % notes[0])
    expect(not any("navigation failed" in n for n in b["notes"]), b["notes"])


async def t_session(http, fx):
    # An open whose own URL reads two ways opens, and says why it loaded nothing.
    with Outcomes() as outcomes:
        st, b = await call(http, "/session/open", {"url": trap("site.test", "other.test", "/open")})
        expect(st == 200, "open: %s %s" % (st, b))
        sid = b["id"]
        try:
            refused_note(b)
            expect(not fx.seen, "a refused URL reached the site: %s" % fx.seen)
            # The navigate action.
            st, b = await call(http, "/session/navigate", {"id": sid, "url": trap("site.test", "other.test")})
            expect(st == 200, "navigate: %s %s" % (st, b))
            refused_note(b)
            expect(not fx.seen, "a refused URL reached the site: %s" % fx.seen)
            expect(not outcomes.lines, "a refused URL had an outcome: %s" % outcomes.lines)
            # A link the page holds is the browser's own reading by the time it is a
            # request: it loads site.test, and waits site.test's turn.
            st, b = await call(http, "/session/navigate", {"id": sid, "url": site("/door")})
            expect(st == 200 and b["title"] == "Door", "navigate: %s %s" % (st, b))
            st, b = await call(
                http, "/session/click", {"id": sid, "ref": ref(b["snapshot"], "link", "Through")}
            )
            expect(st == 200 and b["title"].startswith("Page /@other.test"), "click: %s %s" % (st, b))
            expect(not others(fx), "the link was loaded from other.test: %s" % others(fx))
            sites = [line.get("site") for line in outcomes.lines]
            expect(sites == ["site.test", "site.test"], "outcome lines: %s" % outcomes.lines)
        finally:
            await call(http, "/session/close", {"id": sid})


async def main():
    global SESSIONS
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    sessions = web.AppRunner(session_port.session_app(), access_log=None)
    await sessions.setup()
    tcp = web.TCPSite(sessions, "127.0.0.1", 0)
    await tcp.start()
    SESSIONS = "http://127.0.0.1:%d" % harness.bound_port(tcp)
    tests = [
        ("the cases, by the browser's own reading", t_measure),
        ("a URL read two ways is refused", t_refused),
        ("a URL read one way passes", t_passed),
        ("the site is the site the browser loads", t_site_key),
        ("browser_view reads as the browser does", t_browser_view),
        ("the Pacer's site for every URL accepted", t_pacer_site),
        ("a scrape of a URL read two ways", t_scrape),
        ("a crawl leaves out a link read two ways", t_crawl),
        ("a crawl that starts at a bare host", t_crawl_bare_host),
        ("a map leaves out a sitemap read two ways", t_map),
        ("a session's navigations", t_session),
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
