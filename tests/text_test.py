"""Tests for a text or JSON response larger than the browser's automation keeps, or
compressed: it is read from the document the browser made of it, with no second
request, inside FILE_MAX_BYTES, and a response the browser holds no exact copy of
is a 422 that says so. A compressed XML response is measured unpacked by the
browser's count before it is read. Text is decoded by its byte order mark or the
charset it names. Text that the browser downloads, such as a feed, is read too.

Never against a real site: tests/harness.py says how the tests are kept off
real sites, and tests/run.sh runs this file.
"""

import base64
import gzip
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness
from harness import Fixture, expect, site

MB = 1024 * 1024
# What Juggler keeps of one response: a body longer than this, as sent, is dropped.
KEPT = 10 * MB
# Raised past the default of 20 MB, as an operator may.
LIMIT = 24 * MB

harness.load_service(
    {
        "DATA_DIR": "/tmp/text-test",
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "200",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "SETTLE_MS": "200",
        "FILE_MAX_BYTES": str(LIMIT),
        "CONVERT_MAX_S": "60",
    }
)

from rynocrawl import api, browser, document, loading, reading

from aiohttp import web

holder = browser.holder


def fill(unit, size):
    """unit repeated and cut to size bytes."""
    return (unit * (size // len(unit) + 1))[:size]


def noise(size):
    """size bytes of text that barely compresses: lines of random base64."""
    lines = base64.b64encode(os.urandom(size * 3 // 4 + 64))
    return b"\n".join(lines[at : at + 99] for at in range(0, size, 100))[:size]


def rows(size, pad=b"x"):
    """A JSON document of exactly size bytes."""
    head, tail = b'{"marker": "json-marker", "rows": "', b'"}'
    return head + fill(pad, size - len(head) - len(tail)) + tail


ACCENTS = "café 中文 \U0001f600 text-marker\n".encode()
# Every byte windows-1252 reads, the five it leaves to the C1 controls among them.
HIGH = b"latin-marker " + bytes(range(0x80, 0x100)) + b"\n"
# Not UTF-8: a lone start byte, a cut sequence, an overlong form and a surrogate.
BROKEN = b"broken-marker \xff \xe4\xb8 \xc0\xaf \xed\xa0\x80 \xf0\x9f\x98 end\n"

XML_HEAD = b'<?xml version="1.0"?>\n'

# path -> (Content-Type, the body as sent, Content-Encoding)
SENT: dict[str, tuple[str, bytes, str]] = {
    "/kept.txt": ("text/plain", fill(b"text-marker at the cap\n", KEPT), ""),
    "/kept.json": ("application/json", rows(KEPT), ""),
    "/over.txt": ("text/plain; charset=utf-8", fill(ACCENTS, KEPT + 1), ""),
    "/over.json": ("application/json", rows(KEPT + 1), ""),
    "/nocharset.txt": ("text/plain", fill(ACCENTS, KEPT + 1), ""),
    "/latin.txt": ("text/plain", fill(HIGH, KEPT + 1), ""),
    "/broken.txt": ("text/plain; charset=utf-8", fill(BROKEN, KEPT + 1), ""),
    "/crlf.txt": ("text/plain", fill(b"text-marker one\r\ntwo\rthree\n", KEPT + 1), ""),
    "/bom.txt": ("text/plain; charset=utf-8", b"\xef\xbb\xbf" + fill(b"text-marker bom\n", KEPT), ""),
    # Over the default limit of 20 MB and within the one set here.
    "/large.json": ("application/json", rows(21 * MB), ""),
    "/huge.txt": ("text/plain", fill(b"never read\n", LIMIT + 1), ""),
    "/sjis.txt": (
        "text/plain; charset=shift_jis",
        fill("日本語 never read\n".encode("shift_jis"), KEPT + 1),
        "",
    ),
    # A charset named, as a reader's browser reads it: latin-1 as windows-1252.
    "/latin1.txt": ("text/plain; charset=ISO-8859-1", HIGH, ""),
    "/latin1-over.txt": ("text/plain; charset=iso-8859-1", fill(HIGH, KEPT + 1), ""),
    "/ms932.txt": ("text/plain; charset=Windows-31J", "日本語① ms932-marker\n".encode("cp932"), ""),
    "/sjis-small.txt": ("text/plain; charset=shift_jis", "日本語 sjis-marker\n".encode("shift_jis"), ""),
    # A codec Python holds that is no web encoding, with a decoder that is slow on a large body.
    "/punycode.txt": ("text/plain; charset=punycode", ACCENTS, ""),
    # Firefox shows Markdown as it shows plain text, in a <pre>.
    "/over.md": ("text/markdown", fill(b"# text-marker md\n", KEPT + 1), ""),
    "/over.xml": (
        "application/xml",
        b'<?xml version="1.0"?>\n<r>' + (b"<i>" + b"x" * 104857 + b"</i>\n") * 101 + b"</r>",
        "",
    ),
    # 600,000 small elements in 6 MB, within what the browser keeps. Firefox's
    # pretty-printed tree of it crashed the tab in a 3 GB container.
    "/many.xml": (
        "application/xml",
        b'<?xml version="1.0"?>\n<r><m>xml-marker</m>' + b"<item><a>x</a><b>y</b></item>" * 200_000 + b"</r>",
        "",
    ),
}
FEED = b'<?xml version="1.0"?>\n<rss version="2.0"><channel><title>feed-marker</title></channel></rss>\n'
RECORD = b'{"marker": "json-marker"}\n'
# Types Firefox saves as a download, and the text each holds.
SAVED = {
    "/feed.rss": ("application/rss+xml", FEED, FEED.decode()),
    "/feed.atom": (
        "application/atom+xml; charset=iso-8859-1",
        FEED + HIGH,
        (FEED + HIGH).decode("cp1252", "replace"),
    ),
    "/api.json": ("application/vnd.api+json", RECORD, RECORD.decode()),
    "/ld.json": ("application/ld+json", b"\xef\xbb\xbf" + RECORD, RECORD.decode()),
}
# Text whose byte order mark is not part of it, and overrides the charset named.
MARKED = {
    "/marked.json": ("application/json", b"\xef\xbb\xbf" + RECORD, RECORD.decode()),
    "/marked.txt": ("text/plain; charset=iso-8859-1", b"\xef\xbb\xbf" + ACCENTS, ACCENTS.decode()),
    "/marked16.txt": ("text/plain", b"\xff\xfe" + ACCENTS.decode().encode("utf-16-le"), ACCENTS.decode()),
}
# Text types besides plain text and JSON.
OTHER = {
    "/doc.md": ("text/markdown; charset=utf-8", b"# Title\n\nSome *text*.\n", "# Title\n\nSome *text*.\n"),
    "/old.json": ("text/json", RECORD, RECORD.decode()),
}
for _path, (_ctype, _body, _) in {**SAVED, **MARKED, **OTHER}.items():
    SENT[_path] = (_ctype, _body, "")
SENT["/packed.rss"] = ("application/rss+xml", gzip.compress(FEED), "gzip")

PLAIN = {
    # Small as sent, and 12 MB unpacked: Juggler keeps it.
    "/packed-kept.json": ("application/json", rows(12 * MB)),
    # Over what Juggler keeps as sent, and within the limit unpacked.
    "/packed-over.json": ("application/json", rows(14 * MB, pad=noise(13 * MB).replace(b"\n", b" "))),
    "/packed-over.txt": ("text/plain; charset=utf-8", b"text-marker packed\n" + noise(14 * MB)),
    # Within the limit as sent, and over it unpacked.
    "/packed-huge.txt": ("text/plain", noise(14 * MB) + b"z" * (11 * MB)),
    # Small as sent, and over the limit unpacked.
    "/packed-bomb.txt": ("text/plain", b"z" * (LIMIT + MB)),
    "/packed-bomb.xml": ("application/xml", XML_HEAD + b"<r>" + b"z" * (LIMIT + MB) + b"</r>"),
    # XML, which the browser holds parsed, within the limit.
    "/packed.xml": ("application/xml", XML_HEAD + b"<r><m>xml-marker</m><t>" + b"x" * MB + b"</t></r>"),
}
for _path, (_ctype, _body) in PLAIN.items():
    SENT[_path] = (_ctype, gzip.compress(_body, 1), "gzip")


def unpacked(path):
    return PLAIN[path][1] if path in PLAIN else SENT[path][1]


async def site_handler(fx, request):
    path = request.path
    if path == "/to-over":
        raise web.HTTPFound("/over.txt")
    if path == "/stream.txt":
        # No Content-Length, so only the bytes say how large it is.
        response = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8"})
        await response.prepare(request)
        body = SENT["/over.txt"][1]
        for at in range(0, len(body), MB):
            await response.write(body[at : at + MB])
        await response.write_eof()
        return response
    if path in SENT:
        ctype, body, packed = SENT[path]
        headers = {"Content-Type": ctype}
        if packed:
            headers["Content-Encoding"] = packed
        return web.Response(body=body, headers=headers)
    if path == "/favicon.ico":
        return web.Response(status=404)
    return web.Response(text="<!doctype html><title>Page</title><p>page</p>", content_type="text/html")


async def scrape(http, url, want=200, **body):
    async with http.post(harness.API + "/v2/scrape", json={"url": url, "timeout": 90000, **body}) as r:
        st, b = r.status, await r.json(content_type=None)
    expect(st == want, "scrape %s answered %s, wanted %s: %s" % (url, st, want, str(b)[:800]))
    if want == 200:
        expect(b.get("success") is True, "scrape %s: success is not true: %s" % (url, str(b)[:500]))
        return b["data"]
    expect(b.get("success") is False, "a failed scrape did not say success false: %s" % b)
    return b


class Reads:
    """Each text raw_text returned, and each read of a document's copy, while a with
    block runs."""

    def __enter__(self):
        self.raw, self.copy = loading.raw_text, getattr(reading, "kept_text", None)
        self.texts: list[str] = []
        self.copies = 0

        async def spied_raw(*args, **kwargs):
            text = await self.raw(*args, **kwargs)
            self.texts.append(text)
            return text

        loading.raw_text = spied_raw
        copy = self.copy
        if copy is not None:

            async def spied_copy(page):
                self.copies += 1
                return await copy(page)

            reading.kept_text = spied_copy
        return self

    def __exit__(self, *exc):
        loading.raw_text = self.raw
        if self.copy is not None:
            reading.kept_text = self.copy


def same(got, want):
    return (
        len(got) == len(want)
        and hashlib.sha256(got.encode()).digest() == hashlib.sha256(want.encode()).digest()
    )


async def read(http, fx, path, want, marker):
    """Scrape path once: the text read is want, the answer holds marker, the site saw one
    request, and the document's copy was read only when Juggler dropped the body or the
    body came compressed."""
    _, sent, packed = SENT["/over.txt" if path == "/stream.txt" else path]
    copied = len(sent) > KEPT or bool(packed)
    with Reads() as reads:
        d = await scrape(http, site(path))
    expect(len(reads.texts) == 1, "%s: raw_text returned %d texts" % (path, len(reads.texts)))
    got = reads.texts[0]
    expect(
        same(got, want),
        "%s: %d characters read, %d wanted; they first differ at %s"
        % (
            path,
            len(got),
            len(want),
            next((i for i, (a, b) in enumerate(zip(got, want, strict=False)) if a != b), "the end"),
        ),
    )
    expect(marker in d["markdown"], "%s: the answer lacks %r: %s" % (path, marker, d["markdown"][:200]))
    expect(len(fx.hits(path)) == 1, "%s was asked for %d times" % (path, len(fx.hits(path))))
    expect(
        reads.copies == (1 if copied else 0),
        "%s: the document's copy was read %d times" % (path, reads.copies),
    )


def decoded(path):
    """What raw_text makes of a body it has whole."""
    return unpacked(path).decode("utf-8", "replace")


# -- the tests --------------------------------------------------------------------


async def t_kept(http, fx):
    """A body Juggler keeps is read from the response, as before, the document never
    asked. A compressed one is read from the document, which measures it unpacked first.
    Compressed XML, which the document holds parsed, is read from the response."""
    await read(http, fx, "/kept.txt", decoded("/kept.txt"), "text-marker")
    await read(http, fx, "/kept.json", decoded("/kept.json"), "json-marker")
    await read(http, fx, "/packed-kept.json", decoded("/packed-kept.json"), "json-marker")
    await read(http, fx, "/packed.xml", decoded("/packed.xml"), "xml-marker")


async def t_over(http, fx):
    """A body one byte over what Juggler keeps is read whole, character for character."""
    await read(http, fx, "/over.txt", decoded("/over.txt"), "text-marker")
    await read(http, fx, "/over.json", decoded("/over.json"), "json-marker")
    json.loads(decoded("/over.json"))
    await read(http, fx, "/stream.txt", decoded("/over.txt"), "text-marker")
    with Reads() as reads:
        d = await scrape(http, site("/to-over"))
    expect(len(reads.texts) == 1 and same(reads.texts[0], decoded("/over.txt")), "a redirect to the text")
    expect(d["metadata"].get("url") == site("/over.txt"), "where the load ended: %s" % d["metadata"])


async def t_encodings(http, fx):
    """UTF-8 that names no charset, bytes that are no UTF-8, and UTF-8 that is broken
    read as a small body of the same bytes reads."""
    await read(http, fx, "/nocharset.txt", decoded("/nocharset.txt"), "text-marker")
    await read(http, fx, "/latin.txt", decoded("/latin.txt"), "latin-marker")
    await read(http, fx, "/broken.txt", decoded("/broken.txt"), "broken-marker")


async def t_differs(http, fx):
    """What the browser's copy changes: a CR LF or a CR is an LF, and a byte order mark is gone."""
    want = decoded("/crlf.txt").replace("\r\n", "\n").replace("\r", "\n")
    await read(http, fx, "/crlf.txt", want, "text-marker")
    whole = decoded("/bom.txt")
    expect(whole[0] == "﻿", "the fixture has no byte order mark")
    await read(http, fx, "/bom.txt", whole[1:], "text-marker")


async def t_charsets(http, fx):
    """A body is decoded by the charset its Content-Type names, a latin-1 name as
    windows-1252, whether the response or the document holds it. A name that is no
    web encoding is read as UTF-8, as a body that names none is (t_encodings)."""
    latin = unpacked("/latin1.txt").decode("cp1252", "replace")
    await read(http, fx, "/latin1.txt", latin, "latin-marker")
    await read(http, fx, "/latin1-over.txt", unpacked("/latin1-over.txt").decode("cp1252", "replace"), "é")
    expect("é" in latin and "€" in latin, "the latin-1 fixture read wrong: %r" % latin)
    await read(http, fx, "/sjis-small.txt", "日本語 sjis-marker\n", "日本語")
    await read(http, fx, "/ms932.txt", "日本語① ms932-marker\n", "日本語①")
    await read(http, fx, "/punycode.txt", decoded("/punycode.txt"), "text-marker")


async def t_text_types(http, fx):
    """A text response is returned as its own text, without a code fence or a byte order
    mark, whether Firefox shows it or downloads it."""
    for path, (ctype, _, want) in {**SAVED, **MARKED, **OTHER}.items():
        d = await scrape(http, site(path), formats=["markdown", "html", "rawHtml", "links"])
        for form in ("markdown", "html", "rawHtml"):
            expect(d[form] == want, "%s (%s) as %s: %r" % (path, ctype, form, d[form][:200]))
        expect(d["links"] == [] and d["metadata"]["contentType"] == ctype, "%s: %s" % (path, d))
        expect(len(fx.hits(path)) == 1, "%s was asked for %d times" % (path, len(fx.hits(path))))
    d = await scrape(http, site("/packed.rss"))
    expect(d["markdown"] == FEED.decode(), "a compressed feed: %r" % d["markdown"][:200])
    await read(http, fx, "/over.md", decoded("/over.md"), "text-marker")
    # The bytes decide what a download is: gzip under a feed's type is no text.
    packed = {"body": gzip.compress(FEED), "content": "", "contentType": "application/rss+xml"}
    expect(document.as_text(packed) is packed, "a gzipped download was read as text")


async def t_raised(http, fx):
    """With the limit raised, a body over the default of 20 MB is read."""
    await read(http, fx, "/large.json", decoded("/large.json"), "json-marker")


async def t_packed(http, fx):
    """A compressed body over what Juggler keeps, as sent, is read unpacked."""
    for path in ("/packed-over.json", "/packed-over.txt"):
        sent = len(SENT[path][1])
        expect(sent > KEPT, "%s is %d bytes as sent, which Juggler keeps" % (path, sent))
    await read(http, fx, "/packed-over.json", decoded("/packed-over.json"), "json-marker")
    await read(http, fx, "/packed-over.txt", decoded("/packed-over.txt"), "text-marker")


async def t_limit(http, fx):
    """A body over FILE_MAX_BYTES is the 422 it was: by its stated length, and by its
    length unpacked, measured in the browser with none of it handed over."""
    b = await scrape(http, site("/huge.txt"), want=422)
    expect(
        b.get("code") == "FILE_UNREADABLE"
        and "the response is 24 MB; this service reads text up to 24 MB" in b["error"],
        "a body over the limit: %s" % b,
    )
    handed = []
    real, real_within = reading.viewer_part, reading.within

    async def spied(*args):
        handed.append(args[1:])
        return await real(*args)

    async def crossed(reading_, what):
        got = await real_within(reading_, what)
        if isinstance(got, bytes):
            handed.append((what, len(got)))
        return got

    paths = ("/packed-huge.txt", "/packed-bomb.txt", "/packed-bomb.xml")
    reading.viewer_part, reading.within = spied, crossed
    try:
        sent = len(SENT["/packed-huge.txt"][1])
        expect(
            KEPT < sent < LIMIT < len(unpacked("/packed-huge.txt")), "the packed fixture is %d bytes" % sent
        )
        for path in paths[1:]:
            expect(len(SENT[path][1]) < MB, "%s is %d bytes as sent" % (path, len(SENT[path][1])))
        answers = [await scrape(http, site(path), want=422) for path in paths]
    finally:
        reading.viewer_part, reading.within = real, real_within
    for path, b in zip(paths, answers, strict=True):
        expect(
            b.get("code") == "FILE_UNREADABLE"
            and "the response is 25 MB; this service reads text up to 24 MB" in b["error"],
            "%s, a body over the limit once unpacked: %s" % (path, b),
        )
        expect(len(fx.hits(path)) == 1, "%s, the body over the limit, was asked for again" % path)
    expect(not handed, "a body over the limit was handed over: %s" % handed)


async def t_many_xml(http, fx):
    """XML of 600,000 small elements within what the browser keeps is read whole from the
    response. Firefox's pretty-printer, which the service turns off, crashed its tab."""
    await read(http, fx, "/many.xml", decoded("/many.xml"), "xml-marker")


async def t_no_copy(http, fx):
    """A body the browser holds no exact copy of is a 422 that says why, and no second
    request: XML, which it holds parsed, and text it decoded from Shift_JIS."""
    for path in ("/over.xml", "/sjis.txt"):
        b = await scrape(http, site(path), want=422)
        expect(
            b.get("code") == "FILE_UNREADABLE"
            and "the response is 10" in b["error"]
            and "the browser keeps the bytes of a response of this kind only up to 10 MB" in b["error"],
            "%s: %s" % (path, b),
        )
        expect(len(fx.hits(path)) == 1, "%s was asked for %d times" % (path, len(fx.hits(path))))


async def main():
    fx = Fixture(site_handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("text, JSON and compressed XML the response holds", t_kept),
        ("text and JSON over what the browser keeps", t_over),
        ("text in three encodings over what the browser keeps", t_encodings),
        ("text in the charset its Content-Type names", t_charsets),
        ("feeds, JSON types and Markdown as their own text", t_text_types),
        ("what the browser's copy changes", t_differs),
        ("JSON over the default limit, with the limit raised", t_raised),
        ("compressed text and JSON over what the browser keeps", t_packed),
        ("text over FILE_MAX_BYTES", t_limit),
        ("XML of 600,000 small elements", t_many_xml),
        ("XML and Shift_JIS text over what the browser keeps", t_no_copy),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
