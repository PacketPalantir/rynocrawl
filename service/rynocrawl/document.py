"""Turning a load into Firecrawl's document: metadata, links, the main content as
markdown, and a PDF's text.
"""

import base64
import contextlib
import os
import re
from dataclasses import asdict, dataclass
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment
from markdownify import MarkdownConverter

from . import pdf, worker
from .base import log, number
from .browser import MAX_PAGES
from .loading import FileProblem, REASONS, is_raw
from .injection import (
    CUT_MARK,
    INJ_ATTRS,
    cut_injections,
    cut_lines,
    element_rules,
    flag_text,
    injection_note,
    injection_report,
    injection_rules,
    meta_injections,
    safe_host,
    spelled,
    text_rules,
)
from .visible import MARK, unmarked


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


# How long a PDF may take to read, in seconds. Past it the read is killed and
# the answer is a 422.
PDF_MAX_S = number("PDF_MAX_S", 20.0, 0.1, 3600)


# How long a load may take to become a document, in seconds: the parse, the scan
# and the markdown. Past it the conversion is killed and the answer is a 422.
CONVERT_MAX_S = number("CONVERT_MAX_S", 30.0, 0.1, 3600)


# How many conversions run at once, each in a worker process of its own: one for
# each page that can load at once, within the processors there are. Two at
# least, so one page that runs to its deadline does not hold up the next.
CONVERT_LANES = max(2, min(MAX_PAGES, os.cpu_count() or 1))


# What is repeated of a Content-Type header.
TYPE_TOKEN = re.compile(r"[\w.+/-]{1,60}", re.ASCII)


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
    """The part of the page the shape asks for: the tags named, the main content, or the body."""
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
        return container
    if shape.only_main:
        container = main_of(root)
        strip_chrome(container, whole=container is root)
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


def pdf_result(found):
    """(text, metadata) from what pdf.read() found; FileProblem, in the service's own
    words, for a PDF it could not read."""
    problem = found.get("problem")
    if problem == "password":
        raise FileProblem("the PDF is encrypted with a password")
    if problem is not None:
        name = re.sub(r"[^A-Za-z]", "", str(found.get("error") or ""))[:40]
        raise FileProblem("the PDF could not be read (%s)" % (name or "no reason given"))
    return found["text"], found["meta"]


def pdf_text(data):
    """(text, metadata) of a PDF, read in this process."""
    return pdf_result(pdf.read(data))


def download_kind(ctype):
    """A response's content type as one token that is safe to repeat: the site wrote the
    header, and the error it goes into is the service's voice."""
    found = TYPE_TOKEN.search(ctype)
    if found is None or injection_rules(spelled(found.group(0))):
        return "no content type the service can name"
    return found.group(0)


def is_pdf(result):
    """True for a load that brought a PDF's bytes; FileProblem for any other download."""
    body = result.get("body")
    if body is None:
        return False
    ctype = result.get("contentType") or ""
    if body[:5] != b"%PDF-" and "pdf" not in ctype.lower():
        raise FileProblem(
            "the address answered with a download (%s), which is not a page; "
            "PDFs are read, other files are not" % download_kind(ctype)
        )
    return True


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


def content_of(result, final, shape, pdf_read=None):
    """A load's Content, by what came back: a PDF, a raw text file, or a page.
    pdf_read is the PDF's (text, metadata) when it has been read already."""
    ctype = result.get("contentType") or ""
    if is_pdf(result):
        text, meta = pdf_read or pdf_text(result["body"])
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
            if shape.cut:
                # The raw page holds what the scan never read: the elements the
                # conversion drops before it scans, and the chrome around the main
                # content. A clean scan says nothing about it, so it is never sent.
                withheld.append(
                    "rawHtml withheld: it is not offered to a caller that runs unattended "
                    "(UNATTENDED_CALLERS)"
                )
                out["rawHtml"] = ""
            else:
                out["rawHtml"] = "" if is_file else unmarked(result["content"])
        elif f == "links":
            out["links"] = content.links
    return out, withheld


def said_type(ctype, cut):
    """(a Content-Type header as the metadata repeats it, the rules it trips). The site
    wrote the header. With cut, one that trips a rule is cut to its first token, as
    download_kind() cuts it, or to the marker when the token trips one too."""
    rules = set(injection_rules(spelled(ctype)))
    if not (cut and rules):
        return ctype, rules
    found = TYPE_TOKEN.search(ctype)
    if found is None or injection_rules(spelled(found.group(0))):
        return CUT_MARK % ", ".join(sorted(rules)), rules
    return found.group(0), rules


def said_address(url, cut):
    """(the address a load ended at as the metadata repeats it, the rules it trips). A
    redirect's address is the site's choice, so it is read as a link is, by what it
    spells. With cut, one that trips a rule becomes the marker."""
    rules = set(injection_rules(spelled(url)))
    if not (cut and rules):
        return url, rules
    return CUT_MARK % ", ".join(sorted(rules)), rules


def with_metadata(report, rules, ncut):
    """report with rules added to its metadata's and ncut to its count of cuts."""
    if not rules:
        return report
    return injection_report(
        report.get("page", ()),
        report.get("hidden", ()),
        rules | set(report.get("metadata", ())),
        report.get("cut", 0) + ncut,
        report.get("links", ()),
    )


def document(result, source, shape, pdf_read=None):
    """Firecrawl's document for one load: the formats asked for, metadata, and a warning if any.

    A page that trips a prompt-injection rule says so in metadata.injection and the
    warning. With shape.cut (a caller no human watches) the tripping passages are
    removed, and the raw page, which cannot be cut, is withheld. The address the load
    ended at and its Content-Type header are the site's words too, and are scanned
    and cut as the page's own metadata is."""
    status = result["status"]
    final = result.get("url") or source
    content = content_of(result, final, shape, pdf_read)
    out, withheld = formatted(content, result, shape)
    meta, warnings = content.meta, content.warnings
    ctype, type_rules = said_type(result.get("contentType") or "", shape.cut)
    address, address_rules = said_address(final, shape.cut)
    ncut = (ctype != (result.get("contentType") or "")) + (address != final)
    report = with_metadata(content.report, type_rules | address_rules, ncut)
    meta.update({"url": address, "sourceURL": source, "statusCode": status, "contentType": ctype})
    if status != 200:
        meta["error"] = REASONS.get(status, "No response" if status is None else "HTTP error")
    if report:
        meta["injection"] = report
        warnings.append(injection_note(report))
    warnings += withheld
    out["metadata"] = meta
    if warnings:
        out["warning"] = "; ".join(warnings)
    return out


async def read_pdf(data, deadline=None):
    """(text, metadata) of a PDF, read in the worker process: pypdf is Python and a
    hostile file can keep it busy without end, which a thread could not be stopped
    from. Past PDF_MAX_S the worker is killed and the PDF is a FileProblem. Past
    deadline, the request's own, it is worker.Late."""
    payload = {"data": base64.b64encode(data).decode("ascii")}
    try:
        found = await worker.run("pdf", payload, PDF_MAX_S, deadline=deadline)
    except worker.Timeout:
        raise FileProblem("the PDF took longer than %g s to read" % PDF_MAX_S) from None
    except worker.Failed as exc:
        log.warning("pdf: the worker failed (%s)", exc.kind or "it exited")
        raise FileProblem("the PDF could not be read (the reader stopped)") from None
    return pdf_result(found)


async def make_document(result, source, shape, deadline=None):
    """document() in a worker process, after a PDF's text has been read in another.

    Parsing a page and writing its markdown are Python, and a page nested deep
    enough keeps them busy for minutes, which a thread could not be stopped from.
    Past CONVERT_MAX_S the worker is killed and the load is a FileProblem. The
    next conversion starts a new worker.

    deadline is the request's, a monotonic time. The wait for a worker and both
    jobs end at it, and one that it cuts short raises worker.Late, which is the
    request's timeout and says nothing of the file."""
    is_file = is_pdf(result)
    pdf_read = await read_pdf(result["body"], deadline) if is_file else None
    sent = {k: result.get(k) for k in ("content", "url", "status", "contentType")}
    if is_file:
        # document() reads a file's first bytes only, to tell what it is.
        sent["body"] = base64.b64encode(result["body"][:5]).decode("ascii")
    what = "PDF" if is_file else "response" if is_raw(result.get("contentType")) else "page"
    payload = {"result": sent, "source": source, "shape": asdict(shape), "pdf": pdf_read}
    try:
        return await worker.run("document", payload, CONVERT_MAX_S, CONVERT_LANES, deadline)
    except worker.Timeout:
        raise FileProblem("the %s took longer than %g s to convert" % (what, CONVERT_MAX_S)) from None
    except worker.Failed as exc:
        log.warning("document: the worker failed (%s)", exc.kind or "it exited")
        if exc.kind == "RecursionError":
            raise FileProblem("the %s is nested too deeply to convert" % what) from None
        raise FileProblem("the %s could not be converted (the converter stopped)" % what) from None


def failed_document(url, formats, status, error):
    """A load the service did not make or the site did not answer, as Firecrawl reported one."""
    out: dict[str, object] = {f: ([] if f == "links" else "") for f in formats}
    out["metadata"] = {"url": url, "sourceURL": url, "statusCode": status, "error": error}
    return out


CRAWL_SKIPS = {
    "TARGET_REFUSED": "it is not a public address",
    "RESULTS_PAGE_REFUSED": "it is a search engine's results page",
    "URL_AMBIGUOUS": "its URL's host reads two ways",
    "FILE_UNREADABLE": "it is a file this service does not read",
    "SCRAPE_FAILED": "it could not be loaded",
}


def crawl_skip(link, code):
    """A crawl's note for a page it left out: the page's host and a fixed reason by
    the error's code. The link and the error's own words stay out of it, since both
    can carry the site's text, and a crawl's warning is read as the service's."""
    try:
        # A URL read two ways names two hosts, so its note names neither.
        host = None if code == "URL_AMBIGUOUS" else safe_host(urlsplit(link).hostname)
    except ValueError:
        host = None
    return "a page on %s was left out: %s" % (
        host or "the site",
        CRAWL_SKIPS.get(code, "it could not be read"),
    )
