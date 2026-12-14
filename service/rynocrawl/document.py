"""Turning a load into Firecrawl's document: metadata, links, the main content as
markdown, and a PDF's text.
"""

import asyncio
import contextlib
import io
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import pypdf
from bs4 import BeautifulSoup, Comment
from markdownify import MarkdownConverter

from .base import first_line
from .loading import FileProblem, REASONS, is_raw
from .injection import (
    cut_injections,
    cut_lines,
    element_rules,
    flag_text,
    injection_note,
    injection_report,
    injection_rules,
    meta_injections,
)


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


@dataclass(frozen=True)
class Shape:
    """What a document holds: the formats asked for, and what of the page goes into them.

    only_main keeps the main content (main_of, strip_chrome); include and exclude
    are CSS selectors; cut is for a caller no human watches (convert()).
    """

    formats: tuple[str, ...] = ("markdown",)
    only_main: bool = True
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    cut: bool = False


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


def main_of(root):
    """The page's main content: its main element, else its only article, else the whole body."""
    mains = root.find_all("main") or root.select("[role=main]")
    if mains:
        return max(mains, key=lambda el: len(el.get_text(" ", strip=True)))
    articles = root.find_all("article")
    return articles[0] if len(articles) == 1 else root


def wraps_content(el):
    return el.find(["main", "article", "h1"]) is not None


def tab_panel(el):
    return (el.get("role") or "").strip().lower() == "tabpanel"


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


def absolutize(container, base):
    for a in container.find_all("a", href=True):
        href = a["href"].strip()
        try:
            if href.lower().startswith(("javascript:", "data:", "vbscript:")):
                raise ValueError(href)
            a["href"] = urljoin(base, href)
        except ValueError:
            del a["href"]
    for img in container.find_all("img", src=True):
        try:
            img["src"] = urljoin(base, img["src"].strip())
        except ValueError:
            del img["src"]


def to_markdown(container):
    md = MarkdownConverter(
        heading_style="ATX", bullets="-", escape_underscores=False, escape_asterisks=False
    ).convert_soup(container)
    md = re.sub(r"[ \t]+\n", "\n", md)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def convert(raw_html, url, shape):
    """(markdown, cleaned html, links, metadata, injection report) for a rendered page.

    Everything is scanned for prompt injection: the page as a reader sees it, its
    metadata, and the hidden text and comments that are dropped, where text aimed at
    an AI is an attempt by definition. With shape.cut, for a caller no human watches, what
    trips a rule is removed (cut_injections); should the markdown still trip one, its
    lines go and the html is withheld (None).

    Hidden elements go always, not only under onlyMainContent: text a reader
    cannot see is the easiest place to hide instructions for a model. Hidden
    means the hidden attribute or an inline display:none or visibility:hidden,
    never on html or body (anti-flicker snippets hide the body until scripts
    run). aria-hidden is not hidden: consent dialogs set it on the whole page.
    A tab panel is not hidden either: a reader opens it with one click, and
    docs keep every platform but the first in one (sphinx-tabs, Docusaurus).
    Hidden elements inside a panel still go.
    """
    cut = shape.cut
    soup = BeautifulSoup(raw_html, "html.parser")
    base = url
    tag = soup.find("base", href=True)
    if tag is not None:
        with contextlib.suppress(ValueError):
            base = urljoin(url, attr(tag, "href").strip())
    meta = head_meta(soup, base)
    meta_rules, ncut = meta_injections(meta, cut)
    links = page_links(soup, base)
    drop(soup.select(DROP_ALWAYS))
    comments = soup.find_all(string=lambda s: isinstance(s, Comment))
    hidden_rules = set(injection_rules("\n".join(str(c) for c in comments)))
    for node in comments:
        node.extract()
    shown = ("html", "body")
    hidden = [el for el in soup.select("[hidden]") if el.name not in shown and not tab_panel(el)]
    hidden += [
        el
        for el in soup.find_all(style=True)
        if el.name not in shown and not tab_panel(el) and HIDDEN_STYLE.search(attr(el, "style"))
    ]
    for el in hidden:
        hidden_rules.update(element_rules(el))
    drop(hidden)
    drop([img for img in soup.find_all("img") if attr(img, "src").strip().lower().startswith("data:")])
    if shape.exclude:
        drop(soup.select(", ".join(shape.exclude)))
    root = soup.body or soup
    if shape.include:
        picked = root.select(", ".join(shape.include))
        ids = {id(el) for el in picked}
        container = soup.new_tag("div")
        for el in [el for el in picked if not any(id(p) in ids for p in el.parents)]:
            container.append(el.extract())
        if shape.only_main:
            strip_chrome(container, whole=False)
    elif shape.only_main:
        container = main_of(root)
        strip_chrome(container, whole=container is root)
    else:
        container = root
    absolutize(container, base)
    page_rules = element_rules(container)
    if cut and page_rules:
        ncut += cut_injections(container)
    md = to_markdown(container)
    html_out: str | None = str(container)
    left = injection_rules(md)
    page_rules.update(left)
    if cut and left:
        md, n = cut_lines(md)
        ncut += n
        html_out = None
    return md, html_out, links, meta, injection_report(page_rules, hidden_rules, meta_rules, ncut)


def pdf_text(data):
    """(text, metadata) of a PDF, page by page."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise FileProblem("the PDF is encrypted with a password")
        texts = []
        for page in reader.pages:
            try:
                text = (page.extract_text() or "").strip()
            except Exception:  # one bad page should not lose the rest
                text = ""
            if text:
                texts.append(text)
        meta: dict[str, int | str] = {"numPages": len(reader.pages)}
        info = reader.metadata
        for attr, name in (("title", "title"), ("author", "author"), ("subject", "description")):
            v = getattr(info, attr, None) if info is not None else None
            if isinstance(v, str) and v.strip():
                meta[name] = " ".join(v.split())
    except FileProblem:
        raise
    except Exception as exc:  # pypdf's errors are many and all mean unreadable
        raise FileProblem("the PDF could not be read: %s" % first_line(exc)) from None
    return "\n\n".join(texts), meta


@dataclass
class Content:
    """What one load holds, before it goes into the formats asked for.

    html is None for a file, which has none, and for a page whose cut markdown
    still tripped a rule, which withholds it.
    """

    markdown: str
    html: str | None
    links: list[str]
    meta: dict
    report: dict
    warnings: list[str]


def content_of(result, final, shape):
    """A load's Content, by what came back: a PDF, a raw text file, or a page."""
    ctype = result.get("contentType") or ""
    body = result.get("body")
    if body is not None:
        if body[:5] != b"%PDF-" and "pdf" not in ctype.lower():
            raise FileProblem(
                "%s is a download (%s), not a page; PDFs are read, other files are not"
                % (final, ctype or "no content type")
            )
        text, meta = pdf_text(body)
        warnings = (
            [] if text else ["the PDF has no text layer; it may be a scan, which this service does not read"]
        )
        md, report = flag_text(text, meta, shape.cut)
        return Content(md, None, [], meta, report, warnings)
    if is_raw(ctype):
        meta = {}
        md, report = flag_text(result["content"], meta, shape.cut)
        return Content(md, md, [], meta, report, [])
    md, html_out, links, meta, report = convert(result["content"], final, shape)
    return Content(md, html_out, links, meta, report, [])


def formatted(content, result, shape):
    """({format: value} in the order asked, what was withheld from them)."""
    is_file = result.get("body") is not None
    out, withheld = {}, []
    for f in shape.formats:
        if f == "markdown":
            out["markdown"] = content.markdown
        elif f == "html":
            if content.html is None and not is_file:
                withheld.append("html withheld: what was left after the cut still read as one")
            out["html"] = content.html or ""
        elif f == "rawHtml":
            raw = "" if is_file else result["content"]
            if raw and shape.cut and content.report:
                withheld.append("rawHtml withheld: the raw page cannot be cut")
                raw = ""
            out["rawHtml"] = raw
        elif f == "links":
            out["links"] = content.links
    return out, withheld


def document(result, source, shape):
    """Firecrawl's document for one load: the formats asked for, metadata, and a warning if any.

    A page that trips a prompt-injection rule says so in metadata.injection and the
    warning. With shape.cut (a caller no human watches) the tripping passages are
    removed, and the raw page, which cannot be cut, is withheld."""
    status, ctype = result["status"], result.get("contentType") or ""
    final = result.get("url") or source
    content = content_of(result, final, shape)
    out, withheld = formatted(content, result, shape)
    meta, warnings = content.meta, content.warnings
    meta.update({"url": final, "sourceURL": source, "statusCode": status, "contentType": ctype})
    if status != 200:
        meta["error"] = REASONS.get(status, "No response" if status is None else "HTTP error")
    if content.report:
        meta["injection"] = content.report
        warnings.append(injection_note(content.report))
    warnings += withheld
    out["metadata"] = meta
    if warnings:
        out["warning"] = "; ".join(warnings)
    return out


async def make_document(result, source, shape):
    """document() in a worker thread, since parsing a large page would stall the event loop."""
    return await asyncio.to_thread(document, result, source, shape)


def failed_document(url, formats, status, error):
    """A load the service did not make or the site did not answer, as Firecrawl reported one."""
    out: dict[str, object] = {f: ([] if f == "links" else "") for f in formats}
    out["metadata"] = {"url": url, "sourceURL": url, "statusCode": status, "error": error}
    return out
