"""Tests for a PDF larger than the browser's automation keeps, or compressed: it is
read from the viewer that loaded it, with no second request, inside FILE_MAX_BYTES
and behind the Guard.

Never against a real site: tests/harness.py says how the tests are kept off
real sites, and tests/run.sh runs this file.
"""

import asyncio
import gzip
import hashlib
import io
import os
import re
import sys

import pypdf

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness
from harness import Fixture, expect, inside, site

MB = 1024 * 1024
# What Juggler keeps of one response: a body longer than this is dropped.
KEPT = 10 * MB
LIMIT = 12 * MB

harness.load_service(
    {
        "DATA_DIR": "/tmp/pdf-test",
        "SESSION_DENY_DOMAINS": "denied.test",
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "200",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "SETTLE_MS": "200",
        "FILE_MAX_BYTES": str(LIMIT),
    }
)

from rynocrawl import api, browser, loading, reading

from aiohttp import web

holder = browser.holder


def make_pdf(text, size=0, zeros=0):
    """A one-page PDF whose page says text. With size it is exactly that many bytes,
    filled by a stream no page uses: random bytes, which do not compress, and
    then zeros of them as zero bytes, which do."""

    def build(pad):
        stream = b"BT /F1 24 Tf 72 700 Td (" + text.encode() + b") Tj ET"
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            + b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length " + str(len(pad)).encode() + b" >>\nstream\n" + pad + b"\nendstream",
        ]
        out = b"%PDF-1.4\n"
        offsets = []
        for i, o in enumerate(objs, 1):
            offsets.append(len(out))
            out += str(i).encode() + b" 0 obj\n" + o + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 " + str(len(objs) + 1).encode() + b"\n0000000000 65535 f \n"
        for off in offsets:
            out += ("%010d 00000 n \n" % off).encode()
        out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
        return out

    if not size:
        return build(b"")
    # The pad's length and the table's offset are written into the file, so the
    # pad is cut until the file comes out at size.
    noise = os.urandom(size)
    n = size - len(build(b""))
    for _ in range(5):
        out = build(noise[: n - zeros] + bytes(zeros))
        if len(out) == size:
            return out
        n -= len(out) - size
    raise RuntimeError("no fixture PDF of %d bytes" % size)


def lock_pdf(data, user, size):
    """The PDF encrypted with AES-256, opened by the password user, and grown to size
    bytes by an update that changes nothing: a comment, then a table that points
    back at the first."""
    writer = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(data)))
    writer.encrypt(user_password=user, owner_password="owner-secret", algorithm="AES-256")
    held = io.BytesIO()
    writer.write(held)
    out = held.getvalue()
    trailer = re.search(rb"trailer\s*<<(.*)>>\s*startxref\s*(\d+)\s*%%EOF\s*$", out, re.S)
    if trailer is None:
        raise RuntimeError("the locked fixture PDF has no trailer to copy")
    tail = b"\nxref\n0 0\ntrailer\n<<%s /Prev %s >>\nstartxref\n" % (trailer.group(1), trailer.group(2))
    room = size - len(out) - len(tail) - len(b"\n%%EOF\n")
    for digits in range(1, 12):
        pad = room - digits - 2
        at = len(out) + 1 + pad + 2
        if len(str(at)) == digits:
            noise = os.urandom(pad).replace(b"\n", b"x").replace(b"\r", b"x")
            grown = out + b"%" + noise + b"\n" + tail + str(at).encode() + b"\n%%EOF\n"
            if len(grown) != size or grown[at : at + 4] != b"xref":
                raise RuntimeError("the locked fixture PDF came out wrong")
            return grown
    raise RuntimeError("no locked fixture PDF of %d bytes" % size)


PDFS = {
    "/small.pdf": make_pdf("Hello from a small PDF"),
    # The largest body Juggler keeps, and one byte more.
    "/kept.pdf": make_pdf("Hello from a kept PDF", KEPT),
    "/over.pdf": make_pdf("Hello from an evicted PDF", KEPT + 1),
    "/large.pdf": make_pdf("Hello from a large PDF", LIMIT),
    "/huge.pdf": make_pdf("Never read", LIMIT + 1),
    # Over the limit only once unpacked: 13 MB, of which 2.5 MB is zeros.
    "/packed.pdf": make_pdf("Never unpacked", 13 * MB, zeros=5 * MB // 2),
    # Compressed, and kept by Juggler as sent: 2 MB, and 13 MB nearly all zeros.
    "/zipped.pdf": make_pdf("Hello from a compressed PDF", 2 * MB, zeros=MB),
    "/zipped-huge.pdf": make_pdf("Never handed over", 13 * MB, zeros=13 * MB - MB // 4),
    # Encrypted, as vendors ship manuals: an empty password opens one, and not the other.
    "/locked.pdf": lock_pdf(make_pdf("Hello from a locked PDF"), "", KEPT + 1),
    "/password.pdf": lock_pdf(make_pdf("Never read"), "user-secret", KEPT + 1),
    "/broken.pdf": b"%PDF-1.4\n" + os.urandom(KEPT),
}
# Sent with Content-Encoding gzip.
ZIPPED = {path: gzip.compress(PDFS[path], 1) for path in ("/packed.pdf", "/zipped.pdf", "/zipped-huge.pdf")}
PACKED = ZIPPED["/packed.pdf"]
REDIRECTS = {
    "/to-over": "/over.pdf",
    "/to-huge": "/huge.pdf",
}


async def site_handler(fx, request):
    path = request.path
    if path in REDIRECTS:
        raise web.HTTPFound(REDIRECTS[path])
    if path == "/to-inside":
        raise web.HTTPFound(inside("/over.pdf"))
    if path == "/to-denied":
        raise web.HTTPFound(site("/over.pdf", "denied.test"))
    if path in ZIPPED:
        headers = {"Content-Encoding": "gzip"}
        return web.Response(body=ZIPPED[path], content_type="application/pdf", headers=headers)
    if path == "/stream.pdf":
        # No Content-Length, so only the bytes say how large it is.
        response = web.StreamResponse(headers={"Content-Type": "application/pdf"})
        await response.prepare(request)
        body = PDFS["/over.pdf"]
        for at in range(0, len(body), MB):
            await response.write(body[at : at + MB])
        await response.write_eof()
        return response
    if path == "/ranged.pdf":
        # A site that serves ranges, as a CDN does, and takes a second and a half
        # to send the whole file.
        body = PDFS["/over.pdf"]
        asked = request.http_range
        part = body[asked]
        headers = {
            "Content-Type": "application/pdf",
            "Accept-Ranges": "bytes",
            "Content-Length": str(len(part)),
        }
        partial = asked.start is not None or asked.stop is not None
        if partial:
            start = asked.start if asked.start is not None and asked.start >= 0 else len(body) - len(part)
            headers["Content-Range"] = "bytes %d-%d/%d" % (start, start + len(part) - 1, len(body))
        response = web.StreamResponse(status=206 if partial else 200, headers=headers)
        await response.prepare(request)
        try:
            for at in range(0, len(part), MB):
                await response.write(part[at : at + MB])
                if not partial:
                    await asyncio.sleep(0.15)
            await response.write_eof()
        except ConnectionError:
            pass  # the browser stopped reading
        return response
    if path in PDFS:
        return web.Response(body=PDFS[path], content_type="application/pdf")
    return web.Response(text="<!doctype html><title>Page</title><p>page</p>", content_type="text/html")


async def inside_handler(fx, request):
    return web.Response(body=PDFS["/over.pdf"], content_type="application/pdf")


async def scrape(http, url, want=200, **body):
    async with http.post(harness.API + "/v2/scrape", json={"url": url, **body}) as r:
        st, b = r.status, await r.json(content_type=None)
    expect(st == want, "scrape %s answered %s, wanted %s: %s" % (url, st, want, str(b)[:800]))
    if want == 200:
        expect(b.get("success") is True, "scrape %s: success is not true: %s" % (url, str(b)[:500]))
        return b["data"]
    expect(b.get("success") is False, "a failed scrape did not say success false: %s" % b)
    return b


class Bodies:
    """Each body take_file returned while a with block runs."""

    def __enter__(self):
        self.real = loading.take_file
        self.found: list[bytes] = []

        async def spied(*args, **kwargs):
            found = await self.real(*args, **kwargs)
            if found is not None:
                self.found.append(found["body"])
            return found

        loading.take_file = spied
        return self

    def __exit__(self, *exc):
        loading.take_file = self.real


def same(got, path):
    want = PDFS[path]
    return len(got) == len(want) and hashlib.sha256(got).digest() == hashlib.sha256(want).digest()


# -- the tests --------------------------------------------------------------------


async def t_small(http, fx):
    """A PDF Juggler keeps is read from the response, as before, the viewer never asked."""
    asked = []
    real = reading.viewer_bytes

    async def spied(page):
        asked.append(page.url)
        return await real(page)

    reading.viewer_bytes = spied
    try:
        for path, said in (("/small.pdf", "Hello from a small PDF"), ("/kept.pdf", "Hello from a kept PDF")):
            with Bodies() as bodies:
                d = await scrape(http, site(path))
            expect(said in d["markdown"], "%s: no text: %s" % (path, str(d)[:300]))
            expect("pdf" in d["metadata"].get("contentType", ""), "%s: %s" % (path, d["metadata"]))
            expect(len(bodies.found) == 1 and same(bodies.found[0], path), "%s: not the bytes sent" % path)
            expect(len(fx.hits(path)) == 1, "%s was asked for %d times" % (path, len(fx.hits(path))))
    finally:
        reading.viewer_bytes = real
    expect(not asked, "a PDF the response held was read from the viewer: %s" % asked)


async def t_over(http, fx):
    """A PDF over what Juggler keeps is read, byte for byte, from the one request."""
    for path, file, said in (
        ("/over.pdf", "/over.pdf", "Hello from an evicted PDF"),
        ("/large.pdf", "/large.pdf", "Hello from a large PDF"),
        ("/stream.pdf", "/over.pdf", "Hello from an evicted PDF"),
    ):
        with Bodies() as bodies:
            d = await scrape(http, site(path))
        expect(said in d["markdown"], "%s: no text: %s" % (path, str(d)[:300]))
        expect(d["metadata"].get("sourceURL", site(path)) == site(path), "%s: %s" % (path, d["metadata"]))
        expect(len(bodies.found) == 1 and same(bodies.found[0], file), "%s: not the bytes sent" % path)
        expect(len(fx.hits(path)) == 1, "%s was asked for %d times" % (path, len(fx.hits(path))))


async def t_redirect(http, fx):
    """The same PDF behind a redirect, as a CDN link serves one."""
    with Bodies() as bodies:
        d = await scrape(http, site("/to-over"))
    expect("Hello from an evicted PDF" in d["markdown"], "no text: %s" % str(d)[:300])
    expect(len(bodies.found) == 1 and same(bodies.found[0], "/over.pdf"), "not the bytes sent")
    expect(d["metadata"].get("url") == site("/over.pdf"), "where the load ended: %s" % d["metadata"])
    expect(len(fx.hits("/to-over")) == 1, "the redirect was asked for %d times" % len(fx.hits("/to-over")))


async def t_ranged(http, fx):
    """A site that serves ranges is sent no request by the read: every request for the
    PDF is the viewer's own, made while it loaded."""
    before = []
    real = reading.viewer_bytes

    async def spied(page):
        before.append(len(fx.hits("/ranged.pdf")))
        return await real(page)

    reading.viewer_bytes = spied
    try:
        with Bodies() as bodies:
            d = await scrape(http, site("/ranged.pdf"))
    finally:
        reading.viewer_bytes = real
    expect("Hello from an evicted PDF" in d["markdown"], "no text: %s" % str(d)[:300])
    expect(len(bodies.found) == 1 and same(bodies.found[0], "/over.pdf"), "not the bytes sent")
    asked = [r.headers.get("Range") for r in fx.requests if r.path == "/ranged.pdf"]
    print("      the requests for /ranged.pdf, by Range: %s" % asked, flush=True)
    expect(asked.count(None) == 1, "the whole PDF was asked for %d times" % asked.count(None))
    expect(
        before == [len(asked)], "the read asked the site again: %s before it, %d after" % (before, len(asked))
    )


async def t_locked(http, fx):
    """Over what Juggler keeps, an encrypted PDF reads as a small one does, and one
    the viewer asks a password for or cannot open is a 422 that says so."""
    with Bodies() as bodies:
        d = await scrape(http, site("/locked.pdf"))
    expect("Hello from a locked PDF" in d["markdown"], "an empty user password: %s" % str(d)[:300])
    expect(len(bodies.found) == 1 and same(bodies.found[0], "/locked.pdf"), "not the bytes sent")
    b = await scrape(http, site("/password.pdf"), want=422, timeout=8000)
    expect(b.get("code") == "FILE_UNREADABLE" and "password" in b["error"], "a password: %s" % b)
    b = await scrape(http, site("/broken.pdf"), want=422)
    expect(b.get("code") == "FILE_UNREADABLE" and "PDF" in b["error"], "a broken PDF: %s" % b)
    for path in ("/locked.pdf", "/password.pdf", "/broken.pdf"):
        expect(len(fx.hits(path)) == 1, "%s was asked for %d times" % (path, len(fx.hits(path))))


async def t_zipped(http, fx):
    """A compressed PDF Juggler keeps is read from the viewer, which measures it unpacked
    first, byte for byte, from the one request."""
    asked = []
    real = reading.viewer_bytes

    async def spied(page):
        asked.append(page.url)
        return await real(page)

    reading.viewer_bytes = spied
    try:
        with Bodies() as bodies:
            d = await scrape(http, site("/zipped.pdf"))
    finally:
        reading.viewer_bytes = real
    expect("Hello from a compressed PDF" in d["markdown"], "no text: %s" % str(d)[:300])
    expect(len(bodies.found) == 1 and same(bodies.found[0], "/zipped.pdf"), "not the bytes sent")
    expect(len(asked) == 1, "the viewer was asked %d times" % len(asked))
    hits = len(fx.hits("/zipped.pdf"))
    expect(hits == 1, "/zipped.pdf was asked for %d times" % hits)


async def t_limit(http, fx):
    """A PDF over FILE_MAX_BYTES is still refused: by its stated length, and by its
    length unpacked, which only the viewer knows, before any of it is handed over."""
    for path in ("/huge.pdf", "/to-huge"):
        b = await scrape(http, site(path), want=422)
        expect(
            b.get("code") == "FILE_UNREADABLE"
            and "the PDF is 12 MB; this service reads files up to" in b["error"],
            "%s: %s" % (path, b),
        )
    handed = []
    real = reading.viewer_part

    async def spied(*args):
        handed.append(args[1:])
        return await real(*args)

    real_within = reading.within

    async def crossed(reading_, what):
        got = await real_within(reading_, what)
        if isinstance(got, bytes):
            handed.append((what, len(got)))
        return got

    reading.viewer_part, reading.within = spied, crossed
    try:
        expect(len(PACKED) > KEPT and len(PACKED) < LIMIT, "the packed fixture is %d bytes" % len(PACKED))
        small = len(ZIPPED["/zipped-huge.pdf"])
        expect(small < KEPT, "the compressed fixture is %d bytes" % small)
        answers = [await scrape(http, site(path), want=422) for path in ("/packed.pdf", "/zipped-huge.pdf")]
    finally:
        reading.viewer_part, reading.within = real, real_within
    for b in answers:
        expect(
            b.get("code") == "FILE_UNREADABLE"
            and "the PDF is 13 MB; this service reads files up to" in b["error"],
            "a PDF over the limit once unpacked: %s" % b,
        )
    expect(not handed, "a PDF over the limit was handed over: %s" % handed)


async def t_guard(http, fx, inner):
    """A redirect to a refused address is refused, whatever the size of what is there."""
    for path in ("/to-inside", "/to-denied"):
        b = await scrape(http, site(path), want=403)
        expect(b.get("code") == "TARGET_REFUSED" and b["error"].startswith("refused: "), "%s: %s" % (path, b))
    expect(not inner.seen, "the private address was sent %s" % inner.seen)
    expect(not fx.hits("/over.pdf", "denied.test"), "the denied name was sent a request")


async def main():
    fx, inner = Fixture(site_handler), Fixture(inside_handler)
    for f in (fx, inner):
        await f.start()
    harness.SITE_PORT, harness.INSIDE_PORT = fx.port, inner.port
    tests = [
        ("a PDF the response holds", t_small),
        ("a PDF over what the browser keeps", t_over),
        ("a redirect to a PDF over what the browser keeps", t_redirect),
        ("a PDF from a site that serves ranges", t_ranged),
        ("a locked, a password and a broken PDF over what the browser keeps", t_locked),
        ("a compressed PDF the response holds", t_zipped),
        ("a PDF over FILE_MAX_BYTES", t_limit),
        ("a redirect to a refused address", lambda h, f: t_guard(h, f, inner)),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
