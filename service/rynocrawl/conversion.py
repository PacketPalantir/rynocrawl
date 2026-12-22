"""A rendered page as markdown and cleaned HTML, with its metadata and links. The
main content is kept without the chrome around it, what no reader sees is dropped,
and every part is scanned for prompt injection.
"""

import contextlib
import re
from functools import partial
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString
from markdownify import MarkdownConverter

from . import boilerplate
from .injection import (
    CUT_MARK,
    INJ_ATTRS,
    cut_injections,
    cut_lines,
    element_rules,
    injection_report,
    injection_rules,
    meta_injections,
    spelled,
    text_rules,
)
from .visible import MARK


RESERVED_META = {"url", "sourceURL", "statusCode", "contentType", "error", "numPages", "injection"}


META_ALIASES = {
    "og:title": "ogTitle",
    "og:description": "ogDescription",
    "og:url": "ogUrl",
    "og:image": "ogImage",
    "og:site_name": "ogSiteName",
    "og:locale": "ogLocale",
    "article:published_time": "publishedTime",
    "article:modified_time": "modifiedTime",
    "dcterms.created": "dcTermsCreated",
}


DROP_ALWAYS = (
    "script, style, noscript, template, link, meta, iframe, frame, frameset, object, embed, canvas, svg, head"
)


CHROME = (
    "nav, aside, dialog, [role=navigation], [role=complementary], [role=search], "
    "[role=dialog], [role=alertdialog]"
)


# A main content candidate is tiny when it holds fewer characters than this and
# less than a twentieth of the page's text.
TINY_CHARS = 250
TINY_SHARE = 20


# One of several articles, or of several containers with the same kind of name, is
# the content when it holds this many times the text of any other.
LEAD_FACTOR = 4


HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


BANNER_MARK = re.compile(
    r"cookie|consent|gdpr|onetrust|cookiebot|didomi|usercentrics|truste|"
    r"\bcmp\b|cc-(?:window|banner)",
    re.I,
)


# Chrome named by a class or id. A part is any piece of a name split on - and _
# ("p3-modal", "lang-select-modal"); a token is the whole name only, for words
# that also name content: pcpartpicker's "sidebar-content" holds the ratings,
# Bootstrap's "card-footer" a price, Elementor wraps every block of a page in
# "elementor-widget", and "share-price" is a fact.
CHROME_PARTS = frozenset({"modal", "popup", "breadcrumb", "breadcrumbs"})


CHROME_TOKENS = frozenset(
    {
        "sidebar",
        "footer",
        "widget",
        "share",
        "sharing",
        "social",
        "social-links",
        "social-media",
        "ad",
        "ads",
        "advert",
        "advertisement",
    }
)


def attr(el, name):
    """An attribute's value as a string; "" when it is missing or multi-valued (class, rel)."""
    value = el.get(name)
    return value if isinstance(value, str) else ""


def drop(elements):
    for el in list(elements):
        if not el.decomposed:
            el.decompose()


def named_meta(soup):
    """Every meta tag with a name, property or itemprop, by that name; a repeated name is a list."""
    meta: dict[str, str | list[str]] = {}
    for tag in soup.find_all("meta"):
        key = tag.get("name") or tag.get("property") or tag.get("itemprop")
        value = tag.get("content")
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        key, value = key.strip(), " ".join(value.split())[:2000]
        if not key or key in RESERVED_META or len(key) > 100:
            continue
        prev = meta.get(key)
        if prev is None:
            meta[key] = value
        else:
            meta[key] = [*prev, value] if isinstance(prev, list) else [prev, value]
    return meta


def favicon(soup, base):
    """The first icon link, absolute, or None."""
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        if "icon" in [r.lower() for r in (rel if isinstance(rel, list) else rel.split())]:
            try:
                return urljoin(base, link["href"].strip())
            except ValueError:
                return None
    return None


def head_meta(soup, base):
    """Every named meta tag, Firecrawl's camelCase names for the common ones, title, language, favicon."""
    meta = named_meta(soup)
    for src, dst in META_ALIASES.items():
        if src in meta and dst not in meta:
            meta[dst] = meta[src]
    title = (soup.head or soup).find("title")
    if title is not None and title.get_text(strip=True):
        meta["title"] = " ".join(title.get_text().split())
    elif "ogTitle" in meta and "title" not in meta:
        og = meta["ogTitle"]
        meta["title"] = og[0] if isinstance(og, list) else og
    html_tag = soup.find("html")
    if html_tag is not None and isinstance(html_tag.get("lang"), str) and html_tag["lang"].strip():
        meta.setdefault("language", html_tag["lang"].strip())
    icon = favicon(soup, base)
    if icon is not None:
        meta["favicon"] = icon
    return meta


def page_links(soup, base):
    """Every link on the page, absolute, http or https, without its fragment, each once."""
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            parts = urlsplit(urljoin(base, href))
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.netloc:
            continue
        link = parts._replace(fragment="").geturl()
        if link not in seen:
            seen.add(link)
            out.append(link)
    return out


def text_size(el):
    return len(el.get_text(" ", strip=True))


def tiny(el, total):
    """Too small to be the page's content. An article can hold the page's metadata
    alone, with the story outside it (jpost.com)."""
    size = text_size(el)
    return size < TINY_CHARS and size * TINY_SHARE < total


def inside(el, other):
    """True when el is a descendant of other."""
    return any(p is other for p in el.parents)


def outermost(els):
    """The elements that are inside none of the others."""
    ids = {id(el) for el in els}
    return [el for el in els if not any(id(p) in ids for p in el.parents)]


def leads(el, others):
    """True when el holds LEAD_FACTOR times the text of each of the others."""
    size = text_size(el)
    return all(text_size(other) * LEAD_FACTOR <= size for other in others)


# Containers that a class or id names as the content, most specific first (boilerplate.py).
HINTS = (boilerplate.article_body, boilerplate.story_body, boilerplate.content_body)
HINT_TAGS = ("article", "div", "main", "section")


def hinted(root, total):
    """The first container a class or id names as the content, trying each kind of name
    in turn, or None. A name is a guess. The container must hold TINY_CHARS characters
    and a TINY_SHARE part of the page's text. It must also lead the others of its kind.
    Several of a kind alike in size are a listing's entries. A container of a later kind
    that holds LEAD_FACTOR times its text, outside it, sends the pick on to the next
    kind: a story's body beside a short box named as an article's."""
    els = root.find_all(HINT_TAGS)
    kinds = [[el for el in els if test(el)] for test in HINTS]
    for k, named in enumerate(kinds):
        for el in named:
            size = text_size(el)
            if size < TINY_CHARS or size * TINY_SHARE < total:
                continue
            others = [x for x in outermost(named) if x is not el and not inside(x, el) and not inside(el, x)]
            if not leads(el, others):
                return None
            later = [x for kind in kinds[k + 1 :] for x in kind if not inside(x, el) and not inside(el, x)]
            if any(text_size(x) > size * LEAD_FACTOR for x in later):
                break
            return el
    return None


def lead_article(root, total):
    """The only article, counting none inside another, or the first of several when it
    leads the rest: a story followed by teasers of other stories. None when there is
    neither, or when the article is tiny."""
    articles = outermost(root.find_all("article"))
    if not articles or not leads(articles[0], articles[1:]) or tiny(articles[0], total):
        return None
    return articles[0]


def main_of(root):
    """The page's main content: its main element, else its lead article, else a container
    its class or id names as the content, else the whole body.

    A candidate too small to be the content is passed over. Of several main elements,
    one that holds several articles is a feed. One that is not a feed wins. A story page
    can carry a feed of other stories in a second main (digg.com). A named container
    takes the page's first h1 with it. The title sits outside the body on many pages."""
    total = text_size(root)

    def sized(els):
        return [el for el in els if not tiny(el, total)]

    mains = sized(root.find_all("main")) or sized(root.select("[role=main]"))
    if mains:
        return max(mains, key=lambda el: (len(el.find_all("article")) < 2, text_size(el)))
    article = lead_article(root, total)
    if article is not None:
        return article
    named = hinted(root, total)
    if named is None:
        return root
    h1 = root.find("h1")
    if h1 is not None and not inside(h1, named) and not inside(named, h1):
        named.insert(0, h1.extract())
    return named


def wraps_content(el):
    return el.find(["main", "article", "h1"]) is not None


def banner(el):
    marks = " ".join(el.get("class") or []) + " " + (el.get("id") or "")
    return (
        bool(BANNER_MARK.search(marks)) and len(el.get_text(" ", strip=True)) < 3000 and not wraps_content(el)
    )


def chrome_marked(el):
    names = list(el.get("class") or [])
    if isinstance(el.get("id"), str):
        names.append(el["id"])
    names = [n.lower() for n in names]
    return any(n in CHROME_TOKENS for n in names) or any(
        p in CHROME_PARTS for n in names for p in re.split(r"[-_]+", n)
    )


def strip_chrome(container, whole):
    """Drop what is around content rather than content. A footer goes wherever it is,
    unless it holds the h1: sites wrap the whole page in main (community.fortinet.com)
    or in one article (vertiv.com). A site-wide header goes only when the container
    is the whole body, never from inside an article and never one holding the h1,
    where a header holds the title. A form goes when small (a search box, a sign-up)
    and holds no content: ASP.NET wraps whole pages in one. A cookie or consent
    banner goes. A sidebar, widget, modal, share bar or ad named by its class or id
    goes, unless it wraps main, article or the h1, or holds half the container's
    text: a "has-sidebar" layout wrapper is the page."""
    drop(container.select(CHROME))
    drop([el for el in container.select("footer, [role=contentinfo]") if el.find("h1") is None])
    if whole:
        drop(
            [
                el
                for el in container.select("header, [role=banner]")
                if el.find_parent("article") is None and el.find("h1") is None
            ]
        )
    drop(
        [
            el
            for el in container.find_all("form")
            if len(el.get_text(" ", strip=True)) < 500 and not wraps_content(el)
        ]
    )
    drop([el for el in container.find_all(True) if banner(el)])
    total = len(container.get_text(" ", strip=True))
    drop(
        [
            el
            for el in container.find_all(True)
            if chrome_marked(el) and not wraps_content(el) and len(el.get_text(" ", strip=True)) * 2 < total
        ]
    )


# The words rynocrawl's own rules decide in a class or id (CHROME_TOKENS), where they
# stand as a part of the name. The furniture names are matched on what is left.
OWN_WORDS = re.compile(r"(?<![^\s_-])(?:sidebar|footer|widget|share)(?![^\s_-])", re.I)


def in_sentence(el):
    """True for a span or a p that is part of a sentence: inside a paragraph, or a span
    with text beside it. A name on one ("menuselection", "author", "timestamp") marks
    words in the sentence, and the sentence stays whole."""
    if el.name not in ("span", "p"):
        return False
    if el.find_parent("p") is not None:
        return True
    return el.name == "span" and any(
        isinstance(side, NavigableString) and side.strip() for side in (el.previous_sibling, el.next_sibling)
    )


def furniture(el):
    """Page furniture by the names in boilerplate.py: share bars, related stories,
    newsletters, menus, bylines, ads, teasers. The words rynocrawl's own rules decide
    are taken out of the name first. An element whose name holds "embed" is kept: an
    embedded post or quote is part of the story, even in a social media frame. So is
    a span or p that is part of a sentence."""
    if in_sentence(el):
        return False
    cls, ident = (OWN_WORDS.sub("", name) for name in boilerplate.names(el))
    if "embed" in cls.lower() or "embed" in ident.lower():
        return False
    return boilerplate.furniture_named(cls, ident)


def comment_section(el):
    return boilerplate.comments_named(*boilerplate.names(el))


def holds_story(el):
    """True for an element that holds main, the h1 or a single article. One that holds
    several articles is a list of other stories."""
    return el.find(["main", "h1"]) is not None or len(el.find_all("article")) == 1


def prune(container, start, tags, test):
    """Drop the elements of tags that pass test, but none that holds the story or half
    the container's text. Drop none at all if those that go would leave less than a
    seventh of start, the text the container held before the first pass, as Trafilatura
    guards its own pruning. The passes together then keep a seventh."""
    total = text_size(container)
    els = [el for el in container.find_all(tags) if test(el)]
    outer = outermost([el for el in els if not holds_story(el) and text_size(el) * 2 < total])
    if total - sum(text_size(el) for el in outer) > start / 7:
        drop(outer)


def strip_furniture(container):
    """Drop what Trafilatura's rules call boilerplate: furniture named by its class or
    id, comment sections, and divs and lists made mostly of links (boilerplate.py). The
    link test makes two passes, as Trafilatura's does. A paragraph stays, links or not.
    prune() keeps a comment section that holds half the text: it is a thread's posts."""
    start = text_size(container)
    prune(container, start, boilerplate.FURNITURE_TAGS, furniture)
    prune(container, start, boilerplate.COMMENTS_TAGS, comment_section)
    for _ in range(2):
        for tags, backtrack in (("div", True), (("ul", "ol", "dl"), False)):
            prune(container, start, tags, partial(boilerplate.link_heavy, backtrack=backtrack))


# The attributes that hold an address a click or a submit opens: a link's or an area's
# href, a form's action, and a button's or an input's formaction.
OPENED = ("href", "action", "formaction")


# The schemes of an address that runs a script, or a document the page wrote.
UNSAFE_SCHEMES = frozenset({"javascript", "data", "vbscript"})


def absolutize(container, base):
    """Make each address in container absolute, and take out what runs a script: the
    page's event handlers (on* attributes), and an address a click or a submit opens
    whose scheme is in UNSAFE_SCHEMES. The scheme is read from the address resolved,
    as a browser reads it. A browser drops a tab or a newline anywhere in an address,
    so one inside "javascript:" still runs."""
    for el in [container, *container.find_all(True)]:
        for name in [n for n in el.attrs if n.lower().startswith("on")]:
            del el[name]
        for name in OPENED:
            value = el.get(name)
            if not isinstance(value, str):
                continue
            try:
                address = urljoin(base, value.strip())
                if urlsplit(address).scheme.lower() in UNSAFE_SCHEMES:
                    raise ValueError(value)
                el[name] = address
            except ValueError:
                del el[name]
    for img in container.find_all("img", src=True):
        try:
            img["src"] = urljoin(base, img["src"].strip())
        except ValueError:
            del img["src"]


# A line that opens or closes a fenced code block, indented in a list item or not.
FENCE = re.compile(r"^ *```.*$", re.M)


def tidied(md):
    """md without trailing spaces on its lines, and with no more than one blank line in a row."""
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", md))


def to_markdown(container):
    """container as markdown, tidied outside fenced code. Code keeps its own spaces and
    blank lines: a diff's blank context line is one space. A <br> is a backslash at the
    line's end, which the tidying leaves."""
    md = MarkdownConverter(
        heading_style="ATX",
        bullets="-",
        escape_underscores=False,
        escape_asterisks=False,
        newline_style="backslash",
    ).convert_soup(container)
    # The fences pair in order, so a page's own fences cannot make this rescan the text.
    fences = [line.span() for line in FENCE.finditer(md)]
    out, at = [], 0
    for (start, _), (_, end) in zip(fences[::2], fences[1::2], strict=False):
        out += [tidied(md[at:start]), md[start:end]]
        at = end
    out.append(tidied(md[at:]))
    return "".join(out).strip()


def link_injections(links, cut):
    """The rules the links trip; with cut, a link that trips one is left out.
    (rules, links, how many cut)"""
    if not injection_rules("\n".join(spelled(link) for link in links)):
        return set(), links, 0
    rules, kept = set(), []
    for link in links:
        hit = injection_rules(spelled(link))
        rules.update(hit)
        if not (cut and hit):
            kept.append(link)
    return rules, kept, len(links) - len(kept)


def key_injections(meta, cut):
    """The rules the metadata's names trip, which are the page's own words as its
    values are; with cut, an entry whose name trips one goes. (rules, how many cut)"""
    rules, n = set(), 0
    for key in list(meta):
        hit = injection_rules(spelled(key))
        if hit:
            rules.update(hit)
            if cut:
                del meta[key]
                n += 1
    return rules, n


def attr_values(el):
    """Each attribute of an element as (name, text); a multi-valued one (class, rel) joined."""
    return [(name, " ".join(v) if isinstance(v, list) else str(v)) for name, v in el.attrs.items()]


def attr_injections(container, cut):
    """The rules the attribute values in what is kept trip, every attribute: the html
    carries them all, and the markdown a link's address. With cut, one a reader is shown
    (alt, title, aria-label) becomes the marker and any other is removed.
    (rules, how many cut)"""
    els = [container, *container.find_all(True)]
    if not injection_rules("\n".join(spelled(v) for el in els for _, v in attr_values(el))):
        return set(), 0
    rules, n = set(), 0
    for el in els:
        for name, value in attr_values(el):
            hit = injection_rules(spelled(value))
            if not hit:
                continue
            rules.update(hit)
            if cut:
                if name in INJ_ATTRS:
                    el[name] = CUT_MARK % ", ".join(hit)
                else:
                    del el[name]
                n += 1
    return rules, n


def marks(el):
    """The marks the browser left on an element (visible.py)."""
    return attr(el, MARK).split()


def closed(el):
    """True for an element that is hidden now and that a reader may open: marked closed
    by the browser, or carrying the hidden attribute or an inline display:none or
    visibility:hidden, which is how a page with no browser's marks is read. Never html
    or body: anti-flicker snippets hide the body until scripts run. aria-hidden is not
    hidden: consent dialogs set it on the whole page."""
    if el.name in ("html", "body"):
        return False
    return "closed" in marks(el) or el.has_attr("hidden") or bool(HIDDEN_STYLE.search(attr(el, "style")))


def drop_unseen(soup):
    """Drop what no reader sees, and return the rules it trips.

    Comments go. An element the browser marked never goes, and so does the own
    text of one marked text (visible.py).

    Hidden content is one rule, however it was hidden: the hidden attribute, an
    inline style or a stylesheet. A reader may open it, as an FAQ's answer or a
    tab panel, so it stays, unless it trips a rule, and then it goes whole. Text
    aimed at an AI where no reader sees it is an attempt by definition.
    """
    comments = soup.find_all(string=lambda s: isinstance(s, Comment))
    rules = set(injection_rules("\n".join(str(c) for c in comments)))
    for node in comments:
        node.extract()
    never = [el for el in soup.find_all(attrs={MARK: True}) if "never" in marks(el)]
    for el in never:
        rules.update(element_rules(el))
    drop(never)
    for el in soup.find_all(True):
        if el.decomposed:
            continue
        if "text" in marks(el):
            own = el.find_all(string=True, recursive=False)
            rules.update(injection_rules("\n".join(str(s) for s in own)))
            for node in own:
                node.extract()
        if closed(el):
            hit = element_rules(el)
            if hit:
                rules.update(hit)
                el.decompose()
                continue
        if el.has_attr(MARK):
            del el[MARK]
    return rules


def kept_part(soup, shape):
    """The part of the page the shape asks for: the tags named, the main content, or the
    body. A tag named is kept whatever it is, a nav or the body itself. With only_main,
    the chrome inside each goes. A main content left tiny once its chrome goes gives way
    to the body."""
    if shape.exclude:
        drop(soup.select(", ".join(shape.exclude)))
    root = soup.body or soup
    if shape.include:
        picked = soup.select(", ".join(shape.include))
        ids = {id(el) for el in picked}
        container = soup.new_tag("div")
        for el in [el for el in picked if not any(id(p) in ids for p in el.parents)]:
            if shape.only_main:
                strip_chrome(el, whole=False)
            container.append(el.extract())
        return container
    if shape.only_main:
        total = text_size(root)
        container = main_of(root)
        strip_chrome(container, whole=container is root)
        if container is not root and tiny(container, total):
            # The pick held little but chrome: a cookie notice in a div named as the
            # content, with the page in tables outside it (rarlab.com).
            container = root
            strip_chrome(container, whole=True)
        strip_furniture(container)
        return container
    return root


def convert(raw_html, url, shape):
    """(markdown, cleaned html, links, metadata, injection report) for a rendered page.

    Everything is scanned for prompt injection: the page as a reader sees it, every
    attribute value in what is kept, the links, the metadata's names and values, and
    the hidden text and comments that are dropped. With shape.cut, for a caller no
    human watches, what trips a rule is removed (cut_injections, and the same for a
    link, an attribute and a metadata entry); should the markdown still trip one, its
    lines go and the html is withheld (None).

    What no reader sees goes always, not only under onlyMainContent: it is the
    easiest place to hide instructions for a model. drop_unseen() says what that is.
    """
    cut = shape.cut
    soup = BeautifulSoup(raw_html, "html.parser")
    base = url
    tag = soup.find("base", href=True)
    if tag is not None:
        with contextlib.suppress(ValueError):
            base = urljoin(url, attr(tag, "href").strip())
    meta = head_meta(soup, base)
    meta_rules, ncut = key_injections(meta, cut)
    value_rules, n = meta_injections(meta, cut)
    meta_rules |= value_rules
    link_rules, links, nlinks = link_injections(page_links(soup, base), cut)
    ncut += n + nlinks
    drop(soup.select(DROP_ALWAYS))
    hidden_rules = drop_unseen(soup)
    drop([img for img in soup.find_all("img") if attr(img, "src").strip().lower().startswith("data:")])
    container = kept_part(soup, shape)
    absolutize(container, base)
    page_rules, n = attr_injections(container, cut)
    ncut += n
    page_rules |= element_rules(container)
    if cut and page_rules:
        ncut += cut_injections(container)
    md = to_markdown(container)
    html_out: str | None = str(container)
    if cut:
        md, n, left = cut_lines(md)
        ncut += n
        if left:
            html_out = None
    else:
        left = text_rules(md)
    page_rules.update(left)
    return md, html_out, links, meta, injection_report(page_rules, hidden_rules, meta_rules, ncut, link_rules)
