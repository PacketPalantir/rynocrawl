"""A session's own clipboard: copy, cut and paste done by the service, so the
browser's clipboard is never read.

Every session is a context in one browser process, and the browser's clipboard
belongs to the process. Control+c in one session followed by Control+v in
another pasted the first one's text, whichever token each session belonged to.
So the chords that copy, cut and paste never reach the browser as keys, from an
agent's press action or from the live view:

- Copy reads the selected text where the focus is, in whichever frame holds it:
  a field's own selection, or the document's. The press action and the VNC view
  keep the text on the Session, in memory, and it goes with the session. The live
  view sends it to the person's page, for their device's clipboard (own_copy).
- Cut does the same, and then presses Delete when the selection is in something
  that can be edited.
- Paste types the session's own text with insert_text.

Plain text only. The page sees no copy, cut or paste event and no Control+c, x
or v, so a page that handles those itself does nothing. What a page puts on the
browser's clipboard itself, with a copy button, still lands there, and no
session's paste reads it.

run() answers with a sentence of the service's own, which names a count and no
text, so what an agent copies is never in a reply.
"""

import contextlib

from .base import log


# The most characters a session's clipboard holds. A longer selection is not
# copied at all. The same as the live view's paste (live.PASTE_MAX) and as the
# longest text the type action takes.
CLIPBOARD_MAX = 2000


# How many frames deep the focus is followed.
FRAMES_DEEP = 8


# The keys that hold a chord's main modifier. Playwright reads ControlOrMeta as
# Control on Linux. The browser does nothing for Meta there, and the live view
# sends a Mac's Command as Control, so Meta is taken as the person meant it.
MAIN = frozenset({"control", "meta", "controlormeta"})


LETTERS = {"c": "copy", "x": "cut", "v": "paste"}


def chord(key):
    """ "copy", "cut" or "paste" for a key, as Playwright names it, that the browser
    would answer with its clipboard, else None.

    Measured in the image: Control+c, Control+KeyC and Control+Insert copy,
    Control+x and Shift+Delete cut, and Control+v, Control+Shift+v and
    Shift+Insert paste. Any other modifier beside Control or Meta changes
    nothing here: a chord that might reach the browser's clipboard never
    reaches the browser. Numpad0 and NumpadDecimal are Insert and Delete with
    NumLock off.
    """
    if not isinstance(key, str):
        return None
    *held, last = key.split("+")
    mods = {h.lower() for h in held}
    name = last.lower()
    if len(name) == 4 and name.startswith("key"):
        name = name[3]
    if mods & MAIN and name in LETTERS:
        return LETTERS[name]
    if name in ("insert", "numpad0"):
        if "shift" in mods:
            return "paste"
        if mods & MAIN:
            return "copy"
    if name in ("delete", "numpaddecimal") and "shift" in mods:
        return "cut"
    return None


# The element that has the focus, inside open shadow roots too. A frame's
# element when the focus is inside that frame.
FOCUS_JS = """() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  return e;
}"""


# What is selected where the focus is: {password: true} in a password field,
# whose text is never read, else {n, text, editable, around}. around is the
# selection in its place, [the text before it, its own, the text after it], at
# most max characters of each: a field's value, or the text of the document or
# shadow root the selection is in. It is null when that cannot be read. A
# selection longer than max is counted and not returned. A field's selection is its own. Firefox
# gives no selectionStart for a field of some types, an email or a number, and
# its getSelection().toString() reads the focused field's selection, so that
# answers for those.
SELECTED_JS = """(max) => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  const field = !!e && (e.localName === "input" || e.localName === "textarea");
  if (field && e.type === "password") return {password: true};
  const selection = e && e.getRootNode && e.getRootNode().getSelection
    ? e.getRootNode().getSelection() : getSelection();
  let text = null, editable = false, around = null;
  if (field) {
    editable = !e.readOnly && !e.disabled;
    let a = null, b = null;
    try { a = e.selectionStart; b = e.selectionEnd; } catch (_) {}
    if (typeof a === "number" && typeof b === "number") {
      const value = String(e.value);
      text = value.slice(a, b);
      around = [value.slice(Math.max(0, a - max), a), text.slice(0, max), value.slice(b, b + max)];
    }
  } else if (selection && selection.anchorNode) {
    const node = selection.anchorNode;
    const host = node.nodeType === 1 ? node : node.parentElement;
    editable = document.designMode === "on" || !!(host && host.isContentEditable);
  }
  if (text === null) text = selection ? String(selection) : "";
  if (around === null && selection && selection.rangeCount) {
    try {
      const first = selection.getRangeAt(0), last = selection.getRangeAt(selection.rangeCount - 1);
      const root = first.startContainer.getRootNode();
      const all = root.body || root;
      const before = document.createRange(), own = document.createRange(), after = document.createRange();
      before.selectNodeContents(all);
      before.setEnd(first.startContainer, first.startOffset);
      own.setStart(first.startContainer, first.startOffset);
      own.setEnd(last.endContainer, last.endOffset);
      after.selectNodeContents(all);
      after.setStart(last.endContainer, last.endOffset);
      around = [before.toString().slice(-max), own.toString().slice(0, max), after.toString().slice(0, max)];
    } catch (_) {}
  }
  return {n: text.length, text: text.length <= max ? text : "", editable, around};
}"""


def cuts_typed(s, got):
    """Whether the selection got describes holds, or cuts into, something a person
    typed in session s, read in the text around the selection.

    The selected text alone does not say. All of a typed value but its first
    and last character is no value a mask knows, and pasted into a field it
    would be read in clear. So each place the typed value stands in the text
    around the selection is held against where the selection starts and ends.
    A selection whose place cannot be read counts."""
    if not s.typed:
        return False
    around = got.get("around")
    if not isinstance(around, list) or len(around) != 3 or not all(isinstance(t, str) for t in around):
        return True
    before, own, after = around
    text, start, end = before + own + after, len(before), len(before) + len(own)
    for value in s.typed:
        at = text.find(value)
        while at >= 0:
            if at < end and at + len(value) > start:
                return True
            at = text.find(value, at + 1)
    return False


async def focused_frame(page):
    """The frame of page that holds the focus: the main frame, or the frame inside
    it whose element has it, as deep as that goes."""
    frame = page.main_frame
    for _ in range(FRAMES_DEEP):
        handle = await frame.evaluate_handle(FOCUS_JS)
        try:
            element = handle.as_element()
            inner = await element.content_frame() if element is not None else None
        finally:
            with contextlib.suppress(Exception):
                await handle.dispose()
        if inner is None:
            break
        frame = inner
    return frame


def count(n):
    return "%d character%s" % (n, "" if n == 1 else "s")


async def refusal(s, page, got, did, person=False):
    """Why what SELECTED_JS read is not kept, or None when it is.

    Nothing is copied from a password field, or from a page that shows a secret
    typed in this session. A screenshot is refused by the same rule. A part of
    a secret pasted into another field would otherwise be read from the next
    snapshot in clear, since the masks know the whole value only.

    What a person typed through a handoff's view is masked for the agent as a
    secret is (handoff.Typed), and may be a search or a name that the page says
    back in its text. It bars the agent's copy while it shows in clear in a
    form field, which is Session.shows_secret's rule for a screenshot too, and
    when the selection itself holds or cuts into it where the page says it
    (cuts_typed). Other text of such a page is the agent's to copy.
    person says the copy is that person's own, in the view. What they typed is
    on the page wherever they typed it, so it is no bar to their copy at all:
    the view masks what they then paste.
    """
    if got.get("password"):
        return "the selection is in a password field, so nothing was %s" % did
    n, text = got.get("n", 0), got.get("text", "")
    if not n:
        return "nothing is selected, so nothing was %s" % did
    if n > CLIPBOARD_MAX or not isinstance(text, str) or len(text) != n:
        return "the selection is %s, more than the %d a session's clipboard holds, so nothing was %s" % (
            count(n),
            CLIPBOARD_MAX,
            did,
        )
    if not person and cuts_typed(s, got):
        log.info("session %s: a copy was refused: the selection holds what a person typed", s.tag)
        return (
            "the selection holds, or cuts into, text a person typed in this session, so nothing "
            "was %s. Other text on the page can be" % did
        )
    if s.scrub(text, False) != text or await s.shows_secret(page, person):
        log.info("session %s: a copy was refused: the page shows a secret", s.tag)
        return (
            "a secret typed in this session can be seen on this page, so nothing was %s. Copying "
            "works again once the page no longer shows it" % did
        )
    return None


async def taken(s, page, cut, person, where):
    """What is selected on page, and with cut removed from a field that can be
    edited: (text, sentence). text is None when the copy is refused. where
    names the clipboard it goes to, for the sentence, which carries no text of
    the page's."""
    did = "cut" if cut else "copied"
    frame = await focused_frame(page)
    got = await frame.evaluate(SELECTED_JS, CLIPBOARD_MAX)
    why = await refusal(s, page, got, did, person)
    if why is not None:
        return None, why
    kept = "%s to %s" % (count(got["n"]), where)
    if cut and not got.get("editable"):
        return got["text"], "copied %s; the selection is not in a field, so it stays" % kept
    if cut:
        # A real key, so the page hears the same input events as when a person
        # deletes a selection.
        await page.keyboard.press("Delete")
    return got["text"], "%s %s" % (did, kept)


async def copy(s, page, cut=False, person=False):
    """Keep what is selected on page as the session's clipboard, and with cut remove
    it from a field that can be edited. What happened, as a sentence with no
    text of the page's in it."""
    text, said = await taken(s, page, cut, person, "this session's own clipboard")
    if text is not None:
        s.clipboard = text
    return said


async def own_copy(s, page, cut=False, person=True):
    """A person's copy or cut in a handoff's live view, for their own device's
    clipboard: (text, sentence), text None when refused. The refusals are the
    session clipboard's, so nothing the agent typed as a secret leaves this
    way. The session's clipboard is left as it is. person off, for a view
    claimed from the agent's own address, keeps the copy to the agent's rule:
    what a person typed bars it as it bars the agent's."""
    return await taken(s, page, cut, person, "your own clipboard")


async def paste(s, page):
    """Type the session's clipboard where the focus is. What happened, as a sentence
    with no text of the page's in it. Text that holds what a person typed is
    pasted like any other: the field it lands in is then one the sweep watches."""
    text = s.clipboard
    if not text:
        return "this session's clipboard is empty, so nothing was pasted"
    if s.scrub(text, False) != text:
        # Copied before the value was typed as a secret, or before a later sweep read
        # it from a secret's field.
        s.clipboard = ""
        log.info("session %s: a paste was refused: the clipboard held a secret", s.tag)
        return (
            "this session's clipboard held a secret typed in this session, so it was emptied and "
            "nothing was pasted"
        )
    await page.keyboard.insert_text(text)
    return PASTED + "%s from this session's own clipboard" % count(len(text))


# How paste()'s sentence starts when the text went into the page.
PASTED = "pasted "


async def run(s, page, op, person=False):
    """Do op, one of chord()'s answers, on page for session s. person says a person
    asked, through a handoff's view, where the agent's press action otherwise did."""
    if op == "paste":
        return await paste(s, page)
    return await copy(s, page, cut=op == "cut", person=person)
