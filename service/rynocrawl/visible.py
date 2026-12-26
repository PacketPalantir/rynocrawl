"""What the service reads of a rendered page: its HTML as the browser holds it
once the load is done, with what no reader can see marked.

A stylesheet hides text as well as an inline style does, and only the browser
knows what a stylesheet did. So the page is asked once, after the load: one
evaluate copies the document, reads each element's computed style and box from
the original, and writes a mark on the copy. The HTML returned is the copy's.
The page's own document is never written to, so a script on the page has
nothing to see and nothing to undo.

The marks, in the MARK attribute, as conversion.drop_unseen() reads them:

  never    no reader ever sees it: clipped to a pixel or less (clip, clip-path,
           or a box of at most 1 px each way that hides its overflow), or
           placed more than FAR px above or to the left of the page, where
           nothing scrolls. Dropped.
  text     the element's own text is set at a font-size of TINY px or less,
           which nobody reads. Its text is dropped and its children stay, since
           a child may set a size of its own.
  closed   hidden now, and a reader may open it: display none, visibility
           hidden, collapsed to nothing in one direction with its overflow
           hidden, faded to FAINT or less, drawn at SMALL of its size or less
           along an axis, or clipped by a polygon of no area. Kept, unless it
           trips an injection rule.

Faded is the element's opacity times its filter's opacity(), times the same of
each element above it below the body, since two elements at 0.3 show their text
at 0.09. Drawn at is the least scale its transform and its scale property give
along any axis, times the same of those above it: scale(0), scaleX(0) and a
rotation edge-on all draw nothing. A menu waits at scale(0), a fade starts at
opacity 0 and a reveal starts from an empty polygon, so each of these is closed
and stays unless it trips a rule.

html and body are never marked: anti-flicker snippets hide the body until
their scripts run. The marking does not go inside a never or closed element:
the element is judged whole.

An open shadow root's content replaces its host's children in the copy, with the
children its slots show in their slots, as the browser lays them out. It is
marked as the rest of the page is. A child that no slot shows is marked closed,
wherever its host is.

What this does not see: text pushed off the right or the bottom of the page,
which a reader can scroll to, text-indent, and text in the colour of its
background. Those arrive as page text and are scanned as page text. Text in a
closed shadow root, which no script can read, is missing.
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
# Without a mark or a shadow root the string is what Playwright's page.content()
# returns: the doctype, then the root element's outerHTML.
#
# MOST is the most bytes of HTML the service reads, or null. A page whose HTML is
# more as UTF-8 answers with a number, and its HTML stays in the page. The number is
# the size in UTF-8, or in UTF-16 units when those alone are over MOST.
UNSEEN_JS = r"""
([MARK, MOST]) => {
  const FAR = 3000;
  const TINY = 2;      // px of font-size
  const FAINT = 0.1;   // opacity
  const SMALL = 0.1;   // scale along an axis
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
  const zip = (a, b) => (a.length === b.length ? Array.from(a, (x, i) => [x, b[i]]) : []);

  // The token is one the page cannot guess, or it could write one itself and
  // have its noscript text land wherever it chose.
  const nonce = Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16)).join("");
  const raw = [];
  // Ready a copied tree: the marks the page wrote go, and each noscript's text
  // becomes a token.
  const readied = (tree, copy) => {
    for (const el of copy.querySelectorAll("[" + MARK + "]")) el.removeAttribute(MARK);
    for (const [live, twin] of zip(tree.querySelectorAll("noscript"), copy.querySelectorAll("noscript"))) {
      if (!copy.contains(twin)) continue;  // inside one already put back
      const token = "rynocrawl-" + nonce + "-" + raw.length + "-";
      raw.push([token, live.innerHTML]);
      twin.textContent = token;
    }
    return copy;
  };
  const copy = inert.importNode(root, true);

  // Put each open shadow root's content in the copy of its host. importNode
  // leaves it out. laid holds, for a host and for a slot that shows something,
  // the elements laid out inside it, each with its twin in the copy.
  const laid = new Map();
  const slotted = new Map();
  // Paired before readied() takes out the elements a script put in a noscript.
  const trees = [zip(root.querySelectorAll("*"), copy.querySelectorAll("*"))];
  readied(root, copy);
  while (trees.length) {
    const pairs = trees.pop();
    for (const [host, twin] of pairs) {
      const shadow = host.shadowRoot;
      if (!shadow) continue;
      const inside = inert.createDocumentFragment();
      for (const node of shadow.childNodes) inside.append(inert.importNode(node, true));
      laid.set(host, zip(shadow.children, inside.children));
      trees.push(zip(shadow.querySelectorAll("*"), inside.querySelectorAll("*")));
      readied(shadow, inside);
      const children = zip(host.childNodes, twin.childNodes);
      twin.replaceChildren();
      for (const [child, childTwin] of children) {
        if (child.assignedSlot) {
          slotted.set(child, childTwin);
        } else if (child.nodeType === 1) {
          childTwin.setAttribute(MARK, "closed");
          twin.append(childTwin);
        } else if (child.nodeType === 3 && /\S/.test(child.nodeValue)) {
          const unseen = inert.createElement("span");
          unseen.setAttribute(MARK, "closed");
          unseen.append(childTwin);
          twin.append(unseen);
        }
      }
      twin.prepend(inside);
    }
    for (const [slot, twin] of pairs) {
      if (slot.localName !== "slot") continue;
      const shown = slot.assignedNodes().filter((node) => slotted.has(node));
      if (!shown.length) continue;  // it shows its own content
      twin.replaceChildren(...shown.map((node) => slotted.get(node)));
      laid.set(slot, shown.filter((node) => node.nodeType === 1).map((node) => [node, slotted.get(node)]));
    }
  }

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

  // How much of an element shows through: its opacity and its filter's opacity().
  const alphaOf = (style) => {
    let alpha = parseFloat(style.opacity);
    if (!(alpha >= 0)) alpha = 1;
    for (const m of (style.filter || "").matchAll(/opacity\(\s*([\d.]+)(%?)\s*\)/g)) {
      alpha *= parseFloat(m[1]) / (m[2] ? 100 : 1);
    }
    return Math.min(alpha, 1);
  };

  // The least scale an element is drawn at along any axis, 1 at most: the
  // smaller singular value of its transform's matrix, and its scale property.
  const scaleOf = (style) => {
    let least = 1;
    const m = /^matrix(3d)?\(([^)]*)\)$/.exec(style.transform || "");
    if (m) {
      const v = m[2].split(",").map(parseFloat);
      const [a, b, c, d] = m[1] ? [v[0], v[1], v[4], v[5]] : v;
      const sum = a * a + b * b + c * c + d * d, det = a * d - b * c;
      const s = Math.sqrt(Math.max(sum - Math.sqrt(Math.max(sum * sum - 4 * det * det, 0)), 0) / 2);
      if (s < least) least = s;
    }
    if (/^[-\d.e\s]+$/.test(style.scale || "")) {
      const v = style.scale.trim().split(/\s+/).map((x) => Math.abs(parseFloat(x)));
      const s = Math.min(v[0], v.length > 1 ? v[1] : v[0]);
      if (s < least) least = s;
    }
    return least;
  };

  // True for a clip-path polygon that shows a square pixel or less. Its points
  // are read in px and in % of the element's box; any other is left unjudged.
  const emptyPolygon = (el, style) => {
    const m = /^polygon\(([^()]*)\)/.exec(style.clipPath || "");
    if (!m) return false;
    const points = m[1].split(",").map((p) => p.trim().split(/\s+/));
    if (points.length && points[0].length === 1) points.shift();  // nonzero or evenodd
    const box = el.getBoundingClientRect();
    const wide = el.offsetWidth >= 0 ? el.offsetWidth : box.width;
    const high = el.offsetHeight >= 0 ? el.offsetHeight : box.height;
    const len = (v, whole) => (/^-?[\d.]+%$/.test(v) ? parseFloat(v) * whole / 100 : v === "0" ? 0 : px(v));
    let area = 0;
    for (let i = 0; i < points.length; i++) {
      const p = points[i], q = points[(i + 1) % points.length];
      if (p.length !== 2 || q.length !== 2) return false;
      area += len(p[0], wide) * len(q[1], high) - len(q[0], wide) * len(p[1], high);
    }
    return Math.abs(area) / 2 <= 1;
  };

  // "never", or the marks an element that stays carries, or "". unreadable is
  // true for one too faint or drawn too small to read.
  const judge = (el, twin, style, hidesHere, unreadable) => {
    if (style.display === "none") return "closed";
    if (clipped(style)) return "never";
    const box = el.getBoundingClientRect();
    const fixed = style.position === "fixed";
    if (box.bottom + (fixed ? 0 : scrollY) < -FAR) return "never";
    if (!rtl && box.right + (fixed ? 0 : scrollX) < -FAR) return "never";
    const marks = [];
    let closed = hidesHere || unreadable || emptyPolygon(el, style);
    if (style.display !== "inline" && style.display !== "contents" && hasText(twin)) {
      const thin = box.width <= 1 && style.overflowX !== "visible";
      const flat = box.height <= 1 && style.overflowY !== "visible";
      if ((thin || flat) && box.width <= 1 && box.height <= 1) return "never";
      closed = closed || thin || flat;
    }
    if (closed) marks.push("closed");
    if (parseFloat(style.fontSize) <= TINY && ownText(el)) marks.push("text");
    return marks.join(" ");
  };

  // alpha and scale are what the elements above, below the body, leave of each.
  const stack = [[root, copy, false, 1, 1]];
  while (stack.length) {
    const [el, twin, hiddenAbove, alphaAbove, scaleAbove] = stack.pop();
    for (const [kid, kidTwin] of laid.get(el) || zip(el.children, twin.children)) {
      if (SKIP.has(kid.localName)) continue;
      const style = getComputedStyle(kid);
      const hidden = style.visibility === "hidden" || style.visibility === "collapse";
      let alpha = 1, scale = 1;
      if (el !== root) {
        alpha = alphaAbove * alphaOf(style);
        scale = scaleAbove * scaleOf(style);
        const marks = judge(kid, kidTwin, style, hidden && !hiddenAbove, alpha <= FAINT || scale <= SMALL);
        if (marks) kidTwin.setAttribute(MARK, marks);
        if (marks === "never" || marks.split(" ").includes("closed")) continue;
      }
      stack.push([kid, kidTwin, hidden, alpha, scale]);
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
    """The page's HTML is more than the caller reads. size is as the page counted it (UNSEEN_JS)."""

    def __init__(self, size):
        super().__init__("the page's HTML is %d bytes" % size)
        self.size = size


async def page_html(page, most=None):
    """The page's HTML as the browser holds it now, with what no reader sees marked.

    With most, a page whose HTML is more than most bytes raises TooLarge. The
    page measures its own HTML and answers with the size alone when it is over.
    Only a page that answers neither the marking nor SIZE_JS has its HTML read
    unmeasured, and the caller measures that.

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
    """The HTML without the marks: the page as the browser holds it after the load, with the
    content of its open shadow roots in their hosts."""
    return MARKED.sub("", html)
