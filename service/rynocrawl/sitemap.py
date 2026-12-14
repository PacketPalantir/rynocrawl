"""Reading a sitemap's URLs in time linear in its size, whatever the site sends.

A regular expression over a sitemap with unclosed <loc> tags runs in time that
grows with the square of its length: a hostile 1 MB sitemap stopped the
service for half an hour. This reads by find, stops at a limit, and reads no
more than FILE_MAX_BYTES. Run it in a thread: no one call in it runs long.
"""

from html import unescape

from .loading import FILE_MAX_BYTES

OPEN, CLOSE = b"<loc>", b"</loc>"
CDATA_OPEN, CDATA_CLOSE = "<![CDATA[", "]]>"
INDEX = b"<sitemapindex"


def value(raw):
    """A <loc>'s text: CDATA as it is, anything else with its entities decoded."""
    text = raw.decode("utf-8", "replace").strip()
    if text.startswith(CDATA_OPEN) and text.endswith(CDATA_CLOSE):
        return text[len(CDATA_OPEN) : -len(CDATA_CLOSE)].strip()
    return unescape(text)


def locs_in(data, folded, limit):
    found: list[str] = []
    at = 0
    while len(found) < limit:
        start = folded.find(OPEN, at)
        if start < 0:
            break
        end = folded.find(CLOSE, start + len(OPEN))
        if end < 0:
            break
        # The <loc> nearest the close is the one it closes; an unclosed one before it is skipped.
        start = folded.rfind(OPEN, start, end)
        found.append(value(data[start + len(OPEN) : end]))
        at = end + len(CLOSE)
    return found


def index_in(folded):
    at = folded.find(INDEX)
    while at >= 0:
        after = folded[at + len(INDEX) : at + len(INDEX) + 1]
        if after == b">" or after.isspace():
            return True
        at = folded.find(INDEX, at + 1)
    return False


def read(text, limit):
    """(whether text is a sitemap index, the text of its <loc> elements, at most limit).

    Tag names match in any case. The search runs on the UTF-8 bytes, which
    lower-case ASCII only and keep every offset, where str.lower() may not."""
    data = text.encode("utf-8", "replace")[:FILE_MAX_BYTES]
    folded = data.lower()
    return index_in(folded), locs_in(data, folded, limit)


def locs(text, limit):
    """The text of each <loc> element in text, at most limit, in order."""
    return read(text, limit)[1]
