"""The secrets typed in this session, masked in every form a page can carry them. It is
the last step before text reaches the transcript. trim() masks before it cuts."""

from __future__ import annotations

import json
import re

from .state import _browser


def trim(text, max_chars, note):
    """text masked, then cut to max_chars. Masking first means a secret lying across the cut
    is masked whole; the cut then moves back to the start of a mask it would land inside."""
    text = masked(text)
    if len(text) <= max_chars:
        return text
    inside = text.find(MASK, max(max_chars - len(MASK) + 1, 0))
    cut = inside if 0 <= inside < max_chars else max_chars
    return f"{text[:cut]}\n\n[Trimmed to {cut} of {len(text)} characters. {note}]"


# How a secret can come back written another way. Each string is what one of the
# browser's percent-encoders leaves as it is, besides ASCII letters and digits.
# Firefox's own sets were read off the wire by the service's tests: a form field
# keeps * - . _ and sends a space as +; a query set by script encodes a space and
# " ' < > `; a fragment the same but '; a path also { } ^, with \ turned into /.
# The service masks the same forms; this second layer is never narrower.
PUNCT = "".join(c for c in map(chr, range(0x21, 0x7F)) if not c.isalnum())


def punct_but(encoded):
    return "".join(c for c in PUNCT if c not in encoded)


FIREFOX_PATH = punct_but('"<>`{}^')
URL_SAFE = (
    "-._~",  # RFC 3986's unreserved characters, as Python's quote(v, safe="") leaves them
    "!'()*-._~",  # encodeURIComponent, and the URL standard's component set
    "!#$&'()*+,-./:;=?@_~",  # encodeURI
    punct_but("\"<>`'"),  # Firefox: a query set by script
    punct_but('"<>`'),  # Firefox: a fragment set by script
    FIREFOX_PATH,  # Firefox: a path set by script
    punct_but('"#<>'),  # the URL standard: a query
    punct_but("\"#<>'"),  # the URL standard: the query of an http or https URL
    punct_but('"#<>?^`{}'),  # the URL standard: a path
    punct_but('"#<>?`{}'),  # the URL standard: a path, where a browser leaves ^ as it is
    punct_but('"#<>?^`{}/:;=@[\\]|'),  # the URL standard: a username or password
)
FORM_SAFE = "*-._"  # application/x-www-form-urlencoded: a form post, URLSearchParams


def pct(value, safe, plus=False):
    """value percent-encoded as UTF-8 in capitals, as a browser does, leaving ASCII letters,
    digits and safe as they are; with plus, a space is +."""
    out = []
    for c in value:
        if (c.isascii() and c.isalnum()) or c in safe:
            out.append(c)
        elif plus and c == " ":
            out.append("+")
        else:
            out.append("".join(f"%{b:02X}" for b in c.encode("utf-8", "surrogatepass")))
    return "".join(out)


def secret_forms(v):
    """Every form of v that masked() hides: as typed, as a URL or a form carries it in
    capital and lower-case hex, and each of those as the aria snapshot's YAML writes it,
    double-quoted with JSON's escapes, with each ' doubled inside a single-quoted key."""
    urls = {
        v,
        pct(v, FORM_SAFE, plus=True),  # a form field, GET or POST
        pct(v, FORM_SAFE),
        pct(v, "-._~", plus=True),  # Python's quote_plus
        pct(v.replace("\\", "/"), FIREFOX_PATH),  # Firefox turns \ into / in a path
    }
    urls |= {pct(v, safe) for safe in URL_SAFE}
    urls |= {re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), u) for u in urls}
    forms = set()
    for u in urls:
        for text in (u, json.dumps(u)[1:-1], json.dumps(u, ensure_ascii=False)[1:-1]):
            forms |= {text, text.replace("'", "''")}
    return {f for f in forms if f}


MASK = "[secret]"


def masked(text):
    """text with every secret typed in this conversation's session masked, in each of its forms.

    The service masks them too; this is the last step before the transcript. Every place a
    form stands is found first, and each run of places that overlap or touch becomes one
    mask, so two secrets that overlap leave no part of either. A mask already in the text
    counts as a place: a secret that reads as part of [secret] leaves it whole, and masking
    a text twice changes nothing.
    """
    forms = {MASK}
    for v in tuple(_browser.get("secrets") or ()):  # another call can add one
        forms |= secret_forms(v)
    while len(forms) > 1:
        spans = []
        for form in forms:
            at = text.find(form)
            while at != -1:
                spans.append((at, at + len(form)))
                at = text.find(form, at + 1)
        out, done, start, end = [], 0, -1, -1
        for a, b in sorted(spans):
            if a > end:  # a gap after the run so far, which ends here
                if end >= 0:
                    out += [text[done:start], MASK]
                    done = end
                start = a
            end = max(end, b)
        if end >= 0:
            out += [text[done:start], MASK]
            done = end
        once = "".join(out) + text[done:]
        if once == text:  # a mask can complete a form with the text beside it: go again
            break
        text = once
    return text
