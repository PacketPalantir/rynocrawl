"""A rendered page as markdown and cleaned HTML, with its metadata and links. The
main content is kept without the chrome around it, and what no reader sees is
dropped. What is kept, the links, the metadata and the hidden text are scanned for
prompt injection.
"""

import contextlib
import re
import unicodedata
from functools import partial
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString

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
from .markdown import HEADINGS, to_markdown
from .urls import EDGES, REMOVED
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
    "nav, dialog, [role=navigation], [role=complementary], [role=search], [role=dialog], [role=alertdialog]"
)


# A main content candidate is tiny when it holds fewer characters than this and
# less than a twentieth of the page's text.
TINY_CHARS = 250
TINY_SHARE = 20


# The first of several articles, or any of several containers with the same kind of
# name, is the content when it holds this many times the text of any other.
LEAD_FACTOR = 4


HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


# A class or id of a product that shows consent banners. "cmp-" alone also starts the class
# of every Adobe Experience Manager component.
BANNER_MARK = re.compile(
    r"onetrust|cookiebot|didomi|usercentrics|truste(?!e|d)|cookieconsent|cc-(?:window|banner)|"
    r"\bcmp-?(?:banner|modal|popup|overlay|dialog|wrapper)",
    re.I,
)


# These words also name a policy's own sections and a recipe's ingredients. A block they
# name is a banner when its name also says it is a notice, or when it holds a button.
CONSENT_MARK = re.compile(r"cookie|consent|gdpr", re.I)
NOTICE_MARK = re.compile(
    r"banner|bar\b|notice|notif|popup|modal|overlay|dialog|message|warning|alert|law|compliance|"
    r"disclaimer|toast|prompt",
    re.I,
)


# furniture() keeps a headed block with more text than this outside its heading and links.
# An author's biography and a sign-up box hold less. chrome_marked(), banner() and
# comment_section() do not read this limit: a block named "widget" goes at any length.
SECTION_CHARS = 300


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
    """The meta tags with a name, property or itemprop, by that name; a repeated name is a list.
    A name in RESERVED_META or over 100 characters is left out."""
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
    """named_meta(), Firecrawl's camelCase names for the common ones, title, language, favicon."""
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
    """The page's a elements' links, absolute, http or https, without the fragment, each once."""
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            parts = urlsplit(resolved(base, href))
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


def slug(text):
    """text's letters and digits alone, unaccented and in lower case, so a heading compares
    equal to the id a generator made of it."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if c.isalnum()).casefold()


def opening_heading(el):
    """The heading el starts with, or None when other text comes first."""
    for d in el.descendants:
        if d.name in HEADINGS:
            return d
        if isinstance(d, NavigableString) and d.strip():
            return None
    return None


def headed_text(el):
    """(the heading el opens with, the characters of el outside it and outside links and
    buttons), or None when el opens with no heading or holds more text in its links."""
    heading = opening_heading(el)
    if heading is None:
        return None
    title = boilerplate.trimmed(heading)
    # A link inside the heading is part of the title.
    linked, in_title = (
        sum(len(boilerplate.trimmed(a)) for a in part.find_all(["a", "button"])) for part in (el, heading)
    )
    linked -= in_title
    prose = text_size(el) - len(title) - linked
    return (title, prose) if prose >= linked else None


def titled(el, names):
    """Whether each of names, classes or the id of el, is the title of the section el holds.
    Sphinx, pandoc and others give a section its heading's slug as an id, and a heading can
    be any subject: "Comments", "Menus", "Related modules"."""
    found = headed_text(el)
    if found is None:
        return False
    # A section number is not in the slug. A slug used twice on a page ends in a number.
    title = slug(found[0].lstrip("0123456789. "))
    slugs = [slug(re.sub(r"-\d+$", "", name)) for name in names]
    return all(s and title.startswith(s) for s in slugs)


def wraps_content(el):
    return el.find(["main", "article", "h1"]) is not None


def names_that(el, test):
    """The classes of el, and its id, that pass test(name, whether it is the id)."""
    named = [n for n in el.get("class") or [] if test(n, False)]
    if attr(el, "id") and test(attr(el, "id"), True):
        named.append(attr(el, "id"))
    return named


BUTTON = (
    'button, [role=button], input[type=button], input[type=submit], a[href="#"], a[href=""], '
    'a[href^="javascript:" i]'
)


def banner(el):
    """Whether el is a cookie or consent banner."""
    marks = " ".join(el.get("class") or []) + " " + attr(el, "id")
    product = bool(BANNER_MARK.search(marks))
    if not product and not CONSENT_MARK.search(marks):
        return False
    if el.name in HEADINGS or text_size(el) >= 3000 or wraps_content(el):
        return False
    if product:
        return True
    named = names_that(el, lambda name, _: CONSENT_MARK.search(name))
    return bool(NOTICE_MARK.search(marks) or el.select_one(BUTTON)) and not titled(el, named)


def chrome_name(name, _is_id):
    name = name.lower()
    return name in CHROME_TOKENS or not CHROME_PARTS.isdisjoint(re.split(r"[-_]+", name))


def chrome_marked(el):
    named = names_that(el, chrome_name)
    # A heading's id is its own slug.
    return bool(named) and el.name not in HEADINGS and not titled(el, named)


def sidebar(el, in_text):
    """Whether an aside is a sidebar: by its place, unless in_text or an article holds it, by
    its names, or by its links. Any other is part of the text. Starlight writes a caution
    as an aside, and Sphinx a footnote."""
    return bool(
        not (in_text or el.find_parent("article"))
        or names_that(el, chrome_name)
        or names_that(el, furniture_name)
        or boilerplate.comment_names(el)
        or 2 * sum(len(boilerplate.trimmed(a)) for a in el.find_all("a")) > text_size(el)
    )


def strip_chrome(container, whole):
    """Drop what is around content rather than content. A footer goes wherever it is,
    unless it holds the h1: sites wrap the whole page in main (community.fortinet.com)
    or in one article (vertiv.com). A site-wide header goes only when the container
    is the whole body, never from inside an article and never one holding the h1,
    where a header holds the title. An aside goes when it is a sidebar. A form goes when
    small (a search box, a sign-up) and holds no content: ASP.NET wraps whole pages in
    one. A cookie or consent banner goes. A sidebar, widget, modal, share bar or ad named
    by its class or id goes, unless it wraps main, article or the h1, holds half the
    container's text, or is a section titled that: a "has-sidebar" layout wrapper is the
    page."""
    drop(container.select(CHROME))
    # In main content that has an article, an aside outside it is a sidebar.
    in_text = container.name != "body" and not whole and container.find("article") is None
    drop([el for el in container.find_all("aside") if sidebar(el, in_text)])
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


# Four of the words in CHROME_TOKENS, where they stand as a part of a name.
# furniture_name() takes them out first, so "sidebar-content" is no furniture. The others,
# such as "social" and "ad", stay and match as furniture words.
OWN_WORDS = re.compile(r"(?<![^\s_-])(?:sidebar|footer|widget|share)(?![^\s_-])", re.I)


def in_sentence(el):
    """True for a span or a p that is part of a sentence: inside a paragraph, or a span
    with text beside it. A name on one ("author", "timestamp") marks
    words in the sentence, and the sentence stays whole."""
    if el.name not in ("span", "p"):
        return False
    if el.find_parent("p") is not None:
        return True
    return el.name == "span" and any(
        isinstance(side, NavigableString) and side.strip() for side in (el.previous_sibling, el.next_sibling)
    )


def furniture_name(name, is_id):
    return boilerplate.furniture_named(OWN_WORDS.sub("", name), is_id)


def furniture(el):
    """Page furniture by the names in boilerplate.py: share bars, related stories,
    newsletters, menus, bylines, ads, teasers. The words rynocrawl's own rules decide
    are taken out of the name first. An element whose name holds "embed" is kept: an
    embedded post or quote is part of the story, even in a social media frame. So is
    a span or p that is part of a sentence, and an element that holds code: Prism wraps
    each block in a "code-toolbar"."""
    if in_sentence(el) or any("embed" in name.lower() for name in boilerplate.names(el)):
        return False
    named = names_that(el, furniture_name)
    if not named or el.find("pre") is not None:
        return False
    found = headed_text(el)
    return found is None or (found[1] <= SECTION_CHARS and not titled(el, named))


# What holds one reader's comment. A highlighter names a span of code "comment".
POST_TAGS = (*boilerplate.COMMENTS_TAGS, "li", "article")


def comment_section(el):
    named = boilerplate.comment_names(el)
    if not named:
        return False
    # Under a heading "Comments", readers' comments are elements named the same way. A
    # documentation section about comments holds none.
    return not titled(el, named) or any(boilerplate.comment_names(d) for d in el.find_all(POST_TAGS))


def holds_story(el):
    """True for an element that holds main, the h1 or a single article. One that holds
    several articles is a list of other stories."""
    return el.find(["main", "h1"]) is not None or len(el.find_all("article")) == 1


def prune(container, start, tags, test, thread=False):
    """Drop the elements of tags that pass test, but none that holds the story or half
    the container's text. Drop none at all if those that go would leave less than a
    seventh of start, the text the container held before the first pass, as Trafilatura
    guards its own pruning. The passes together then keep a seventh. With thread, drop
    none either if they hold half the text of a page that has no story: a page of posts,
    each in an element of its own."""
    total = text_size(container)
    els = [el for el in container.find_all(tags) if test(el)]
    outer = outermost([el for el in els if not holds_story(el) and text_size(el) * 2 < total])
    going = sum(text_size(el) for el in outer)
    if total - going > start / 7 and not (thread and going * 2 >= total and not holds_story(container)):
        drop(outer)


def linked_furniture(el, backtrack):
    """A div or list made of links, other than the line of author and date that stands
    above a post in a thread of comments."""
    if not boilerplate.link_heavy(el, backtrack):
        return False
    after = el.find_next_sibling(lambda s: s.name != "br")
    return after is None or not comment_section(after)


def strip_furniture(container):
    """Drop what Trafilatura's rules call boilerplate: furniture named by its class or
    id, comment sections, and divs and lists made mostly of links (boilerplate.py). The
    link test makes two passes, as Trafilatura's does. A paragraph stays, links or not."""
    start = text_size(container)
    prune(container, start, boilerplate.FURNITURE_TAGS, furniture)
    prune(container, start, boilerplate.COMMENTS_TAGS, comment_section, thread=True)
    for _ in range(2):
        for tags, backtrack in (("div", True), (("ul", "ol", "dl"), False)):
            prune(container, start, tags, partial(linked_furniture, backtrack=backtrack))


# The attributes whose address absolutize() resolves: a link's or an area's href, a form's
# action, a button's or an input's formaction, and an image's or a video's src and poster.
# The markdown turns a video's src into a link.
ADDRESSES = ("href", "action", "formaction", "src", "poster")


# The schemes of an address that runs a script, or a document the page wrote.
UNSAFE_SCHEMES = frozenset({"javascript", "data", "vbscript"})


# Characters a browser percent-encodes in an address. A space also ends the address of a
# markdown link.
ENCODED = re.compile(r"[\x00-\x20\"<>`]")


def resolved(base, value):
    """An address on the page as the browser reads it: without the control characters and
    spaces at its ends or the tabs and newlines in it, absolute, and with ENCODED
    percent-encoded. ValueError when it cannot be read."""
    return ENCODED.sub(lambda c: "%%%02X" % ord(c[0]), urljoin(base, value.strip(EDGES).translate(REMOVED)))


def base_of(soup, url):
    """The address the page's links are relative to: its first base element's, or url. A
    base inside a noscript or a template is not in the browser's document."""
    dead: dict[int, bool] = {}
    for tag in soup.find_all("base", href=True):
        above = tag.parent
        if id(above) not in dead:
            dead[id(above)] = any(p.name in ("noscript", "template") for p in tag.parents)
        if not dead[id(above)]:
            with contextlib.suppress(ValueError):
                return resolved(url, attr(tag, "href"))
            break
    return url


# Where a lazy-loading script keeps an image's address while src holds a placeholder.
LAZY = ("data-src", "data-original", "data-lazy-src", "data-srcset", "srcset")


def load_lazy(soup):
    """Give each image whose src is a data: URL, or missing, the address it is to load. An
    image with a data: URL and no other address is dropped: the URL is the image's bytes."""
    for img in soup.find_all("img"):
        if attr(img, "src").strip()[:5].lower() not in ("", "data:"):
            continue
        # A srcset lists addresses, each with a size after a space.
        found = [v.split(None, 1)[0].rstrip(",") for v in (attr(img, name) for name in LAZY) if v.strip()]
        found = [v for v in found if v[:5].lower() != "data:"]
        if found:
            img["src"] = found[0]
        elif attr(img, "src").strip():
            img.decompose()


def absolutize(container, base):
    """Make each address in container's ADDRESSES absolute, and take out what runs a script:
    the page's event handlers (on* attributes), and an address whose scheme is in
    UNSAFE_SCHEMES. A srcset, a cite and a data-* attribute stay as the page wrote them.
    The scheme is read from the address resolved: a tab or a newline inside "javascript:"
    does not stop a browser from running it."""
    for el in [container, *container.find_all(True)]:
        for name in [n for n in el.attrs if n.lower().startswith("on")]:
            del el[name]
        for name in ADDRESSES:
            value = el.get(name)
            if not isinstance(value, str):
                continue
            try:
                address = resolved(base, value)
                if urlsplit(address).scheme.lower() in UNSAFE_SCHEMES:
                    raise ValueError(value)
                el[name] = address
            except ValueError:
                del el[name]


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
    rules = set(text_rules("\n".join(str(c) for c in comments)))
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
            rules.update(text_rules("\n".join(str(s) for s in own)))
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
    body. A tag named is kept, a nav or the body included, unless convert() has already
    dropped it (DROP_ALWAYS) or drop_unseen() has. With only_main,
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

    These are scanned for prompt injection: the part of the page that is kept, with every
    attribute value in it, the links, the metadata's names and values, and the hidden
    text and comments drop_unseen() drops. The elements in DROP_ALWAYS, those
    shape.exclude names, and the chrome and furniture are dropped unscanned, so a clean
    report says nothing of them. With shape.cut, for a caller no
    human watches, what trips a rule is removed (cut_injections, and the same for a
    link, an attribute and a metadata entry); should the markdown still trip one, its
    lines go and the html is withheld (None).

    What no reader sees goes always, not only under onlyMainContent: it is the
    easiest place to hide instructions for a model. drop_unseen() says what that is.
    """
    cut = shape.cut
    soup = BeautifulSoup(raw_html, "html.parser")
    base = base_of(soup, url)
    meta = head_meta(soup, base)
    meta_rules, ncut = key_injections(meta, cut)
    value_rules, n = meta_injections(meta, cut)
    meta_rules |= value_rules
    link_rules, links, nlinks = link_injections(page_links(soup, base), cut)
    ncut += n + nlinks
    drop(soup.select(DROP_ALWAYS))
    hidden_rules = drop_unseen(soup)
    load_lazy(soup)
    container = kept_part(soup, shape)
    absolutize(container, base)
    page_rules, n = attr_injections(container, cut)
    ncut += n
    page_rules |= element_rules(container)
    if cut and page_rules:
        ncut += cut_injections(container)
    html_out: str | None = str(container)
    md = to_markdown(container)
    if cut:
        md, n, left = cut_lines(md)
        ncut += n
        if left:
            html_out = None
    else:
        left = text_rules(md)
    page_rules.update(left)
    return md, html_out, links, meta, injection_report(page_rules, hidden_rules, meta_rules, ncut, link_rules)
