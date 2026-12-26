"""The secret sweep: what a person types during a handoff is masked before the agent
can read it. sweep() masks every password, one-time-code and secret field in
every frame of the session's tabs, and every text field that holds what the
person typed. Typed masks each run of the person's typing as a view relays it,
and watch_focus() has the field they type into watched. UNSWEPT is what the
agent is answered after a handoff's last sweep failed, until a sweep succeeds.
"""

import asyncio
import contextlib
from urllib.parse import urldefrag

from . import clipboard
from .base import log, log_line


# -- the secret sweep ---------------------------------------------------------------


# A value shorter than this cannot be masked without masking ordinary text
# (actions.SECRET_MIN). Its field is still masked, as a field.
SECRET_MIN = 4


# How long one sweep may take. A click waits for it, so it is short; a page that
# cannot be read in it is logged.
SWEEP_S = 10


# The most password, code and secret fields one frame may hold. A frame with more is
# not read in part: its sweep fails, and what the sweep guards is dropped.
FIELDS_MAX = 50


# How often a frame is read again when its document went under the sweep, with
# a load, and how long is left between two tries.
SWEEP_TRIES = 3


SWEEP_RETRY_S = 0.2


# The fields of one frame that hold a password, a one-time code or another
# secret, a field that holds nothing yet included: a password field, a field
# whose autocomplete says it is one, and a field named for one. A person may
# switch a password field to show what they type, and the field found while it
# was still a password field stays watched. known holds the fields of this
# frame already watched as a secret's. The answer is the others, or null when
# there are more than max in all. It can include a field watched only because a
# person typed into it, which read_fields() then marks as a secret's. Open
# shadow roots are read. A closed one cannot be.
SWEEP_JS = r"""([known, max]) => {
  const named = new RegExp([
    "(^|[^a-z])(otp|totp|2fa|mfa|pin|ssn|pass|passwd)([^a-z]|$)",
    "passw(or)?d", "pass[-_ ]?(code|phrase)", "pwd", "cvv|cvc", "secret",
    "one[-_ ]?time", "(verification|security|auth(entication)?)[-_ ]?(code|answer)",
  ].join("|"), "i");
  const plain = new Set(["hidden", "checkbox", "radio", "button", "submit", "reset", "image", "file",
                         "range", "color"]);
  const seen = new Set(known);
  const found = [];
  let count = 0;
  const walk = (root) => {
    for (const e of root.querySelectorAll("*")) {
      const field = e.localName === "input" ? !plain.has(e.type) : e.localName === "textarea";
      if (field) {
        const auto = (e.getAttribute("autocomplete") || "").toLowerCase();
        const names = [e.name, e.id, e.getAttribute("aria-label") || "", e.placeholder || ""].join(" ");
        if (e.type === "password" || /one-time-code|current-password|new-password|cc-csc/.test(auto)
            || named.test(names) || named.test(names.replace(/([a-z])([A-Z])/g, "$1 $2"))) {
          count++;
          if (!seen.has(e)) found.push(e);
        }
      }
      if (e.shadowRoot) walk(e.shadowRoot);
    }
  };
  walk(document);
  return count > max ? null : found;
}"""


# What each of the fields given holds now, or null for one that is in no document.
VALUES_JS = """fields => fields.map(
  e => e.isConnected ? (e.isContentEditable ? e.innerText || e.textContent : e.value) : null)"""


class Unread(Exception):
    """A frame's fields could not be read, so the sweep that asked has failed."""


async def sweep(session):
    """Mask what a person typed that the agent must never read: every password,
    one-time-code and secret field in every frame of every tab, by its value
    (Session.hide) and as a field (Session.fields). The session's replies then
    carry [secret] for each, and its screenshots are refused while one shows.

    A field is watched from the sweep that first sees it, empty or not, and
    every sweep reads each watched field again: a password field the person
    switches to show its text, and then types into, is still the field that
    was found. A text field that holds something the person typed is watched
    as well (watch_typed).

    A view awaits this before each click, Enter, space, copy, cut or paste it
    relays: a form that is sent takes its fields with it. The core awaits it as a
    handoff opens and as it ends. Once a person has opened a handoff, the session
    port awaits it before each of the agent's actions and each action's reply, so
    a field that comes back in a later document is found before the agent reads
    it. GET /session does not await it. It fails closed. A frame that cannot be
    read, one with
    more than FIELDS_MAX such fields, or a sweep that does not finish in SWEEP_S
    raises: the view drops the click it guards, and at a handoff's end the
    session's pages are withheld from the agent (Session.unswept) until a sweep
    succeeds. A frame that is gone holds nothing to read.
    """
    frames = [
        (page, frame)
        for page in list(session.tabs)
        if not page.is_closed()
        for frame in page.frames
        if not frame.is_detached()
    ]
    try:
        async with asyncio.timeout(SWEEP_S):
            # Every frame is read to its end, so none is left half read behind a failure.
            read = await asyncio.gather(
                *(sweep_frame(session, page, frame) for page, frame in frames), return_exceptions=True
            )
    except TimeoutError:
        log.warning("session %s: the secret sweep did not finish in %ds", session.tag, SWEEP_S)
        raise Unread("the secret sweep did not finish in %ds" % SWEEP_S) from None
    for failure in read:
        if isinstance(failure, BaseException):
            # What the browser said, with any value the session knows masked before the
            # cut, as a reply's error is.
            why = log_line(session.scrub(str(failure)))
            log.warning("session %s: the sweep of its fields failed: %s", session.tag, why)
            raise Unread(str(failure)) from None
    session.unswept = False


async def sweep_frame(session, page, frame):
    """sweep() for one frame. A document that went with a load is read again as the
    one that came. A frame that is gone is done."""
    for attempt in range(1, SWEEP_TRIES + 1):
        try:
            await read_fields(session, page, frame)
            return
        except Unread:
            raise
        except Exception as exc:
            if page.is_closed() or frame.is_detached():
                return
            if attempt == SWEEP_TRIES:
                raise Unread("a frame's fields could not be read: %s" % log_line(exc)) from None
            await asyncio.sleep(SWEEP_RETRY_S)


# The most filled text fields of one frame that are read for what a person
# typed. A frame with more fails its sweep, as one with too many secrets does.
TEXT_MAX = 500


# The fields of one frame that hold text and are not in known, or null when
# there are more than max: every input that takes text and every textarea, a
# password field left out, since SWEEP_JS finds those.
TEXT_JS = """([known, max]) => {
  const plain = new Set(["hidden", "checkbox", "radio", "button", "submit", "reset", "image", "file",
                         "range", "color", "password"]);
  const seen = new Set(known);
  const found = [];
  const walk = (root) => {
    for (const e of root.querySelectorAll("*")) {
      const field = e.localName === "input" ? !plain.has(e.type) : e.localName === "textarea";
      if (field && e.value && !seen.has(e)) found.push(e);
      if (e.shadowRoot) walk(e.shadowRoot);
    }
  };
  walk(document);
  return found.length > max ? null : found;
}"""


# The field to watch for an element that has the focus: the element itself when
# it is a field that takes text (TEXT_JS's fields, and a password field), the
# outermost editable element around it when the page made it editable, else null.
FIELD_OF_JS = """e => {
  if (e.localName === "textarea" || (e.localName === "input"
      && !["hidden", "checkbox", "radio", "button", "submit", "reset", "image", "file", "range", "color"]
           .includes(e.type))) return e;
  if (!e.isContentEditable) return null;
  while (e.parentElement && e.parentElement.isContentEditable) e = e.parentElement;
  return e;
}"""


# Whether the field given still has the focus, in a document that has it.
FOCUSED_JS = """field => {
  if (!document.hasFocus()) return false;
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  return !!e && (e === field || (field.isContentEditable && field.contains(e)));
}"""


def watch(session, page, frame, field, typed):
    """Watch field, an element of frame, from now on: the session masks it as a field,
    and every sweep reads it again. typed says it is known only because a person
    typed into it or the agent pasted into it, where a sweep found the rest as a
    secret's field."""
    session.fields.append((page, field, frame is page.main_frame))
    session.swept_fields.append((frame, field, typed))


async def elements(handle, what):
    """The elements of the array handle refers to. Raises Unread, naming what, when it
    is null: the frame held too many."""
    fields = [prop.as_element() for prop in (await handle.get_properties()).values()]
    if not fields and await handle.evaluate("found => found === null"):
        raise Unread("a frame holds more than %s" % what)
    return [field for field in fields if field is not None]


async def read_fields(session, page, frame):
    """Watch the fields of frame that SWEEP_JS finds, and any that holds what a person
    typed, and mask what each watched field of it holds."""
    known = await watched_in(session, frame)
    loose = [e[1] for e in session.swept_fields if e[0] is frame and e[2]]
    secret = [handle for handle in known if all(handle is not h for h in loose)]
    found = await frame.evaluate_handle(SWEEP_JS, [secret, FIELDS_MAX])
    try:
        fields = await elements(found, "%d password or code fields" % FIELDS_MAX)
        # A field watched as one a person typed into, and now found to be a
        # secret's, is a secret's from here on.
        at = await frame.evaluate(INDEX_JS, [fields, loose]) if fields and loose else [-1] * len(fields)
        for field, i in zip(fields, at, strict=True):
            if i < 0:
                watch(session, page, frame, field, False)
                known.append(field)
                continue
            session.swept_fields = [
                (f, h, typed and h is not loose[i]) for f, h, typed in session.swept_fields
            ]
            await field.dispose()
    finally:
        with contextlib.suppress(Exception):
            await found.dispose()
    await watch_typed(session, page, frame, known)
    loose = [e[1] for e in session.swept_fields if e[0] is frame and e[2]]
    for handle, value in zip(known, await frame.evaluate(VALUES_JS, known) if known else (), strict=True):
        typed = any(handle is h for h in loose)
        hide_typed(session, value, typed)
        # An editable field's text is read back a line at a time.
        for line in value.split("\n") if isinstance(value, str) and "\n" in value else ():
            hide_typed(session, line.strip(), typed)


# Where each of the first list's elements is in the second, or -1.
INDEX_JS = "([found, known]) => found.map(e => known.indexOf(e))"


def document_url(frame):
    """The address of frame's document with no fragment, or "" when it has none to go by."""
    url = urldefrag(frame.url or "")[0]
    return url if url.startswith(("http://", "https://")) else ""


async def watch_typed(session, page, frame, known):
    """Watch every text field of frame, not in known, that may hold what a person typed
    in this session, and add it to known. A view watches the field a person
    types into as they type (watch_focus). This finds the same field again in
    a document that came later, with the value the browser put back into it
    after a reload or a step back, before the agent can read or edit it.

    Two things say a field may hold it. Its value holds something the person
    typed. Or its document is at an address the person typed on
    (Session.typed_urls): then every filled text field of it is watched,
    whatever it holds. A value does not always say. One digit of a code typed
    into a box of its own is too short for any mask, and the browser puts it
    back into a new element like any other."""
    theirs = swept.get(session.id) or ()
    here = document_url(frame) in session.typed_urls
    if not theirs and not here:
        return
    found = await frame.evaluate_handle(TEXT_JS, [known, TEXT_MAX])
    try:
        values = await found.evaluate("found => found && found.map(e => e.value)")
        if values is None:
            raise Unread("a frame holds more than %d filled text fields" % TEXT_MAX)
        for i, value in enumerate(values):
            if here or (isinstance(value, str) and any(typed in value for typed in theirs)):
                field = (await found.evaluate_handle("(found, i) => found[i]", i)).as_element()
                if field is not None:
                    watch(session, page, frame, field, True)
                    known.append(field)
    finally:
        with contextlib.suppress(Exception):
            await found.dispose()


async def watch_focus(session, page, person=True):
    """Watch the field of page that has the focus, which a person is about to type
    into: the session masks its whole value as a field's from here on, whatever
    the person, the page or the agent later makes of it. Masking the run that
    was typed is not enough. An agent that deletes one character of the field
    reads the rest of it, which is no value any mask knows.

    A field is an input that takes text or a textarea, or the outermost element
    around the focus that the page made editable, whose text is masked whole
    (Session.mask_fields). Nothing is watched when the focus is in neither, and
    typing there is masked by its runs alone (Typed).

    With person, which is a view relaying a person's own key, the address of
    the field's document is kept as one the person typed on
    (Session.typed_urls). The agent's paste watches its field and keeps no
    address.

    Returns (the frame, the watched field) that has the focus, for
    still_focused() to ask again cheaply, or None."""
    frame = await clipboard.focused_frame(page)
    focus = await frame.evaluate_handle(clipboard.FOCUS_JS)
    try:
        if focus.as_element() is None:
            return None
        found = await focus.evaluate_handle(FIELD_OF_JS)
    finally:
        with contextlib.suppress(Exception):
            await focus.dispose()
    field = found.as_element()
    if field is None:
        with contextlib.suppress(Exception):
            await found.dispose()
        return None
    if person and document_url(frame):
        session.typed_urls.add(document_url(frame))
    known = await watched_in(session, frame)
    at = await frame.evaluate("([e, known]) => known.indexOf(e)", [field, known]) if known else -1
    if at >= 0:
        await field.dispose()
        return frame, known[at]
    watch(session, page, frame, field, True)
    return frame, field


async def still_focused(focus):
    """Whether (frame, field), as watch_focus returned it, is still where the next key goes."""
    if focus is None:
        return False
    frame, field = focus
    try:
        return bool(await frame.evaluate(FOCUSED_JS, field))
    except Exception:  # its document went, or it could not be asked: look again
        return False


async def watched_in(session, frame):
    """The fields of frame the sweep watches, each still there to be asked. One whose
    document is gone is forgotten, by the sweep and by the session. A field
    that fails to answer for any other reason is kept and fails the sweep: a
    person's field dropped from the sweep's list alone would be left as one
    the agent filled, and end a handoff for showing what the person typed."""
    watched = [e for e in session.swept_fields if e[0] is frame]
    live = await asyncio.gather(*(answers(e[1]) for e in watched))
    gone = [e[1] for e, there in zip(watched, live, strict=True) if not there]
    if gone:
        session.swept_fields = [e for e in session.swept_fields if all(e[1] is not h for h in gone)]
        session.fields = [e for e in session.fields if all(e[1] is not h for h in gone)]
    return [e[1] for e, there in zip(watched, live, strict=True) if there]


# What Playwright says of a handle whose document went with a load, or whose
# tab closed (read off the browser in the image). Any other failure passes.
GONE = ("context was destroyed", "has been closed", "detached")


async def answers(handle):
    """Whether a watched field's document is still there to be asked. Raises when the
    field could not be asked for another reason."""
    try:
        return bool(await handle.evaluate("e => true"))
    except Exception as exc:
        if any(sign in str(exc).lower() for sign in GONE):
            return False
        raise


def hide_typed(session, value, typed=False):
    """Mask value, which a person typed, in everything the session sends back. A value
    shorter than SECRET_MIN, or of spaces alone, cannot be masked without masking
    ordinary text. typed says it is known only from the person's keys, where a
    sweep read the rest from a secret's field (Session.typed)."""
    if not isinstance(value, str) or len(value) < SECRET_MIN or not value.strip():
        return
    if value not in session.secrets:
        swept.setdefault(session.id, set()).add(value)
    session.hide(value, typed)


# The longest run of typing kept as one value. A longer one is masked in pieces.
TYPED_RUN_MAX = 2000


# The most values one view masks as typed. Each is a list of forms every reply
# is searched for, so past it the view passes on no more typing.
TYPED_MAX = 400


class Typed:
    """What a person types through a view, masked as the sweep masks a password.

    The sweep finds a secret by its field, and a page can give it a field that
    reads as no secret's: one with no name, or one switched to show its text
    before the sweep first saw it. A view that relays the person's keys knows
    what they typed whatever the field is, so every run of typing and every
    paste is masked too, at SECRET_MIN characters and more. The agent then
    reads [secret] where the person typed a user name or a search as well.

    The view also has the field the person types into watched, before each
    character (watch_focus), so that the field's whole value stays masked when
    it is edited later, and a field the page moves the focus to mid-run is
    watched too.

    A run is the characters typed between two inputs that may move to another
    field: a click, Tab, Enter, Escape, a chord, or a move up or down. It is
    masked as it was sent, and as the field would hold it after the edits that
    can be followed from the keys: Backspace, Delete, and the caret's moves
    left, right, to the start and to the end. A caret moved by a click is not
    followed, so a value typed in pieces around clicks is masked piece by
    piece, and a piece shorter than SECRET_MIN is not.
    """

    def __init__(self, session):
        self.session = session
        self.run = ""  # the characters typed since the last end(), as they were sent
        self.text = ""  # the same with the edits applied, as the field would hold them
        self.caret = 0  # where in text the next character goes
        self.cut = False  # the last key deleted: a run of deletions is masked once
        self.count = 0  # the values masked

    def room(self):
        """Whether more typing can be masked. A view drops what is typed when not."""
        return self.count < TYPED_MAX

    def insert(self, text):
        """The person typed, or pasted, text at the caret."""
        if len(self.run) + len(text) > TYPED_RUN_MAX:
            self.end()
        self.run += text
        self.text = self.text[: self.caret] + text + self.text[self.caret :]
        self.caret += len(text)
        self.cut = False

    def paste(self, text):
        """A paste is masked whole as well, wherever in a run it lands."""
        self.hide(text)
        self.insert(text)

    def key(self, name, shift=False):
        """The person pressed the key name, one that types no character."""
        if shift or name not in ("Backspace", "Delete", "ArrowLeft", "ArrowRight", "Home", "End"):
            # With Shift a move selects, and what is typed next replaces it.
            self.end()
        elif name in ("Backspace", "Delete"):
            if not self.cut:
                self.mark()
            self.cut = True
            at = self.caret - 1 if name == "Backspace" else self.caret
            if 0 <= at < len(self.text):
                self.text = self.text[:at] + self.text[at + 1 :]
                self.caret = at
        else:
            ends = {"ArrowLeft": self.caret - 1, "ArrowRight": self.caret + 1, "Home": 0}
            self.caret = min(max(ends.get(name, len(self.text)), 0), len(self.text))
            self.cut = False

    def mark(self):
        """Mask the run so far, and leave it open."""
        self.hide(self.run)
        self.hide(self.text)

    def end(self):
        """Mask the run, and start another: the next key may go to another field."""
        self.mark()
        self.run = self.text = ""
        self.caret = 0
        self.cut = False

    def hide(self, value):
        if len(value) >= SECRET_MIN and value.strip() and value not in self.session.secrets:
            self.count += 1
        hide_typed(self.session, value, typed=True)


# session id -> the values masked there as a person's: those a sweep read from a
# field, and each run of typing or paste that a view relayed. Every
# other value in Session.secrets is one the agent typed from its vault.
swept: dict[str, set[str]] = {}


# Why a handoff failed at its end, and what the agent is answered until a sweep succeeds.
UNSWEPT = (
    "the page's fields could not be checked for what the person typed, so the session's pages "
    "are withheld until a check succeeds"
)
