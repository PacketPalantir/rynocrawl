"""Firecrawl's document for one load: the formats asked for, its metadata and
warnings, and a PDF's text. make_document() makes it in a worker process.
"""

import base64
import os
import re
from dataclasses import asdict, dataclass, replace
from urllib.parse import urlsplit

from . import pdf, worker
from .base import log, number
from .browser import MAX_PAGES
from .loading import EMPTY_STATUS, REASONS
from .reading import FileProblem, is_raw, text_of
from .injection import (
    CUT_MARK,
    flag_text,
    injection_note,
    injection_report,
    injection_rules,
    safe_host,
    spelled,
)
from .visible import unmarked
from .conversion import convert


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


# What a refusal repeats of a Content-Type header.
TYPE_TOKEN = re.compile(r"[\w.+/-]{1,60}", re.ASCII)


@dataclass(frozen=True)
class Shape:
    """What a document holds: the formats asked for, and what of the page goes into them.

    only_main keeps the main content (main_of, strip_chrome); include and exclude
    are CSS selectors; cut is for a caller no human watches (convert()). extract
    asks for the page's text as a model is given it (PAGE_TEXT).
    """

    formats: tuple[str, ...] = ("markdown",)
    only_main: bool = True
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    cut: bool = False
    extract: bool = False


# The key under which document() returns the text a model is given, for the json
# and summary formats: the markdown as an unattended caller gets it, whoever
# asked. The API takes it out before the document is sent (extract.py).
PAGE_TEXT = "pageTextForModel"


# The key under which scrape_doc() says why the model is not given a page that
# loaded: one still walled, or one its site answered with an error (fetch.py).
PAGE_UNREAD = "pageUnreadForModel"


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


def as_text(result):
    """result, with a downloaded text response decoded into "content". Firefox saves the
    types it has no viewer for, such as application/rss+xml and application/ld+json, so
    they arrive as a download's bytes. A gzipped file stays a download."""
    body, ctype = result.get("body"), result.get("contentType") or ""
    if body is None or body.startswith((b"%PDF-", b"\x1f\x8b")) or not is_raw(ctype):
        return result
    return {**result, "body": None, "content": text_of(body, {"content-type": ctype})}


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

    html is None for a PDF, which has none, and for a page whose cut markdown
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


def model_text(content, shape):
    """The markdown a model is given: content's own for an unattended caller, which is
    cut already, and for a load that tripped no rule, which the cut leaves as it is.
    None for any other load, which make_document() converts again with the cut."""
    if shape.cut or not content.report:
        return content.markdown
    return None


def document(result, source, shape, pdf_read=None):
    """Firecrawl's document for one load: the formats asked for, metadata, and a warning if any.

    A page that trips a prompt-injection rule says so in metadata.injection and the
    warning. With shape.cut (a caller no human watches) the tripping passages are
    removed, and the raw page is always withheld (formatted). The address the load
    ended at and its Content-Type header are the site's words too, and are scanned
    and cut as the page's own metadata is."""
    result = as_text(result)
    status = result["status"]
    final = result.get("url") or source
    content = content_of(result, final, shape, pdf_read)
    out, withheld = formatted(content, result, shape)
    if shape.extract:
        out[PAGE_TEXT] = model_text(content, shape)
    meta, warnings = content.meta, content.warnings
    ctype, type_rules = said_type(result.get("contentType") or "", shape.cut)
    address, address_rules = said_address(final, shape.cut)
    ncut = (ctype != (result.get("contentType") or "")) + (address != final)
    report = with_metadata(content.report, type_rules | address_rules, ncut)
    meta.update({"url": address, "sourceURL": source, "statusCode": status, "contentType": ctype})
    if status not in (200, *EMPTY_STATUS):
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

    deadline is the request's, a monotonic time. The wait for a worker and each
    job end at it, and one that it cuts short raises worker.Late, which is the
    request's timeout and says nothing of the file."""
    result = as_text(result)
    is_file = is_pdf(result)
    pdf_read = await read_pdf(result["body"], deadline) if is_file else None
    sent = {k: result.get(k) for k in ("content", "url", "status", "contentType")}
    if is_file:
        # document() reads a file's first bytes only, to tell what it is.
        sent["body"] = base64.b64encode(result["body"][:5]).decode("ascii")
    what = "PDF" if is_file else "response" if is_raw(result.get("contentType")) else "page"
    payload = {"result": sent, "source": source, "shape": asdict(shape), "pdf": pdf_read}
    doc = await converted(payload, what, deadline)
    if shape.extract and doc.get(PAGE_TEXT, "") is None:
        # The model reads the page as an unattended caller gets it. A load that tripped
        # a rule is converted again with the cut, in a job of its own, so each of the
        # two conversions has CONVERT_MAX_S.
        again = {**payload, "shape": asdict(replace(shape, cut=True))}
        doc[PAGE_TEXT] = (await converted(again, what, deadline))[PAGE_TEXT]
    return doc


async def converted(payload, what, deadline):
    """The worker's document for payload. what names the load in a FileProblem."""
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


def was_loaded(meta):
    """Whether a page's metadata tells of a load that was made. A 429 from the Pacer, which
    refused the load, carries the Pacer's reason. The site's own carries REASONS[429]."""
    return meta.get("statusCode") != 429 or meta.get("error") == REASONS[429]


CRAWL_SKIPS = {
    "TARGET_REFUSED": "it is not a public address",
    "RESULTS_PAGE_REFUSED": "it is a search engine's results page",
    "URL_AMBIGUOUS": "its URL's host reads two ways",
    "FILE_UNREADABLE": "it is a file this service does not read",
    "TOO_LARGE": "it is larger than this service loads",
    "SCRAPE_FAILED": "it could not be loaded",
}
# The skips whose page was asked for from its site. The rest are refused before a load.
CRAWL_LOADED = frozenset({"FILE_UNREADABLE", "TOO_LARGE", "SCRAPE_FAILED"})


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
