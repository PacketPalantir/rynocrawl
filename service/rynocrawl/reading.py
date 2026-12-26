"""What a load reads of its page, each within its limit: a PDF from the response or
from the browser's viewer, a text or JSON response, and the rendered HTML.
"""

import asyncio
import base64
import codecs
import contextlib

from playwright.async_api import Error as PlaywrightError

from .base import megabytes, whole
from .visible import TooLarge, page_html


# The largest file (a PDF, a gzipped sitemap, a JSON or text response) the API
# reads from a load.
FILE_MAX_BYTES = whole("FILE_MAX_BYTES", 20 * 1024 * 1024, 0, 2**40)


# The largest rendered page, as HTML, a load hands on.
PAGE_MAX_BYTES = whole("PAGE_MAX_BYTES", 10 * 1024 * 1024, 0, 2**40)


# Seconds one question to a page may take: its title, its HTML, a response's
# body. A page whose script never yields answers none of them.
TITLE_S = 5
READ_S = 15


async def within(reading, what):
    """What reading returns, given READ_S to return it."""
    try:
        return await asyncio.wait_for(reading, READ_S)
    except TimeoutError:
        # Worded as Playwright words its own, so UNREACHABLE maps it to a 504.
        raise RuntimeError("Timeout %dms exceeded while reading %s" % (READ_S * 1000, what)) from None


class FileProblem(Exception):
    """A file or a page the service cannot make a document of: too large, encrypted, broken,
    too slow to convert, or a download that is neither a PDF nor text. Answered 422."""


def header_size(headers):
    try:
        return int(headers.get("content-length") or 0)
    except ValueError:
        return 0


async def wire_size(doc):
    """The bytes of a response's body as they crossed the network, by the browser's
    count, or 0 when it cannot say. A response with no Content-Length has no
    other size before it is read.

    A compressed body is counted compressed. Playwright hands a body over whole
    and unpacked, with no way to read part of one. take_file() and raw_text()
    measure a compressed body unpacked in the browser before they read it."""
    try:
        sizes = await asyncio.wait_for(doc.request.sizes(), TITLE_S)
        return int(sizes.get("responseBodySize") or 0)
    except Exception:  # a response that never finished has no count
        return 0


def packed(headers):
    """True for a response sent with a Content-Encoding, which Playwright hands over unpacked."""
    return (headers.get("content-encoding") or "").strip().lower() not in ("", "identity")


# The length of the response page shows, unpacked, by the browser's own count: its
# navigation entry's decodedBodySize. The page's script cannot change what this world
# reads. null when the page shows another response than the one at url.
UNPACKED = """([url]) => {
  const entry = performance.getEntriesByType('navigation')[0];
  if (!entry || entry.name.split('#')[0] !== url.split('#')[0]) return null;
  return entry.decodedBodySize;
}"""


async def unpacked_within(page, doc, what, over):
    """Raise FileProblem when the browser counts doc's body unpacked over FILE_MAX_BYTES,
    or cannot count it. This is how a compressed body is measured before it is read,
    when the browser holds no copy of it that it can measure. Playwright hands a body
    over whole and unpacked. One that unpacks to hundreds of MB closes the browser."""
    try:
        size = await asyncio.wait_for(page.evaluate(UNPACKED, [doc.url]), TITLE_S)
    except Exception:  # the page may have closed or hung
        size = None
    if not isinstance(size, int) or isinstance(size, bool):
        raise FileProblem("%s is compressed, and the browser cannot say how large it is unpacked" % what)
    if size > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(size))


# What Playwright says of a body the browser no longer holds. Juggler, the
# browser's automation, keeps a response's body only up to 10 MB as it crossed
# the network, and up to 100 MB for a tab, and no setting moves either
# (NetworkObserver.js, MAX_RESPONSE_STORAGE_SIZE).
EVICTED = "was evicted"


# The bytes one question to the page brings back, of a PDF in its viewer or of a text
# response's document (kept_text). A whole PDF in one
# answer would be one message of FILE_MAX_BYTES and a third.
VIEWER_PART = 4 * 1024 * 1024


# The page's own window, which evaluate's world sees only through this.
VIEWER = "document.defaultView.wrappedJSObject.PDFViewerApplication"


# Waits for the viewer to open its PDF, and says how long the PDF is. The
# document's type is read from the browser and no page can set it: a document
# of this type is Firefox's viewer, in which no script of the site's runs. The
# length is the file's, unpacked, and resolves once the whole file has arrived,
# so the read after it asks the site for nothing.
VIEWER_OPENED = """async () => {
  if (document.contentType !== 'application/pdf') return {why: 'absent'};
  const view = document.defaultView.wrappedJSObject;
  const app = view && view.PDFViewerApplication;
  if (!app) return {why: 'absent'};
  let task = null, failed = false;
  while (!app.pdfDocument) {
    const prompt = document.getElementById('passwordDialog');
    if (prompt && prompt.open) return {why: 'password'};
    if (failed) return {why: 'broken'};
    if (app.pdfLoadingTask && app.pdfLoadingTask !== task) {
      task = app.pdfLoadingTask;
      // Awaited here: the page may not call a function of this world.
      (async () => { try { await task.promise; } catch { failed = true; } })();
    }
    await new Promise(done => setTimeout(done, 100));
  }
  return {length: (await app.pdfDocument.getDownloadInfo()).length};
}"""


async def viewer_part(data, start, end):
    """The bytes of data, a handle on the viewer's copy of its PDF, from start to end."""
    part = await data.evaluate("(d, [a, b]) => d.subarray(a, b).toBase64()", [start, end])
    return base64.b64decode(part, validate=True)


async def handed_over(data, size, what):
    """The size bytes of data, a handle on a Uint8Array in the page, in parts of
    VIEWER_PART. what names them in the error for a part that came back short."""
    parts = []
    for start in range(0, size, VIEWER_PART):
        end = min(start + VIEWER_PART, size)
        part = await viewer_part(data, start, end)
        if len(part) != end - start:
            raise RuntimeError(
                "the browser handed over %d bytes of %s for %d" % (len(part), what, end - start)
            )
        parts.append(part)
    return b"".join(parts)


async def viewer_bytes(page):
    """The bytes of the PDF that page's viewer shows, or None when it shows none.

    This is how a PDF is read once Juggler has dropped its body. The viewer
    was handed the same response's bytes and keeps them, so this is the one
    load's own file and no request is made for it. The viewer says how long
    the file is before any of it is handed over, and one over FILE_MAX_BYTES
    is refused there. Raises FileProblem for that, for a PDF the viewer asks a
    password for, and for one it cannot open."""
    over = "the PDF is %s; this service reads files up to " + megabytes(FILE_MAX_BYTES)
    opened = await page.evaluate(VIEWER_OPENED)
    why = opened.get("why")
    if why == "absent":
        return None
    if why == "password":
        # As document.pdf_result words the same refusal.
        raise FileProblem("the PDF is encrypted with a password")
    if why == "broken":
        raise FileProblem("the PDF could not be read (the browser could not open it)")
    length = opened.get("length")
    if not isinstance(length, int) or isinstance(length, bool):
        return None
    if length > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(length))
    data = await page.evaluate_handle("async () => await %s.pdfDocument.getData()" % VIEWER)
    try:
        kind, size = await data.evaluate("d => [Object.prototype.toString.call(d), d.length]")
        if kind != "[object Uint8Array]" or not isinstance(size, int):
            return None
        if size > FILE_MAX_BYTES:
            raise FileProblem(over % megabytes(size))
        return await handed_over(data, size, "a PDF")
    finally:
        with contextlib.suppress(Exception):  # the page may have closed
            await data.dispose()


async def take_file(doc, page=None):
    """A PDF the browser showed in its viewer: the main response's own bytes, so no
    second request. One compressed, or too large for Juggler to have kept, is read
    from the viewer of page, which holds the same bytes and measures them unpacked
    before any of them is handed over. A compressed one the viewer does not show is
    measured by the browser's count (unpacked_within) before it is read."""
    if doc is None:
        return None
    headers = await doc.all_headers()
    ctype = headers.get("content-type") or ""
    if "application/pdf" not in ctype.lower():
        return None
    over = "the PDF is %s; this service reads files up to " + megabytes(FILE_MAX_BYTES)
    size = header_size(headers) or await wire_size(doc)
    if size > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(size))
    viewed = page is not None and packed(headers)
    body = await within(viewer_bytes(page), "the PDF") if viewed else None
    if viewed and body is None:
        await unpacked_within(page, doc, "the PDF", over)
    if body is None:
        try:
            body = await within(doc.body(), "the PDF")
        except PlaywrightError as exc:
            if page is None or viewed or EVICTED not in str(exc):
                raise
            body = await within(viewer_bytes(page), "the PDF")
            if body is None:
                raise exc from None
    if len(body) > FILE_MAX_BYTES:
        raise FileProblem("the PDF is over %s" % megabytes(FILE_MAX_BYTES))
    return {
        "content": "",
        "body": body,
        "url": doc.url,
        "status": doc.status,
        "contentType": ctype,
        "blocked": False,
    }


# Reads the text of a plain-text, Markdown or JSON response from the document Firefox made
# of it: one <pre> holding the body, decoded. The answer is a handle on the
# body's bytes, or why there is none: {why: 'absent'} for any other document,
# and {size} for one over the limit given, which stays in the browser.
#
# The document's type and encoding are read from the browser, and no script runs
# in such a document, so no page chooses what this returns. The bytes are the
# response's own, unpacked, with three differences the parser made: a CR LF
# or a lone CR is one LF, a byte order mark is gone, and a NUL in UTF-8 is
# U+FFFD. The text is turned back into bytes only from the two encodings that
# lose nothing: UTF-8, and windows-1252, which gives every byte a character.
# Firefox reads a response that names no encoding as windows-1252, so a UTF-8
# body with no charset comes back whole. Text Firefox decoded from any other
# encoding cannot be turned back exactly, and is absent.
KEPT_TEXT = r"""([limit]) => {
  const shown = ['text/plain', 'text/markdown', 'application/json', 'text/json'];
  if (!shown.includes(document.contentType)) return {why: 'absent'};
  const body = document.body;
  if (!body || body.childNodes.length !== 1 || body.firstChild.nodeName !== 'PRE') return {why: 'absent'};
  const pre = body.firstChild;
  const text = pre.textContent;
  if (text.length > limit) return {size: text.length};
  if (document.characterSet === 'UTF-8') {
    let size = 0;
    for (let i = 0; i < text.length; i++) {
      const c = text.charCodeAt(i);
      size += c < 0x80 ? 1 : c < 0x800 ? 2 : c >= 0xd800 && c < 0xe000 ? 2 : 3;
    }
    if (size > limit) return {size};
    return new TextEncoder().encode(text);
  }
  if (document.characterSet !== 'windows-1252') return {why: 'absent'};
  const odd = '\u20ac\u0081\u201a\u0192\u201e\u2026\u2020\u2021'
    + '\u02c6\u2030\u0160\u2039\u0152\u008d\u017d\u008f'
    + '\u0090\u2018\u2019\u201c\u201d\u2022\u2013\u2014'
    + '\u02dc\u2122\u0161\u203a\u0153\u009d\u017e\u0178';
  const back = new Map();
  for (let i = 0; i < odd.length; i++) back.set(odd.charCodeAt(i), 0x80 + i);
  const bytes = new Uint8Array(text.length);
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    if (c < 0x80 || (c >= 0xa0 && c <= 0xff)) { bytes[i] = c; continue; }
    const b = back.get(c);
    if (b === undefined) return {why: 'absent'};
    bytes[i] = b;
  }
  return bytes;
}"""


async def kept_text(page):
    """The bytes of the plain-text, Markdown or JSON response page shows, from the document
    Firefox made of it, or None when the document holds no exact copy.

    This is how a text response is read once Juggler has dropped its body, with
    no request made for it. KEPT_TEXT says what the bytes are and how they
    differ from the response's. Raises FileProblem for a body over
    FILE_MAX_BYTES, which is measured in the browser and never handed over."""
    data = await page.evaluate_handle(KEPT_TEXT, [FILE_MAX_BYTES])
    try:
        kind, size = await data.evaluate("d => [Object.prototype.toString.call(d), d.length || d.size || 0]")
        if not isinstance(size, int) or isinstance(size, bool):
            return None
        if size > FILE_MAX_BYTES:
            raise FileProblem(
                "the response is %s; this service reads text up to %s"
                % (megabytes(size), megabytes(FILE_MAX_BYTES))
            )
        if kind != "[object Uint8Array]":
            return None
        return await handed_over(data, size, "a response")
    finally:
        with contextlib.suppress(Exception):  # the page may have closed
            await data.dispose()


async def raw_text(doc, headers, page=None):
    """A JSON or text response's own text, within FILE_MAX_BYTES.

    A compressed body, and one too large for Juggler to have kept (EVICTED), is
    read from the document page shows, when that holds an exact copy: plain text,
    Markdown and JSON. Its length unpacked is measured there before any of it is handed
    over. XML has no such copy, since the browser holds it parsed. Compressed, it
    is measured by the browser's count (unpacked_within) before it is read. Too
    large for Juggler, it is a FileProblem that says so. No second request is
    made for any of them."""
    over = "the response is %s; this service reads text up to " + megabytes(FILE_MAX_BYTES)
    size = header_size(headers) or await wire_size(doc)
    if size > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(size))
    copied = page is not None and packed(headers)
    body = await within(kept_text(page), "the response") if copied else None
    if copied and body is None:
        await unpacked_within(page, doc, "the response", over)
    if body is None:
        try:
            body = await within(doc.body(), "the response")
        except PlaywrightError as exc:
            if EVICTED not in str(exc):
                raise
            body = await within(kept_text(page), "the response") if page is not None and not copied else None
            if body is None:
                raise FileProblem(
                    "the response is %s; the browser keeps the bytes of a response of this kind "
                    "only up to 10 MB, as sent" % (megabytes(size) if size else "over 10 MB")
                ) from None
    if len(body) > FILE_MAX_BYTES:
        raise FileProblem(over % megabytes(len(body)))
    return text_of(body, headers)


# The encodings a response's charset may name, by Python's name for each: those of the
# WHATWG Encoding Standard that Python decodes. text_of() reads a name in LATIN as
# windows-1252 and any other as UTF-8. Python has a codec of its own, cp932, for
# "windows-31j" and "ms932", which the standard reads as Shift_JIS. Some of Python's
# codecs are no text encoding at all, and punycode's decoder takes time that grows with
# the square of its input.
CHARSETS = frozenset(
    {
        "utf-8",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "cp866",
        "iso8859-2",
        "iso8859-3",
        "iso8859-4",
        "iso8859-5",
        "iso8859-6",
        "iso8859-7",
        "iso8859-8",
        "iso8859-9",
        "iso8859-10",
        "iso8859-11",
        "iso8859-13",
        "iso8859-14",
        "iso8859-15",
        "iso8859-16",
        "koi8-r",
        "koi8-u",
        "mac-roman",
        "mac-cyrillic",
        "tis-620",
        "cp874",
        "cp1250",
        "cp1251",
        "cp1252",
        "cp1253",
        "cp1254",
        "cp1255",
        "cp1256",
        "cp1257",
        "cp1258",
        "gbk",
        "gb2312",
        "gb18030",
        "big5",
        "big5hkscs",
        "euc_jp",
        "iso2022_jp",
        "shift_jis",
        "cp932",
        "euc_kr",
        "cp949",
    }
)


# The names the web reads as windows-1252, by Python's name for each.
LATIN = frozenset({"iso8859-1", "ascii", "cp1252"})


# A byte order mark, and the encoding it gives, which overrides the charset the
# Content-Type names (WHATWG Encoding Standard, "decode").
MARKS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


def text_of(body, headers):
    """A text response's bytes as text, decoded by its byte order mark, which is dropped,
    or by the charset its Content-Type names, or as UTF-8 when it names none or one outside
    CHARSETS. A latin-1 or ASCII name is read as windows-1252, as the browser reads it."""
    for mark, codec in MARKS:
        if body.startswith(mark):
            return body[len(mark) :].decode(codec, "replace")
    charset = ""
    for part in (headers.get("content-type") or "").split(";")[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "charset":
            charset = value.strip().strip("\"'")
    try:
        codec = codecs.lookup(charset).name if charset else "utf-8"
    except LookupError:
        codec = "utf-8"
    if codec in LATIN:
        codec = "cp1252"
    return body.decode(codec if codec in CHARSETS else "utf-8", "replace")


async def rendered(page):
    """The page's HTML, within PAGE_MAX_BYTES. The page says how large its HTML is, and one
    over the limit is refused unread. HTML from a page that would not say is measured here."""
    over = "the page is %s of HTML; this service reads pages up to " + megabytes(PAGE_MAX_BYTES)
    try:
        content = await within(page_html(page, PAGE_MAX_BYTES), "the page")
    except TooLarge as exc:
        raise FileProblem(over % megabytes(exc.size)) from None
    # A character is at most four bytes, so most pages are never encoded to be measured.
    size = len(content)
    if size <= PAGE_MAX_BYTES < size * 4:
        size = len(content.encode("utf-8", "replace"))
    if size > PAGE_MAX_BYTES:
        raise FileProblem(over % megabytes(size))
    return content


def is_raw(ctype):
    """A response passed through as text: JSON, plain text, Markdown, XML and feeds, not XHTML."""
    lowered = (ctype or "").lower()
    return "xhtml" not in lowered and any(
        t in lowered
        for t in (
            "application/json",
            "text/json",
            "text/plain",
            "text/markdown",
            "application/xml",
            "text/xml",
            "+xml",
            "+json",
        )
    )
