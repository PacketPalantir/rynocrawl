"""Reading a sitemap's URLs in time linear in its size, whatever the site sends.

A regular expression over a sitemap with unclosed <loc> tags runs in time that
grows with the square of its length: a hostile 1 MB sitemap stopped the
service for half an hour. This reads by find, stops at a limit, and reads no
more than FILE_MAX_BYTES. Run it in a thread: no one call in it runs long.

A sitemap may write its namespace with a prefix, <sm:urlset> and <sm:loc>, as
ElementTree does with ns0:. The root element's prefix is the sitemap's, and a
<loc> under it is read as a bare one is. A <loc> under another prefix belongs
to another namespace, such as an image sitemap's <image:loc>, and is left out.
"""

import re
from html import unescape

from .reading import FILE_MAX_BYTES

OPEN, CLOSE = b"<loc>", b"</loc>"
CDATA_OPEN, CDATA_CLOSE = "<![CDATA[", "]]>"

# The root element's start tag, by its prefix and name, searched on the folded
# bytes. Each try is bounded by the prefix's 64 characters, so the search is
# linear in the file's size.
ROOT = re.compile(rb"<(?:([a-z_][a-z0-9_.-]{0,63}):)?(urlset|sitemapindex)[\s>]")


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


def read(text, limit):
    """(whether text is a sitemap index, the text of its <loc> elements, at most limit).

    Tag names match in any case. The search runs on the UTF-8 bytes, which
    lower-case ASCII only and keep every offset, where str.lower() may not. The
    root element, the first <urlset> or <sitemapindex>, says whether it is an
    index, and its prefix's <loc> tags are made bare before the search."""
    data = text.encode("utf-8", "replace")[:FILE_MAX_BYTES]
    root = ROOT.search(data.lower())
    if root is not None and root[1]:
        # IGNORECASE on bytes folds ASCII alone, as bytes.lower() does.
        data = re.sub(rb"<(/?)" + re.escape(root[1]) + rb":loc>", rb"<\1loc>", data, flags=re.IGNORECASE)
    folded = data.lower()
    return root is not None and root[2] == b"sitemapindex", locs_in(data, folded, limit)


def locs(text, limit):
    """The text of each <loc> element in text, at most limit, in order."""
    return read(text, limit)[1]
