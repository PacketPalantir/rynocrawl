"""The web tools on the service's /v2 API: search, scrape, map and crawl."""

from __future__ import annotations

import re

from .arguments import SCRAPE_TIMEOUT
from .errors import ToolError
from .masking import trim
from .service_api import post, service_limits, wait_s
from .settings import DEFAULT_MAX_CHARS, ORIGIN
from .targets import check_target


# --- tools ---------------------------------------------------------------------


def said(warning):
    """The service's warning on an answer that has nothing else to show, as a last sentence."""
    return f" The service says: {str(warning).rstrip('.')}." if warning else ""


def run_search(a):
    data = post("search", {"query": a["query"], "limit": a["limit"], "origin": ORIGIN}, 60)
    results = data.get("data") or {}
    web = results.get("web") if isinstance(results, dict) else results
    web = web or []
    if not web:
        return (
            f'No results for "{a["query"]}". The service\'s SearXNG found nothing, or every '
            f"engine behind it was refused.{said(data.get('warning'))}"
        )
    lines = [f'{len(web)} results for "{a["query"]}":', ""]
    if data.get("warning"):
        lines[1:1] = [f"Warning: {data['warning']}", ""]
    for i, r in enumerate(web, 1):
        lines.append(f"{i}. {(r.get('title') or '(no title)').strip()}")
        lines.append(f"   {r.get('url', '')}")
        if r.get("injection"):
            lines.append(f"   [possible prompt injection in this snippet: {', '.join(r['injection'])}]")
        desc = (r.get("description") or "").strip()
        if desc:
            lines.append(f"   {desc}")
    return "\n".join(lines)


def run_scrape(a):
    url = check_target(a["url"])
    body = {"url": url, "formats": a["formats"], "onlyMainContent": a["onlyMainContent"], "origin": ORIGIN}
    for k in ("waitFor", "timeout"):
        if k in a:
            body[k] = a[k]
    # The service answers within the timeout, its queue and any screenshot included.
    data = post("scrape", body, wait_s(a.get("timeout", SCRAPE_TIMEOUT) / 1000))
    doc = data.get("data") or {}
    meta = doc.get("metadata") or {}
    status = meta.get("statusCode")
    final = meta.get("url") or meta.get("sourceURL") or url
    page_error = meta.get("error")
    if status == 429:
        raise ToolError(
            f"{final} came back with status 429{': ' + page_error if page_error else ''}. "
            "Either the service's per-site limit or its cooldown for a site that blocked it "
            "is holding the site, or the site itself is rate limiting. Do not retry."
            f"{said(doc.get('warning') or data.get('warning'))}"
        )
    if status in (502, 504):
        raise ToolError(
            f"{final} did not answer the service (status {status}: a timeout, reset or refused "
            "connection). Do not retry."
        )
    title = (meta.get("title") or "").strip() or "(no title)"
    head = f"{final} | status {status} | {title}"
    parts = [head]
    if page_error:
        parts.append(f"Page error: {page_error}")
    warning = doc.get("warning") or data.get("warning")
    if warning:
        parts.append(f"Warning: {warning}")
    if status and status >= 400:
        parts.append(
            f"The site answered {status}: what follows may be its error page or a bot wall, not the content."
        )
    return scrape_content(doc, parts, a)


def scrape_content(doc, parts, a):
    """The scrape's reply: parts, then each text format asked for, trimmed to maxChars,
    and the screenshot as an image block before them when one was asked for."""
    image = None
    for fmt in a["formats"]:
        if fmt == "markdown":
            parts.append("\n" + (doc.get("markdown") or "(no markdown)"))
        elif fmt == "links":
            links = doc.get("links") or []
            parts.append(f"\nLinks ({len(links)}):\n" + "\n".join(str(x) for x in links))
        elif fmt in ("html", "rawHtml"):
            parts.append(f"\n{fmt}:\n" + (doc.get(fmt) or f"(no {fmt})"))
        elif fmt == "screenshot":
            image = shot_block(doc)
            if image is None:
                parts.append("\n(no screenshot)")
    text = trim("\n".join(parts), a["maxChars"], "A larger maxChars loads the page again.")
    return [image, {"type": "text", "text": text}] if image else text


SHOT_PREFIX = "data:image/jpeg;base64,"
BASE64_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")


def shot_block(doc):
    """The scrape's screenshot as an MCP image block, or None when the reply holds no
    JPEG data: URL."""
    shot = doc.get("screenshot")
    if not isinstance(shot, str) or not shot.startswith(SHOT_PREFIX):
        return None
    data = shot[len(SHOT_PREFIX) :]
    if not BASE64_RE.fullmatch(data):
        return None
    return {"type": "image", "data": data, "mimeType": "image/jpeg"}


def spent(data):
    """The page loads a map or a crawl made, as a line for its reply. None without a count."""
    loads = data.get("creditsUsed")
    if not isinstance(loads, int) or isinstance(loads, bool):
        return None
    return f"It spent {loads} page load{'' if loads == 1 else 's'} from the shared address."


def run_map(a):
    url = check_target(a["url"])
    lim = service_limits()
    # With search set, ask for every URL the service returns and cut here, so the reply can
    # say how many there were.
    body = {"url": url, "limit": int(lim["mapUrls"]) if "search" in a else a["limit"], "origin": ORIGIN}
    if "search" in a:
        body["search"] = a["search"]
    data = post("map", body, wait_s(lim["mapS"]))
    found = data.get("links") or []
    notes = [f"Warning: {data['warning']}"] if data.get("warning") else []
    if said := spent(data):
        notes.insert(0, said)
    if not found:
        return "\n".join([f"No URLs for {url}. It has no sitemap, and its start page gave no links.", *notes])
    links = found[: a["limit"]]
    lines = [
        f"{len(links)} of {len(found)} URLs for {url}:"
        if len(found) > len(links)
        else f"{len(links)} URLs for {url}:",
        *notes,
    ]
    for x in links:
        if isinstance(x, dict):
            t = (x.get("title") or "").strip()
            lines.append(f"{x.get('url', '')}{'  | ' + t if t else ''}")
        else:
            lines.append(str(x))
    return trim("\n".join(lines), DEFAULT_MAX_CHARS, "Lower limit or set search to narrow it.")


def run_crawl(a):
    url = check_target(a["url"])
    body = {"url": url, "limit": a["limit"], "origin": ORIGIN}
    for k in ("includePaths", "excludePaths", "maxDiscoveryDepth"):
        if k in a:
            body[k] = a[k]
    # A crawl is synchronous: the service answers with every page once it is done, and
    # stops at its CRAWL_MAX_S with what it has.
    data = post("crawl", body, wait_s(service_limits()["crawlS"]))
    docs = data.get("data") or []
    head = f"Crawl of {url}: {len(docs)} page{'' if len(docs) == 1 else 's'}."
    if said := spent(data):
        head += f"\n{said}"
    if data.get("warning"):
        head += f"\nWarning: {data['warning']}"
    # Each page gets an even share of maxChars, so one long page cannot hide the rest.
    out, budget, skipped = [head], a["maxChars"], []
    share = max(a["maxChars"] // max(len(docs), 1), 2000)
    for i, d in enumerate(docs, 1):
        m = d.get("metadata") or {}
        u = m.get("url") or m.get("sourceURL") or "?"
        if budget < 500:
            skipped.append(u)
            continue
        warn = f"Warning: {d['warning']}\n\n" if d.get("warning") else ""
        block = trim(
            f"\n## {i}. {u} | status {m.get('statusCode')} | "
            f"{(m.get('title') or '').strip() or '(no title)'}\n\n{warn}{d.get('markdown') or ''}",
            min(share, budget),
            "A larger maxChars returns more of it.",
        )
        out.append(block)
        budget -= len(block)
    if skipped:
        out.append(f"\n{len(skipped)} more pages did not fit in maxChars:")
        out.extend(skipped)
    return "\n".join(out)
