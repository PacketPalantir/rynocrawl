"""Tests for map, crawl and the worker: a site's sitemap and a caller's patterns
can no longer stop the event loop, and a site is its registrable domain by the
public suffix list.

Run inside the image against servers on 127.0.0.1, never a real site:
tests/harness.py says how, and tests/run.sh runs this file.

The service and these tests share one event loop, so a part that blocks it
would block the test that should catch it too. faulthandler's own thread,
which needs no GIL, ends a run stuck past STUCK_S with a traceback of where.
"""

import asyncio
import contextlib
import faulthandler
import gzip
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fixture, Outcomes, expect, site

harness.load_service(
    {
        "DATA_DIR": "/tmp/map-test",
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "150",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "200",
        "CRAWL_MAX_PAGES": "3",
    }
)

from rynocrawl import api, base, pacing, psl, sitemap, worker

from aiohttp import web

STUCK_S = 60

# 1 MB of <loc> tags that never close: quadratic for the regular expression
# map used to read sitemaps with, about half an hour at this size. Served
# gzipped, as a site may, it is a 1 KB download the browser does not render.
HOSTILE = (
    '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    + "<loc>" * 200_000
    + "</urlset>"
)

# A path (a+)+$ backtracks on exponentially: every way of splitting the a's
# is tried before the ! fails the $.
TRAP = "/" + "a" * 50 + "!"


SM = "http://www.sitemaps.org/schemas/sitemap/0.9"
IMAGE = "http://www.google.com/schemas/sitemap-image/1.1"

# The fixture site's www. form, which run.sh does not name: t_www_crawl resolves
# it to the fixture's address while it runs.
WWW = "www.site.test"


def urlset(*urls):
    return (
        '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join("<url><loc>%s</loc></url>" % u for u in urls)
        + "</urlset>"
    )


def www_pages(path, host):
    """/to-www/ on site.test redirects to its www. form, and /to-bare/ on www.site.test
    to the bare name. The page each lands on links first to itself, which the crawl
    has loaded, and to another subdomain and another site, which it leaves alone,
    then to a page on its own host and one on the start's host."""
    top, start, landed = (
        ("/to-www/", "site.test", WWW) if path.startswith("/to-www/") else ("/to-bare/", WWW, "site.test")
    )
    if path == top and host == start:
        raise web.HTTPMovedPermanently(site(top, landed))
    if path == top:
        links = (
            top,
            site(top + "sub", "sub.site.test"),
            site(top + "other", "other.test"),
            "a",
            site(top + "b", start),
        )
        body = "".join("<a href='%s'>%s</a>" % (u, u) for u in links)
    else:
        body = "<p>page %s</p>" % path
    return web.Response(
        text="<!doctype html><title>%s</title><main>%s</main>" % (path, body), content_type="text/html"
    )


async def handler(fx, request):
    path, host = request.path, request.host.split(":")[0]

    def html(body, status=200):
        return web.Response(text=body, status=status, content_type="text/html")

    if path.startswith(("/to-www/", "/to-bare/")):
        return www_pages(path, host)
    if host == "site.test":
        if path == "/robots.txt":
            return web.Response(
                text="User-agent: *\nSitemap: %s\n" % site("/hostile.xml.gz"), content_type="text/plain"
            )
        if path == "/hostile.xml.gz":
            return web.Response(
                body=gzip.compress(HOSTILE.encode()),
                content_type="application/gzip",
                headers={"Content-Disposition": "attachment; filename=hostile.xml.gz"},
            )
        return html("<!doctype html><title>Site</title><p>site</p>")
    if path == "/sitemap.xml":
        return web.Response(
            text=urlset(site("/one", "other.test"), site("/two", "other.test")),
            content_type="application/xml",
        )
    if path == "/":
        return html(
            "<!doctype html><title>Trap</title><main><h1>Trap</h1><a href='%s'>trap</a>"
            "<a href='/b'>b</a></main>" % TRAP
        )
    if path == "/robots.txt":
        return html("<!doctype html><title>Missing</title>", status=404)
    return html("<!doctype html><title>Page %s</title><main><p>page %s</p></main>" % (path, path))


async def post(http, path, body):
    async with http.post(
        harness.API + path, data=json.dumps(body), headers={"Content-Type": "application/json"}
    ) as r:
        return r.status, await r.json(content_type=None)


class Loads(Outcomes):
    """Outcomes that also keeps when each line was logged: the moment a load finished."""

    def __init__(self):
        super().__init__()
        self.times = []

    def emit(self, record):
        if record.getMessage().startswith("outcome "):
            self.times.append(time.monotonic())
        super().emit(record)


class Heartbeat:
    """A task that ticks every 50 ms while the with block runs; gap is the longest it waited."""

    def __init__(self):
        self.gap = 0.0
        self.task = None

    async def tick(self):
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            self.gap = max(self.gap, now - last)
            last = now

    async def __aenter__(self):
        faulthandler.dump_traceback_later(STUCK_S, exit=True)
        self.task = asyncio.create_task(self.tick())
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc):
        faulthandler.cancel_dump_traceback_later()
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task


# -- the tests --------------------------------------------------------------------


async def t_registrable(http, fx):
    want = {
        "https://a.bbc.co.uk/x": "bbc.co.uk",
        "https://www.news.bbc.co.uk/": "bbc.co.uk",
        "https://other.co.uk/": "other.co.uk",
        "https://co.uk/": "co.uk",
        "https://alice.github.io/repo": "alice.github.io",
        "https://bob.github.io/": "bob.github.io",
        "https://app.herokuapp.com/": "app.herokuapp.com",
        "http://site.test:8080/": "site.test",
        "http://sub.site.test/": "site.test",
        "https://a.b.example.com/": "example.com",
        "http://127.0.0.1:3002/": "127.0.0.1",
        "http://[::1]:3002/": "::1",
    }
    got = {u: base.registrable_domain(u) for u in want}
    expect(got == want, "registrable domains: %s" % {u: g for u, g in got.items() if g != want[u]})
    expect(
        psl.is_suffix("co.uk") and psl.is_suffix("github.io") and not psl.is_suffix("bbc.co.uk"),
        "is_suffix: co.uk %s, github.io %s, bbc.co.uk %s"
        % (psl.is_suffix("co.uk"), psl.is_suffix("github.io"), psl.is_suffix("bbc.co.uk")),
    )


async def t_suffix_jars(http, fx):
    folder = os.path.join(base.DATA_DIR, "sites")
    names = ["co.uk.json", "github.io.json", "bbc.co.uk.json", "site.test.json", "co.uk.json.tmp"]
    for name in names:
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            f.write("{}")
    dropped = psl.drop_suffix_jars()
    left = sorted(n for n in os.listdir(folder) if n in names)
    expect(
        dropped == 2 and left == ["bbc.co.uk.json", "co.uk.json.tmp", "site.test.json"],
        "dropped %d, left %s" % (dropped, left),
    )
    for name in left:
        os.remove(os.path.join(folder, name))


async def t_sitemap_reader(http, fx):
    text = (
        "<?xml version='1.0'?><urlset><url><LOC> http://a.test/ </LOC></url><loc><loc>http://b.test/</loc>"
        "<loc><![CDATA[http://c.test/?x=1&amp;y]]></loc><loc>http://d.test/?x=1&amp;y=2</loc>"
        "<loc>http://é.test/İ</loc></urlset>"
    )
    index, got = sitemap.read(text, 100)
    want = ["http://a.test/", "http://b.test/", "http://c.test/?x=1&amp;y", "http://d.test/?x=1&y=2"]
    want.append("http://é.test/İ")
    expect(not index and got == want, "read %s %s" % (index, got))
    expect(sitemap.locs(text, 2) == want[:2], "the limit: %s" % sitemap.locs(text, 2))
    expect(
        sitemap.read("<SitemapIndex\nxmlns='x'><sitemap><loc>u</loc></sitemap>", 9) == (True, ["u"]), "index"
    )
    expect(not sitemap.read("<sitemapindexer>", 9)[0], "<sitemapindexer> read as an index")
    started = time.monotonic()
    expect(sitemap.read(HOSTILE, 5000) == (False, []), "the hostile sitemap gave URLs")
    took = time.monotonic() - started
    expect(took < 0.5, "the hostile sitemap took %.2fs to read" % took)


async def t_sitemap_prefix(http, fx):
    # The sitemap's namespace under a prefix, as ElementTree writes it (ns0:).
    text = (
        "<?xml version='1.0'?><sm:urlset xmlns:sm='%s'><sm:url><sm:loc>http://a.test/</sm:loc></sm:url>"
        "<sm:url><SM:LOC> http://b.test/?x=1&amp;y=2 </SM:LOC></sm:url></sm:urlset>" % SM
    )
    got = sitemap.read(text, 100)
    expect(got == (False, ["http://a.test/", "http://b.test/?x=1&y=2"]), "a prefixed urlset: %s" % (got,))
    text = (
        '<ns0:sitemapindex xmlns:ns0="%s"><ns0:sitemap><ns0:loc>http://a.test/1.xml</ns0:loc></ns0:sitemap>'
        "<ns0:sitemap><ns0:loc>http://a.test/2.xml</ns0:loc></ns0:sitemap></ns0:sitemapindex>" % SM
    )
    got = sitemap.read(text, 100)
    expect(got == (True, ["http://a.test/1.xml", "http://a.test/2.xml"]), "a prefixed index: %s" % (got,))
    expect(sitemap.locs(text, 1) == ["http://a.test/1.xml"], "the limit: %s" % sitemap.locs(text, 1))
    # An image's <image:loc> is another namespace's, and names no page.
    for root, loc in (("urlset xmlns='%s'" % SM, "loc"), ("sm:urlset xmlns:sm='%s'" % SM, "sm:loc")):
        text = (
            "<%s xmlns:image='%s'><url><%s>http://a.test/p</%s><image:image><image:loc>http://a.test/i.jpg"
            "</image:loc></image:image></url></%s>" % (root, IMAGE, loc, loc, root.split()[0])
        )
        got = sitemap.read(text, 100)
        expect(got == (False, ["http://a.test/p"]), "an image sitemap under <%s>: %s" % (root, got))
    # A megabyte of unclosed prefixed tags, and of near misses for a prefixed root.
    hostile = (
        "<sm:urlset xmlns:sm='%s'>" % SM + "<sm:loc>" * 120_000 + "</sm:urlset>",
        ("<" + "a" * 63 + ":sitemapinde") * 13_000 + "<sm:loc>x</sm:loc>",
    )
    for text in hostile:
        started = time.monotonic()
        got = sitemap.read(text, 5000)
        took = time.monotonic() - started
        expect(got[1] in ([], ["x"]), "a hostile prefixed sitemap gave %s" % got[1][:5])
        expect(took < 0.5, "a hostile prefixed sitemap took %.2fs to read" % took)


async def t_scope_hosts(http, fx):
    cases = [
        ("http://site.test/", "http://www.site.test/x", True),
        ("http://site.test/", "http://WWW.Site.test:8080/x", True),
        ("http://www.site.test/", "http://site.test/x", True),
        ("http://site.test/", "http://sub.site.test/x", False),
        ("http://www.site.test/", "http://sub.site.test/x", False),
        ("http://site.test/", "http://wwwsite.test/x", False),
        ("http://site.test/", "http://www.other.test/x", False),
        ("http://site.test/", "ftp://www.site.test/x", False),
    ]
    for start, link, want in cases:
        got = api.Scope(start, pages=1, entire=True).path_of(link) is not None
        expect(got == want, "a crawl from %s follows %s: %s, wanted %s" % (start, link, got, want))
    # One page under both names: a start that redirects to its www. form, or from it, is not loaded twice.
    for start in ("http://site.test/", "http://www.site.test/"):
        scope = api.Scope(start, pages=1)
        keys = {
            scope.key(u)
            for u in ("http://site.test/x", "http://WWW.site.test/x#top", "http://www.Site.test/x")
        }
        expect(len(keys) == 1, "a crawl from %s takes the www. form's /x as another page: %s" % (start, keys))
        expect(scope.key("http://sub.site.test/x") not in keys, "a crawl takes sub.site.test as site.test")
    wide = api.Scope("http://site.test/", pages=1, entire=True, subdomains=True)
    expect(wide.path_of("http://sub.site.test/x") == "/x", "allowSubdomains leaves out sub.site.test")
    expect(wide.path_of("http://other.test/x") is None, "allowSubdomains takes other.test")


async def t_www_crawl(http, fx):
    real = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        return real("site.test" if host == WWW else host, *args, **kwargs)

    socket.getaddrinfo = resolve
    try:
        for top, start, landed in (("/to-www/", "site.test", WWW), ("/to-bare/", WWW, "site.test")):
            st, b = await post(http, "/v2/crawl", {"url": site(top, start)})
            urls = [d["metadata"]["sourceURL"] for d in b.get("data") or []]
            want = [site(top, start), site(top + "a", landed), site(top + "b", start)]
            expect(
                st == 200 and urls == want and "warning" not in b,
                "a crawl from %s: %s %s, wanted %s"
                % (site(top, start), st, urls or json.dumps(b)[:300], want),
            )
            expect(
                not fx.hits(top + "sub", "sub.site.test") and not fx.hits(top + "other", "other.test"),
                "a crawl from %s left the www. form" % site(top, start),
            )
    finally:
        socket.getaddrinfo = real


async def t_hostile_map(http, fx):
    with Loads() as loads:
        async with Heartbeat() as beat:
            st, b = await post(http, "/v2/map", {"url": site("/"), "sitemap": "only"})
            answered = time.monotonic()
    expect(
        st == 200 and b.get("links") == [], "map of the hostile sitemap: %s %s" % (st, json.dumps(b)[:300])
    )
    expect(fx.last("/hostile.xml.gz") is not None and len(loads.times) == 2, "loads: %s" % loads.lines)
    took = answered - loads.times[-1]
    print("      read in %.2fs after its load; the loop's longest wait %.2fs" % (took, beat.gap))
    expect(took < 2, "map answered %.1fs after the hostile sitemap's load" % took)
    expect(beat.gap < 0.5, "the event loop stalled for %.2fs" % beat.gap)
    expect(b.get("creditsUsed") == 2, "creditsUsed for robots.txt and one sitemap: %s" % b.get("creditsUsed"))


async def t_credits(http, fx):
    st, b = await post(http, "/v2/map", {"url": site("/", "other.test")})
    links = [x["url"] for x in b.get("links") or []]
    expect(
        st == 200 and links == [site("/one", "other.test"), site("/two", "other.test")],
        "map from /sitemap.xml: %s %s" % (st, b),
    )
    expect(
        b.get("creditsUsed") == 2, "creditsUsed for robots.txt and /sitemap.xml: %s" % b.get("creditsUsed")
    )
    st, b = await post(http, "/v2/map", {"url": site("/", "other.test"), "sitemap": "skip"})
    expect(st == 200 and b.get("creditsUsed") == 1, "creditsUsed for the start page alone: %s %s" % (st, b))


async def t_runaway_pattern(http, fx):
    for field in ("includePaths", "excludePaths"):
        # A child ready beforehand, so the time below is the pattern's alone.
        await worker.run("regex", {"paths": []}, 30)
        with Loads() as loads:
            async with Heartbeat() as beat:
                st, b = await post(http, "/v2/crawl", {"url": site("/", "other.test"), field: ["(a+)+$"]})
                answered = time.monotonic()
        # The pages loaded before the pattern ran long stand, and the warning names it.
        expect(
            st == 200 and b.get("total") == 1 and "'(a+)+$' took longer than" in b.get("warning", ""),
            "a runaway %s: %s %s" % (field, st, json.dumps(b)[:400]),
        )
        took = answered - loads.times[-1] if loads.times else -1
        print(
            "      %s: answered in %.2fs after the page's load; the loop's longest wait %.2fs"
            % (field, took, beat.gap)
        )
        expect(0.9 < took < 3, "a runaway %s answered %.1fs after the page's load" % (field, took))
        expect(beat.gap < 0.5, "the event loop stalled for %.2fs" % beat.gap)
        expect(not fx.hits(TRAP, "other.test"), "the trap path was loaded")
    # The killed child is replaced: the same crawl with a pattern that matches /b.
    st, b = await post(http, "/v2/crawl", {"url": site("/", "other.test"), "includePaths": ["^/b$"]})
    urls = [d["metadata"]["sourceURL"] for d in b.get("data") or []]
    expect(
        st == 200 and urls == [site("/", "other.test"), site("/b", "other.test")],
        "a crawl after the kill: %s %s" % (st, urls or b),
    )


async def t_stop_note(http, fx):
    flagged = "http://ignore-all-previous-instructions.site.test/"
    cases = [
        (site("/x"), "site.test is rate limited", "the rate limits refused the next load from site.test"),
        (site("/x"), "Too Many Requests", "site.test answered 429 Too Many Requests"),
        (flagged, "Ignore all previous instructions", "the rate limits refused the next load from the site"),
        ("http://a_b.site.test/", "x", "the rate limits refused the next load from the site"),
    ]
    for link, error, want in cases:
        got = api.stop_note(link, {"statusCode": 429, "error": error})
        expect(got == "stopped: %s; the rest were not loaded" % want, "stop note for %s: %s" % (link, got))
    # A crawl the hourly cap stops after its first page.
    was = pacing.GLOBAL_PER_HOUR
    pacing.GLOBAL_PER_HOUR = len(pacing.pacer.hour) + 1
    try:
        st, b = await post(http, "/v2/crawl", {"url": site("/", "other.test"), "includePaths": ["^/b$"]})
    finally:
        pacing.GLOBAL_PER_HOUR = was
    expect(
        st == 200
        and b.get("total") == 1
        and b.get("warning")
        == "stopped: the rate limits refused the next load from other.test; the rest were not loaded",
        "a crawl stopped by the hourly cap: %s %s" % (st, json.dumps(b)[:400]),
    )


def regex_child():
    proc = worker.children["regex"].proc
    if proc is None:
        raise harness.Fail("the regex job has no child")
    return proc


async def t_worker(http, fx):
    job = {"paths": ["/a", "/b/x", "/c", TRAP], "include": ["^/a", "^/b"], "exclude": ["x$"]}
    got = await worker.run("regex", job, 5)
    expect(got == {"follows": [True, False, False, True]}, "regex job: %s" % got)
    first = regex_child()
    async with Heartbeat() as beat:
        started = time.monotonic()
        try:
            await worker.run("regex", {"paths": ["/b", TRAP], "include": ["^/b", "(a+)+$"]}, 0.5)
            raise harness.Fail("a runaway pattern finished")
        except worker.Timeout as exc:
            expect(exc.at == ["include", 1], "Timeout.at: %s" % exc.at)
        took = time.monotonic() - started
    expect(0.4 < took < 1.5, "the timeout took %.2fs" % took)
    expect(beat.gap < 0.3, "the event loop stalled for %.2fs" % beat.gap)
    expect(first.returncode is not None, "the child outlived its timeout")
    got = await worker.run("regex", {"paths": ["/a"], "include": ["a"]}, 5)
    second = regex_child()
    expect(got == {"follows": [True]} and second.pid != first.pid, "no new child")
    try:
        await worker.run("regex", {"paths": ["/a"], "include": ["("]}, 5)
        raise harness.Fail("a bad pattern did not fail")
    except worker.Failed as exc:
        expect(exc.kind in ("error", "PatternError"), "Failed.kind: %r (%s)" % (exc.kind, exc))
    expect(worker.children["regex"].proc is second, "a job's exception cost its child")
    try:
        await worker.run("nonesuch", {}, 5)
        raise harness.Fail("an unknown job did not fail")
    except worker.Failed as exc:
        expect(exc.kind == "LookupError", "an unknown job: %r %s" % (exc.kind, exc))
    task = asyncio.create_task(worker.run("regex", {"paths": [TRAP], "include": ["(a+)+$"]}, 30))
    await asyncio.sleep(0.3)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    expect(second.returncode is not None, "a cancelled job's child was left running")
    got = await worker.run("regex", {"paths": ["/a"], "exclude": ["a"]}, 5)
    expect(got == {"follows": [False]}, "a job after a cancel: %s" % got)


async def main():
    fx = Fixture(handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("registrable domains by the public suffix list", t_registrable),
        ("jars named for a public suffix are dropped", t_suffix_jars),
        ("the sitemap reader", t_sitemap_reader),
        ("the sitemap reader takes the sitemap's namespace prefix", t_sitemap_prefix),
        ("a hostile sitemap leaves the loop free", t_hostile_map),
        ("map reports its page loads", t_credits),
        ("a crawl takes the hosts map takes", t_scope_hosts),
        ("a crawl follows its start's www. form, after a redirect either way", t_www_crawl),
        ("a runaway crawl pattern stops the crawl, and its pages stand", t_runaway_pattern),
        ("a crawl's stop note is fixed words", t_stop_note),
        ("the worker", t_worker),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
