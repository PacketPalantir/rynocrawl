"""The handoff: browser_handoff gives the user a link to finish the session's page in
their own browser, and browser_handoff_wait waits for them to hand it back."""

from __future__ import annotations

import contextlib
import math
import re
import threading
import time
from typing import NoReturn

from .errors import NoAnswer, ToolError
from .session import render, session_call, session_failure, session_send, span
from .settings import HANDOFF
from .state import PROFILE, _browser, _browser_lock


# --- the handoff --------------------------------------------------------------

# A handoff gives the user a link to the session's page, which they finish in their
# own browser and hand back. These are the service's states for it, as its long
# poll reports them: live while pending or open, then how it ended (the service's handoff_view.ENDS).
HANDOFF_LIVE = ("pending", "open")
HANDOFF_ENDS = ("completed", "abandoned", "expired", "cancelled", "failed")
HANDOFF_TOOLS = ("browser_handoff", "browser_handoff_wait")
# One browser_handoff_wait waits this long in all, as polls that each ask the service
# to hold its answer up to HANDOFF_POLL_S. A poll's reply may take HANDOFF_SLACK_S past
# that to arrive. Once a handoff ends, the service sweeps the page's fields and reads
# its state before it answers. That takes up to 36 seconds: its SWEEP_S of 10, and its
# STATE_S of 21 with MARGIN_S of 5. Polls start at least HANDOFF_GAP_S apart, should
# the service answer a live handoff at once.
HANDOFF_WAIT_S = 120
HANDOFF_POLL_S = 50
HANDOFF_SLACK_S = 40
HANDOFF_GAP_S = 1
# The most a reason may hold. The person reads it above the page.
REASON_CHARS = 500
# Never set: its wait() is the pause between polls.
_pause = threading.Event()
LINK_RE = re.compile(r"https?://[!-~]+")

HANDOFF_SAID = {
    "pending": (
        "The person has not opened the link yet. Call browser_handoff_wait again to keep "
        "waiting. If the user no longer wants the handoff, browser_handoff cancel=true ends it."
    ),
    "open": (
        "The person has the page open and is working in it. Call browser_handoff_wait again. "
        "The session refuses your actions until they hand it back."
    ),
    "abandoned": (
        "The person left the page without handing the session back. The handoff has ended. The "
        "session takes your actions again. browser_snapshot reads the page as they left it. "
        "Tell the user, and ask before another handoff."
    ),
    "expired": (
        "The handoff ran out of time and ended. The session takes your actions again. "
        "browser_snapshot reads its page. Tell the user, and ask before another handoff."
    ),
    "cancelled": (
        "The handoff was cancelled. Its link no longer works. The session takes your actions again."
    ),
    "failed": (
        "The handoff failed{why}. The session takes your actions again. Tell the user. Do not "
        "ask for another handoff in a loop."
    ),
}


def handoff_on():
    """Whether to offer the handoff tools: RYNOCRAWL_HANDOFF=on, and never behind a relay."""
    return HANDOFF == "on" and not PROFILE["relay"]


def handoff_fits(a):
    """browser_handoff needs a reason the person reads, unless it cancels."""
    if a["cancel"]:
        return
    reason = a.get("reason")
    if reason is None:
        raise ToolError(
            "browser_handoff needs `reason`: a sentence the person reads, saying what to finish. "
            "Only cancel=true goes without one."
        )
    if len(reason) > REASON_CHARS:
        raise ToolError(
            f"`reason` is at most {REASON_CHARS} characters, and this one is {len(reason)}. "
            "Say what to finish in a sentence."
        )


def handoff_failure(status, out, sent) -> NoReturn:
    """Raise the ToolError for a handoff call the service refused. A 403 HANDOFF_REFUSED is
    the token's grant, HANDOFF_CALLERS. Any other 403 is what any session call can meet,
    such as SESSION_SOURCES refusing an address the laptop moved to. A 501 HANDOFF_OFF is
    a service with no HANDOFF_PORT, and a 404 that names no action one from before the
    handoff."""
    error = str(out.get("error") or f"HTTP {status}")
    code = out.get("code")
    if status == 403 and code == "HANDOFF_REFUSED":
        raise ToolError(
            f"rynocrawl refused the handoff: {error}. The service's HANDOFF_CALLERS lists the "
            "tokens that may hand a session to a person. Do not retry. Finish without a handoff, "
            "or tell the user."
        )
    if (status == 501 and code == "HANDOFF_OFF") or (status == 404 and error.startswith("no action handoff")):
        raise ToolError(
            "This rynocrawl service offers no handoff. Tell the user: RYNOCRAWL_HANDOFF=on needs "
            "a service that has one. Finish without a handoff."
        )
    session_failure("handoff", status, out, sent)


def run_browser_handoff(a):
    if a["cancel"]:
        return cancel_handoff()
    with _browser_lock:
        try:
            status, out, sent = session_send("handoff", {"view": a["view"], "reason": a["reason"]})
        except NoAnswer as e:
            raise NoAnswer(
                f"{e} A handoff may have started. Its link is lost. browser_handoff cancel=true "
                "ends it. Then ask the user before another."
            ) from None
        if status >= 400:
            handoff_failure(status, out, sent)
    return handoff_words(out, a["view"])


def handoff_words(out, view):
    """What the agent does with a new handoff: give the user the link, then wait."""
    link = out.get("link")
    if not isinstance(link, str) or not LINK_RE.fullmatch(link):
        raise ToolError(
            "rynocrawl started a handoff and sent no link for it. Call browser_handoff "
            "cancel=true, then tell the user. Do not retry."
        )
    expires = out.get("expiresS")
    if isinstance(expires, int) and not isinstance(expires, bool) and expires > 0:
        unopened = f"It expires in {span(expires)} if no one opens it."
    else:
        unopened = "It expires if no one opens it soon."
    lines = [
        f"Handoff ready ({view} view). Give the user this link, exactly as it is:",
        link,
        f"It works once, in the first browser that opens it. {unopened} Do not open it yourself.",
    ]
    fingerprint = out.get("fingerprint")
    if isinstance(fingerprint, str) and fingerprint.isprintable() and 0 < len(fingerprint) <= 200:
        lines.append(
            "Tell the user too: if their browser warns about the page's certificate, the device "
            "does not trust rynocrawl's handoff authority yet. They never click through the "
            "warning. They add the authority to the device as rynocrawl's docs/configuration.md "
            "describes under The port's certificate. While adding it, they check that its SHA-256 "
            f"fingerprint is this one: {fingerprint}"
        )
    lines.append(
        "Then call browser_handoff_wait. The session refuses your actions until the person hands "
        "it back. browser_handoff cancel=true takes it back sooner."
    )
    return "\n".join(lines)


def cancel_handoff():
    with _browser_lock:
        status, out, sent = session_send("handoff", {"cancel": True})
        if status >= 400:
            handoff_failure(status, out, sent)
    state = out.get("state")
    if state in HANDOFF_ENDS and state != "cancelled":
        return (
            f"The handoff had already ended before the cancel: {state}. The session takes your "
            "actions again. browser_snapshot reads its page."
        )
    return "Handoff cancelled. Its link no longer works. The session takes your actions again."


def run_browser_handoff_wait(a):
    with _browser_lock:  # after a browser_handoff sent before it, which holds the lock
        sid = _browser["id"]
    if not sid:
        raise ToolError(
            "No browser session is open in this conversation, so there is no handoff to wait for."
        )
    out = poll_handoff(sid)
    state = out.get("state")
    # The reply that ends the wait carries the session's notes, and the service gives a
    # note once. After a VNC handoff one says where the person finished: the session is
    # back on a blank tab. The snapshot below is a read of its own, which has none.
    notes = [n for n in out.get("notes") or [] if isinstance(n, str)]
    if state == "completed":
        return handed_back(a, out, sid)
    if state not in HANDOFF_SAID:
        raise ToolError(
            f"rynocrawl answered the wait with a state this client does not know: {str(state)[:40]!r}. "
            "Tell the user."
        )
    error = out.get("error")
    why = f": {error}" if state == "failed" and isinstance(error, str) and error else ""
    return "\n".join([HANDOFF_SAID[state].format(why=why), *(f"Note: {n}" for n in notes)])


def poll_handoff(sid):
    """The handoff's state, from long polls until it ends or HANDOFF_WAIT_S has passed.

    No lock is held while a poll waits, so browser_handoff cancel=true goes through. Each
    poll asks for whole seconds, and none asks past the end of the wait."""
    asked = time.monotonic()
    deadline = asked + HANDOFF_WAIT_S
    while True:
        wait = min(HANDOFF_POLL_S, math.floor(deadline - asked))
        try:
            status, out, _ = session_send(
                "handoff", method="GET", query={"id": sid, "wait": wait}, timeout=wait + HANDOFF_SLACK_S
            )
        except NoAnswer as e:
            raise NoAnswer(
                f"{e} The handoff may still be live. Call browser_handoff_wait again, or "
                "browser_handoff cancel=true to take the session back."
            ) from None
        if status >= 400:
            ended = out.get("handoff")
            if isinstance(ended, dict) and ended.get("state") in HANDOFF_ENDS:
                # It ended, and the page did not answer in time for the reply to carry
                # it: how it ended is still the agent's to know.
                return {**ended, "notes": []}
            handoff_failure(status, out, {"id": sid})
        if out.get("state") not in HANDOFF_LIVE:
            return out
        _pause.wait(max(0.0, asked + HANDOFF_GAP_S - time.monotonic()))
        asked = time.monotonic()
        if deadline - asked < 1:
            return out


def handed_back(a, out, sid):
    """The session's page once the person has handed it back, rendered as browser_snapshot
    renders it. out is the wait's last reply, which carries the page as the service
    scanned and masked it at the hand-back, and the notes it gives once. A reply with no
    snapshot, when the page did not answer in time, is followed by browser_snapshot's own
    call, with those notes put before its own.

    sid is the session that was handed over. No lock was held while the wait ran, so this
    conversation may have closed it since, and opened another."""
    notes = [n for n in out.get("notes") or [] if isinstance(n, str)]
    if not isinstance(out.get("snapshot"), str):
        try:
            with _browser_lock:
                if _browser["id"] != sid:
                    raise ToolError("this conversation has closed that session since")
                out = session_call("snapshot", {"id": sid})
        except ToolError as e:
            said = "".join(f" Note: {n}" for n in notes)
            raise ToolError(
                f"The person handed the session back. Reading its page failed: {e}{said}"
            ) from None
        out = {**out, "notes": [*notes, *(out.get("notes") or [])]}
    if _browser["id"] == sid:
        lead = "The person handed the session back. It takes your actions again. Its page now:"
    else:
        lead = "The person handed the session back. This conversation has closed it since. Its page then:"
    return render(out, a["maxChars"], lead=lead)


# Seconds each call of the close at exit waits. The host closes stdin first and
# stops the process if it does not end soon after.
EXIT_CLOSE_S = 5


def close_at_exit():
    """Close this process's browser session as the process ends, so it gives its place on
    the token back now and not when it has idled out. A session a person holds through a
    handoff is left to the handoff: what they do in it is still theirs to finish. Nothing
    is said, since the host has stopped listening, and a call that fails changes nothing:
    the session idles out as it would have."""
    sid = _browser["id"]
    if not sid:
        return
    # Only a reply that says a handoff is live keeps the session. A live one answers at
    # once. An ended one comes with the page, which can take longer than EXIT_CLOSE_S.
    live = False
    with contextlib.suppress(Exception):
        status, out, _ = session_send(
            "handoff", method="GET", query={"id": sid, "wait": 0}, timeout=EXIT_CLOSE_S
        )
        live = status == 200 and out.get("state") in HANDOFF_LIVE
    if live:
        return
    with contextlib.suppress(Exception):
        session_send("close", {"id": sid}, timeout=EXIT_CLOSE_S)
        _browser["id"] = None
