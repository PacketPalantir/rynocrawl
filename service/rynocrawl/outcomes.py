"""The outcome log: a line for each page load, for each handoff and for each call
to the json and summary formats' model, and the guess at the bot-wall vendor a
load's line carries. token() makes a value one logfmt-safe word.
"""

import re
from typing import NamedTuple
from urllib.parse import urlsplit

from .base import log


# Signs that a bot-wall vendor fronts a page: (vendor, response headers, cookie
# name prefixes, frame hosts). Names only, never a value. The wall in the outcome
# log is a guess from these. fetch.scrape_doc() words a 403's warning by it, and
# handoff_jar.py saves to a site's jar the cookies with these prefixes.
WALL_SIGNS = (
    ("cloudflare", ("cf-ray", "cf-mitigated"), ("__cf_bm", "cf_clearance"), ("challenges.cloudflare.com",)),
    ("akamai", (), ("_abck", "bm_sz", "ak_bmsc"), ()),
    ("datadome", ("x-datadome",), ("datadome",), ("captcha-delivery.com",)),
    ("human", (), ("_px",), ("px-cloud.net", "px-cdn.net", "perimeterx.net")),
    ("imperva", ("x-iinfo",), ("incap_ses_", "visid_incap_"), ()),
    ("kasada", ("x-kpsdk-ct",), (), ()),
    ("aws-waf", ("x-amzn-waf-action",), ("aws-waf-token",), ()),
)


def on_host(host, suffix):
    return host == suffix or host.endswith("." + suffix)


async def wall_of(page, doc):
    """The vendors whose signs the page carries, joined with "+", or "-" for none."""
    try:
        headers = set((await doc.all_headers()).keys()) if doc is not None else set()
        cookies = [c["name"] for c in await page.context.cookies([page.url])]
        frames = [(urlsplit(f.url).hostname or "").lower() for f in page.frames]
    except Exception:  # a page that closed or navigated away leaves no signs to read
        return "-"
    found = [
        vendor
        for vendor, names, prefixes, hosts in WALL_SIGNS
        if headers & set(names)
        or any(c.startswith(p) for c in cookies for p in prefixes)
        or any(on_host(f, h) for f in frames for h in hosts)
    ]
    return "+".join(found) or "-"


def judged(result):
    """passed, cleared or walled, from a loaded page's result."""
    if result.get("blocked"):
        return "walled"
    return "cleared" if result.get("challenged") else "passed"


def failed_as(text):
    """timeout or error, for a load that raised text."""
    return "timeout" if "imeout" in text or "TIMEOUT" in text else "error"


def token(text):
    """text as one logfmt-safe word: "10.0.0.5 (mcp) unattended" becomes 10.0.0.5/mcp/unattended,
    and "10.0.0.5 (-)", a body that named no origin, 10.0.0.5."""
    words = (re.sub(r"[^\w.@:+-]", "", w) for w in str(text or "").split())
    return "/".join(w for w in words if w and w != "-")[:100] or "-"


def log_outcome(site, via, caller, ms, seen):
    """One line for a page load or a refusal by the Pacer, for counting outcomes by site.
    A load that got no browser, or whose address the Guard refused, has none.

    seen is a loaded page's result, with "blocked", "challenged", "status" and
    "wall", which judged() makes passed, cleared (a challenge that cleared
    within the wait) or walled (still a challenge after it). Any other load gives
    the word: passed for a file the service will not read, a refusal's kind, such as
    cooling (refused
    while the site is left alone after a block, or held for the session it
    walled), timeout, error, or cancelled (stopped from outside: its caller hung
    up, or its crawl or map ran out of time). The line carries the registrable
    domain only: no path, query or page text.

    via is api, session or handoff. A load a handoff makes itself, as the VNC
    view's one load of the page on the way in, is logged with via=handoff.

    The fields and their order are fixed: a logs dashboard reads the line with a
    pattern (OUTCOME_FIELDS).
    """
    if isinstance(seen, str):
        said = (seen, "-", None)
    else:
        said = (judged(seen), seen.get("wall"), seen.get("status"))
    outcome_line(site, via, caller, ms, said)


# An outcome line's fields, in the order the line writes them.
OUTCOME_FIELDS = ("site", "result", "wall", "status", "via", "caller", "ms")


def outcome_line(site, via, caller, ms, said):
    """Write one outcome line, said being its (result, wall, status). A wall or status
    of None is written "-". log_outcome() and log_handoff_outcome() say what
    goes in it."""
    result, wall, status = said
    log.info(
        "outcome site=%s result=%s wall=%s status=%s via=%s caller=%s ms=%d",
        token(site),
        result,
        wall or "-",
        "-" if status is None else status,
        via,
        token(caller),
        ms,
    )


# The result words of a handoff's closing outcome line: the person left the page with
# no wall (handed), opened it and left it walled, closed or on another site
# (unsolved), or never opened it (unanswered).
HANDOFF_RESULTS = ("handed", "unsolved", "unanswered")


def handoff_result(opened, walled):
    """The closing line's result word, from whether the person opened the handoff and
    whether the session's page of the site still reads as walled at its end.

    A page with no wall is handed whichever way the handoff ended: completed, or
    abandoned after the person cleared it. The Pacer's release() takes the same
    page's verdict, cleared being not walled.
    """
    if not opened:
        return "unanswered"
    return "unsolved" if walled else "handed"


def log_handoff_outcome(site, caller, ms, result, seen=None):
    """A handoff's one closing outcome line, with via=handoff and result one of
    HANDOFF_RESULTS (handoff_result() picks it). ms is how long the handoff
    lasted, from the link made to its end. seen, when given, is the session's
    page as a load's result is: its wall and status go in the line, and are "-"
    without it.

    It is an outcome line like any other, so a site's walled line and its
    handoff's line count together: walled, then handed when a person cleared it.
    """
    wall, status = (seen.get("wall"), seen.get("status")) if seen else (None, None)
    outcome_line(site, "handoff", caller, ms, (result, wall, status))


class HandoffLine(NamedTuple):
    """What the handoff line records of one handoff, at its end.

    site     the registrable domain of the session's page
    caller   the session's token
    view     live or vnc
    end      how it ended, one of handoff_view.ENDS
    result   its closing outcome line's word, one of HANDOFF_RESULTS
    wait_ms  how long the link waited before the person opened it, or the
             whole handoff when they never did
    loads    the page loads the session made during the handoff
    ms       how long the handoff lasted, from the link made to its end
    """

    site: str
    caller: str
    view: str
    end: str
    result: str
    wait_ms: float
    loads: int
    ms: float


def log_handoff(line):
    """The handoff line, one per handoff, written at its end: the record of a person's
    time in a session. A handoff asked for on a walled page also writes a closing
    outcome line. line is a HandoffLine.

    It never holds "outcome site=", so the dashboard's outcome panels never
    count it.
    """
    log.info(
        "handoff site=%s view=%s end=%s result=%s caller=%s wait_ms=%d loads=%d ms=%d",
        token(line.site),
        token(line.view),
        token(line.end),
        token(line.result),
        token(line.caller),
        line.wait_ms,
        line.loads,
        line.ms,
    )


# The result words of an extract line: the reply was JSON and matched its
# schema (made), the model was not reached or answered an error (failed), the
# reply was not JSON, did not match or was refused (invalid), the call or its
# check ran out of time (timeout), or its caller hung up (cancelled).
EXTRACT_RESULTS = ("made", "failed", "invalid", "timeout", "cancelled")


class ExtractLine(NamedTuple):
    """What the extract line records of one model call (extract.py).

    format    json or summary
    model     EXTRACT_MODEL
    result    one of EXTRACT_RESULTS
    status    the HTTP status the model's API answered, or None for none
    sent      the characters of the request's body
    received  the bytes of the answer's body
    ms        how long the call and its check took
    """

    format: str
    model: str
    result: str
    status: int | None
    sent: int
    received: int
    ms: float


def log_extract(line):
    """The extract line, one per model call for the json or summary format. line is an
    ExtractLine. It holds sizes and times alone: never the page's text, the prompt or
    the reply. It never holds "outcome site=", so the dashboard's outcome panels never
    count it."""
    log.info(
        "extract format=%s model=%s result=%s status=%s sent=%d received=%d ms=%d",
        token(line.format),
        token(line.model),
        token(line.result),
        "-" if line.status is None else line.status,
        line.sent,
        line.received,
        line.ms,
    )
