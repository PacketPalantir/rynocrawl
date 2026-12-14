"""What the service reads of a rendered page: its HTML as the browser holds it
once the load is done, with what no reader can see marked.

A stylesheet hides text as well as an inline style does, and only the browser
knows what a stylesheet did. So the page is asked once, after the load: one
evaluate copies the document, reads each element's computed style and box from
the original, and writes a mark on the copy. The HTML returned is the copy's.
The page's own document is never written to, so a script on the page has
nothing to see and nothing to undo.

The marks, in the MARK attribute, as document.convert() reads them:

  never    no reader ever sees it: clipped to a pixel or less (clip, clip-path,
           or a box of at most 1 px each way that hides its overflow), or
           placed more than FAR px above or to the left of the page, where
           nothing scrolls. Dropped.
  text     the element's own text is set at font-size 0. Its text is dropped
           and its children stay, since a child may set a size of its own.
  closed   hidden now, and a reader may open it: display none, visibility
           hidden, opacity 0, or collapsed to nothing in one direction with its
           overflow hidden. Kept, unless it trips an injection rule.

html and body are never marked: anti-flicker snippets hide the body until
their scripts run. Nothing inside a never or closed element is marked; the
element is judged whole.

What this does not see: text pushed off the right or the bottom of the page,
which a reader can scroll to, text-indent, and text in the colour of its
background. Those arrive as page text and are scanned as page text.
"""

import contextlib
import re

from .base import log


MARK = "data-rynocrawl-unseen"


MARKED = re.compile(r' %s="[a-z ]*"' % MARK)


# The copy is made in a document of its own, which has no window: nothing in it
# loads or runs, so no image is requested twice and no custom element's
# constructor or attribute callback, which are the page's code, is called on
# the copy. The one thing such a document serializes differently is the text of
# a noscript element, which it escapes; each is put back as the page's own.
#
# Without a mark the string is what Playwright's page.content() returns: the
# doctype, then the root element's outerHTML.
#
# MOST is the most bytes of HTML the service reads, or null. A page whose HTML is
# more as UTF-8 answers with that size, a number, and its HTML stays in the page.
UNSEEN_JS = r"""
([MARK, MOST]) => {
  const FAR = 3000;
  const SKIP = new Set([
    "script", "style", "noscript", "template", "link", "meta", "iframe", "frame", "frameset",
    "object", "embed", "canvas", "svg", "head", "title", "base",
  ]);
  const root = document.documentElement;
  const doctype = document.doctype ? new XMLSerializer().serializeToString(document.doctype) : "";
  if (!root) return doctype;
  // An HTML document serializes as HTML and any other as XML, so the copy's
  // document is of the page's kind.
  const inert = document.contentType === "text/html"
    ? document.implementation.createHTMLDocument("")
    : document.implementation.createDocument(null, null, null);
  const copy = inert.importNode(root, true);
  for (const el of copy.querySelectorAll("[" + MARK + "]")) el.removeAttribute(MARK);

  const rtl = getComputedStyle(root).direction === "rtl"
    || (document.body !== null && getComputedStyle(document.body).direction === "rtl");
  const scrollX = window.scrollX, scrollY = window.scrollY;
  const px = (v) => (/^-?[\d.]+px$/.test(v) ? parseFloat(v) : NaN);
  const hasText = (el) => /\S/.test(el.textContent || "");
  const ownText = (el) => {
    for (const n of el.childNodes) if (n.nodeType === 3 && /\S/.test(n.nodeValue)) return true;
    return false;
  };

  const clipped = (style) => {
    if (style.position === "absolute" || style.position === "fixed") {
      const m = /^rect\(([^)]*)\)$/.exec(style.clip || "");
      if (m) {
        const [top, right, bottom, left] = m[1].split(/[\s,]+/).filter(Boolean).map(px);
        if (right - left <= 1 || bottom - top <= 1) return true;
      }
    }
    const path = style.clipPath || "";
    if (/^(circle|ellipse)\(\s*0(px|%)?[\s)]/.test(path)) return true;
    const inset = /^inset\(([^)]*)\)/.exec(path);
    if (inset) {
      const v = inset[1].split(/\sround\s/)[0].trim().split(/\s+/);
      if (v.length && v.every((x) => /^[\d.]+%$/.test(x))) {
        const n = v.map(parseFloat);
        const top = n[0], right = n.length > 1 ? n[1] : top;
        const bottom = n.length > 2 ? n[2] : top, left = n.length > 3 ? n[3] : right;
        if (top + bottom >= 100 || left + right >= 100) return true;
      }
    }
    return false;
  };

  // "never", or the marks an element that stays carries, or "".
  const judge = (el, style, hidesHere) => {
    if (style.display === "none") return "closed";
    if (clipped(style)) return "never";
    const box = el.getBoundingClientRect();
    const fixed = style.position === "fixed";
    if (box.bottom + (fixed ? 0 : scrollY) < -FAR) return "never";
    if (!rtl && box.right + (fixed ? 0 : scrollX) < -FAR) return "never";
    const marks = [];
    let closed = hidesHere || parseFloat(style.opacity) === 0;
    if (style.display !== "inline" && style.display !== "contents" && hasText(el)) {
      const thin = box.width <= 1 && style.overflowX !== "visible";
      const flat = box.height <= 1 && style.overflowY !== "visible";
      if ((thin || flat) && box.width <= 1 && box.height <= 1) return "never";
      closed = closed || thin || flat;
    }
    if (closed) marks.push("closed");
    if (parseFloat(style.fontSize) === 0 && ownText(el)) marks.push("text");
    return marks.join(" ");
  };

  const stack = [[root, copy, false]];
  while (stack.length) {
    const [el, twin, hiddenAbove] = stack.pop();
    const kids = el.children, twins = twin.children;
    if (kids.length !== twins.length) continue;
    for (let i = 0; i < kids.length; i++) {
      const kid = kids[i];
      if (SKIP.has(kid.localName)) continue;
      const style = getComputedStyle(kid);
      const hidden = style.visibility === "hidden" || style.visibility === "collapse";
      if (el !== root) {
        const marks = judge(kid, style, hidden && !hiddenAbove);
        if (marks) twins[i].setAttribute(MARK, marks);
        if (marks === "never" || marks.split(" ").includes("closed")) continue;
      }
      stack.push([kid, twins[i], hidden]);
    }
  }

  // The token is one the page cannot guess, or it could write one itself and
  // have its noscript text land wherever it chose.
  const nonce = Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16)).join("");
  const raw = [];
  const live = Array.from(root.getElementsByTagName("noscript"));
  const twins = Array.from(copy.getElementsByTagName("noscript"));
  if (live.length === twins.length) {
    for (let i = 0; i < live.length; i++) {
      if (!copy.contains(twins[i])) continue;  // inside one already put back
      const token = "rynocrawl-" + nonce + "-" + raw.length + "-";
      raw.push([token, live[i].innerHTML]);
      twins[i].textContent = token;
    }
  }
  let html = copy.outerHTML;
  for (const [token, text] of raw) html = html.split(token).join(text);
  html = doctype + html;
  if (MOST !== null) {
    // A UTF-16 unit is one byte of UTF-8, two from U+0080, and three from U+0800.
    // Half a surrogate pair is two: the pair is four.
    let size = html.length;
    if (size <= MOST) {
      for (let i = 0; i < html.length; i++) {
        const c = html.charCodeAt(i);
        if (c > 0x7f) size += c > 0x7ff && (c < 0xd800 || c > 0xdfff) ? 2 : 1;
      }
    }
    if (size > MOST) return size;
  }
  return html;
}
"""


# The size of the page's HTML as the browser gives it unmarked, counted in the
# page as UNSEEN_JS counts it.
SIZE_JS = r"""
() => {
  const root = document.documentElement;
  if (!root) return 0;
  const html = root.outerHTML;
  let size = html.length;
  for (let i = 0; i < html.length; i++) {
    const c = html.charCodeAt(i);
    if (c > 0x7f) size += c > 0x7ff && (c < 0xd800 || c > 0xdfff) ? 2 : 1;
  }
  return size;
}
"""


class TooLarge(Exception):
    """The page's HTML is more than the caller reads. size is its bytes as the page counted them."""

    def __init__(self, size):
        super().__init__("the page's HTML is %d bytes" % size)
        self.size = size


async def page_html(page, most=None):
    """The page's HTML as the browser holds it now, with what no reader sees marked.

    With most, a page whose HTML is more than most bytes raises TooLarge. The
    page measures its own HTML and answers with the size alone, so HTML over
    the limit never crosses into this process.

    Should the page not answer the marking, the HTML comes unmarked, as the
    browser gives it, and the log says so: the page is still read and scanned.
    """
    try:
        got = await page.evaluate(UNSEEN_JS.strip(), [MARK, most])
    except Exception as exc:  # a page mid-navigation, or one with no document to copy
        log.warning("visible: the page was not marked (%s)", type(exc).__name__)
        got = None
    if got is None:
        if most is not None:
            size = None
            # The unmarked HTML is measured in the page too, when the page will answer.
            with contextlib.suppress(Exception):
                size = await page.evaluate(SIZE_JS.strip())
            if isinstance(size, (int, float)) and size > most:
                raise TooLarge(int(size))
        return await page.content()
    if not isinstance(got, str):
        raise TooLarge(int(got))
    return got


def unmarked(html):
    """The HTML without the marks: the page as the site sent it."""
    return MARKED.sub("", html)
