"""Tests for a scrape's `headers`: the three that are accepted, the 400 for any
other, a login header included, an Accept-Language that rides on every request as
a browser's own does, and a Cookie, which stays on its registrable domain when
the target redirects away.

Run inside the image against a server on 127.0.0.1, never a real site:
tests/harness.py says how, and tests/run.sh runs this file.
"""

import contextlib
import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fixture, expect, post, site

harness.load_service(
    {
        "DATA_DIR": "/tmp/headers-test",
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "150",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "500",
        "CRAWL_MAX_PAGES": "5",
    }
)

from aiohttp import web

from rynocrawl import api, browser, loading

GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00"
    b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)

# A page that hotlinks an image and a script from another site, and reads its own.
PAGE = """<!doctype html><html><head><title>Hotlinks</title>
<script src="%(other)s/lib.js"></script></head><body><main><h1>Hotlinks</h1>
<img src="%(other)s/pic.gif" alt="elsewhere">
<p id="own">waiting</p>
<script>
fetch("/data").then(r => r.text()).then(t => { document.getElementById("own").textContent = t; });
</script>
</main></body></html>"""


async def handler(fx, request):
    path, host = request.path, request.host.split(":")[0]

    def html(body):
        return web.Response(text=body, content_type="text/html")

    if host == "site.test" and path == "/page":
        return html(PAGE % {"other": site("", "other.test")})
    if path == "/data":
        return web.Response(text="own data read", content_type="text/plain")
    if path == "/lib.js":
        return web.Response(text="window.lib = 1;", content_type="text/javascript")
    if path == "/pic.gif":
        return web.Response(body=GIF, content_type="image/gif")
    if path == "/hop":
        return web.HTTPFound(site("/away", "other.test"), headers={"Set-Cookie": "here=1; Path=/"})
    if path == "/away":
        away = html("<!doctype html><title>Echo</title><main><p>echo at %s</p></main>" % path)
        away.headers["Set-Cookie"] = "there=1; Path=/"
        return away
    return html("<!doctype html><title>Page</title><main><p>page %s</p></main>" % path)


async def scrape(http, url, **body):
    st, b = await post(http, "/v2/scrape", {"url": url, **body})
    expect(st == 200, "scrape %s answered %s: %s" % (url, st, json.dumps(b)[:800]))
    return b["data"]


def forget(fx):
    del fx.seen[:], fx.requests[:]


def sent(fx, host, path, name):
    """The value of header name on each request for path at host, None where it was absent."""
    got = [r.headers.get(name) for r in fx.requests if r.host.split(":")[0] == host and r.path == path]
    expect(got, "%s%s was never asked for" % (host, path))
    return got


async def t_language(http, fx):
    """Accept-Language is the browser's own header, so every request carries the caller's."""
    forget(fx)
    d = await scrape(http, site("/page"), headers={"accept-language": "eo", "User-Agent": "not-a-browser"})
    expect("own data read" in d["markdown"], "the page's own fetch did not finish: %s" % d["markdown"])
    for host, path in (("site.test", "/page"), ("site.test", "/data"), ("other.test", "/pic.gif")):
        got = sent(fx, host, path, "Accept-Language")
        expect(got == ["eo"], "%s%s: Accept-Language %s" % (host, path, got))
    agents = {r.headers.get("User-Agent") for r in fx.requests}
    expect("not-a-browser" not in agents, "the caller's User-Agent was sent: %s" % agents)
    expect(all(a and "Firefox" in a for a in agents), "the browser's own User-Agent: %s" % agents)


async def t_refused(http, fx):
    forget(fx)
    for name in ("X-Test", "Authorization", "authorization", "Proxy-Authorization", "PROXY-AUTHORIZATION"):
        st, b = await post(http, "/v2/scrape", {"url": site("/page"), "headers": {name: "Bearer hunter2"}})
        said = json.dumps(b)
        expect(st == 400, "a scrape with %s answered %s: %s" % (name, st, said[:400]))
        issue = [i for i in b.get("details", []) if i.get("path") == ["headers"]]
        expect(issue, "no issue at headers: %s" % said)
        words = issue[0]["message"]
        expect(
            all(w in words for w in ("Cookie", "User-Agent", "Accept-Language", name)),
            "the refusal of %s does not name it and the three accepted: %s" % (name, words),
        )
        expect("login is sent as Cookie" in words, "the refusal does not say where a login goes: %s" % words)
        expect("hunter2" not in said, "the refusal repeats the header's value: %s" % said)
    st, b = await post(
        http,
        "/v2/scrape",
        {"url": site("/page"), "headers": {"Cookie": "sid=one", "Accept-Language": "eo", "X-Test": "x"}},
    )
    expect(st == 400, "one unlisted header among accepted ones: %s %s" % (st, b))
    for name in ("X-Test", "Authorization"):
        st, b = await post(
            http, "/v2/crawl", {"url": site("/page"), "scrapeOptions": {"headers": {name: "Bearer hunter2"}}}
        )
        expect(st == 400 and "Accept-Language" in json.dumps(b), "a crawl with %s: %s %s" % (name, st, b))
    expect(not fx.requests, "a refused request reached the site: %s" % fx.seen)


async def t_cookie(http, fx):
    """A Cookie goes to its registrable domain, with Accept-Language beside it or alone."""
    for headers in (
        {"Cookie": "sid=one; theme=dark"},
        {"cookie": "sid=one; theme=dark", "Accept-Language": "eo"},
    ):
        forget(fx)
        d = await scrape(http, site("/page"), headers=headers)
        expect("own data read" in d["markdown"], "the page's own fetch did not finish: %s" % d["markdown"])
        for path in ("/page", "/data"):
            got = sent(fx, "site.test", path, "Cookie")
            expect(
                len(got) == 1 and set((got[0] or "").split("; ")) == {"sid=one", "theme=dark"},
                "site.test%s with %s: Cookie %s" % (path, sorted(headers), got),
            )
        for path in ("/pic.gif", "/lib.js"):
            got = sent(fx, "other.test", path, "Cookie")
            expect(got == [None], "other.test%s was sent the caller's Cookie: %s" % (path, got))


async def t_redirect(http, fx):
    """A redirect away is the browser's own request: the new host's name, and no Cookie."""
    for headers in ({"Cookie": "sid=one", "Accept-Language": "eo"}, {"Cookie": "sid=one"}):
        forget(fx)
        d = await scrape(http, site("/hop"), headers=headers)
        expect("echo at /away" in d["markdown"], "the redirect away did not land: %s" % d["markdown"])
        expect(sent(fx, "site.test", "/hop", "Cookie") == ["sid=one"], "the target was not sent the Cookie")
        away = [(r.host.split(":")[0], r.headers.get("Cookie")) for r in fx.requests if r.path == "/away"]
        expect(away == [("other.test", None)], "the redirect away, as (Host, Cookie): %s" % away)
        if "Accept-Language" in headers:
            got = sent(fx, "other.test", "/away", "Accept-Language")
            expect(got == ["eo"], "the redirect away: Accept-Language %s" % got)


async def t_redirect_jar(http, fx):
    """A load that ends on another site leaves that site's cookies out of the first one's jar."""
    jar = browser.jar_path("site.test")
    with contextlib.suppress(FileNotFoundError):
        os.remove(jar)
    d = await scrape(http, site("/hop"))
    expect(d["metadata"]["url"] == site("/away", "other.test"), "the landing: %s" % d["metadata"])
    with open(jar, encoding="utf-8") as f:
        kept = [(c["name"], c["domain"]) for c in json.load(f)["cookies"]]
    expect(kept == [("here", "site.test")], "the first site's jar holds %s" % kept)


async def t_seeded(http, fx):
    """The caller's Cookie reaches an address given as an IP, is sent over TLS alone when its
    URL is https, and is never quoted in the log."""
    forget(fx)
    await scrape(http, "http://127.0.0.1:%d/page" % fx.port, headers={"Cookie": "sid=one"})
    expect(sent(fx, "127.0.0.1", "/page", "Cookie") == ["sid=one"], "an address was not sent the Cookie")
    context = mock.AsyncMock()
    for url, secure in (("https://site.test/", True), ("http://site.test/", False)):
        await loading.seed_cookies(context, url, "sid=one")
        (cookies,) = context.add_cookies.call_args.args
        expect(cookies[0]["secure"] is secure, "%s seeded %s" % (url, cookies))
    context.add_cookies.side_effect = RuntimeError("bad cookie sid=hunter2")
    with mock.patch.object(loading.log, "warning") as warned:
        await loading.seed_cookies(context, "https://site.test/", "sid=hunter2")
    told = str(warned.call_args_list)
    expect(warned.called and "hunter2" not in told, "the log quotes a cookie: %s" % told)


async def main():
    fx = Fixture(handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("Accept-Language rides on every request, and User-Agent is ignored", t_language),
        ("any other header is refused, a login header included", t_refused),
        ("a Cookie stays on its registrable domain", t_cookie),
        ("a redirect away gets the new Host and no Cookie", t_redirect),
        ("a redirect away leaves the first site's jar its own", t_redirect_jar),
        ("a Cookie for an address, and one for https", t_seeded),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
