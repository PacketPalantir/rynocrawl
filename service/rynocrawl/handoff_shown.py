"""Whether a tab shows, in clear, a secret the agent typed with type_secret. A view
would carry it to the person's screen. A handoff does not start while one shows
(SHOWN_REFUSAL), and ends as failed when one comes into view.

A view claimed from the address that asked for it may be the agent's own. Such a
view is held to the agent's own screenshot rule for what a person typed before
the claim (Earlier, EARLIER_REFUSAL).
"""

import asyncio
import contextlib
from urllib.parse import unquote, unquote_plus

from .handoff_sweep import swept
from .session_mask import FIELD_JS, secret_forms


# -- the agent's secrets ------------------------------------------------------------


# What a frame shows: its text, and the value of every field that is not a
# password field, inside open shadow roots too (session_mask.SHOWN_JS).
SHOWN_JS = """() => {
  const out = [document.body ? document.body.innerText : ""];
  const walk = (root) => {
    for (const e of root.querySelectorAll("*")) {
      if ((e.localName === "input" || e.localName === "textarea")
          && e.type !== "password" && e.type !== "hidden") out.push(e.value);
      if (e.shadowRoot) {
        out.push(e.shadowRoot.textContent || "");
        walk(e.shadowRoot);
      }
    }
  };
  walk(document);
  return out.join(" ");
}"""


# How long one look at what the tabs show may take.
SHOWN_S = 5


def agent_secrets(session):
    """The values the agent typed into session with type_secret, and not the person's own."""
    theirs = swept.get(session.id, ())
    return [v for v in session.secrets if v not in theirs]


def agent_fields(session):
    """(page, element) of the fields the agent's type_secret filled, and not the ones a
    sweep found for a person."""
    theirs = [e[1] for e in session.swept_fields]
    return [(page, handle) for page, handle, _ in session.fields if all(handle is not h for h in theirs)]


# Whether a field holds something and does not show it as dots (session_mask.FIELD_JS).
UNDOTTED_JS = """e => e.isConnected && !!e.value
  && !(e.localName === "input" && e.type === "password")"""


async def shows_secret(session, strict, chrome=False):
    """Whether a tab of session shows, in clear, a secret the agent typed. A view would
    carry it to the person's screen, and the agent's vault is not the person's
    to read: the screenshot refusal's rule, for a stream of screenshots. It
    shows as its value in what a frame shows, or as a field the agent filled
    that no longer shows dots, which covers a value the page has reformatted.
    With chrome, a view that shows the browser's own window, a tab's address
    and title count too: a form sent by GET puts its fields in the address.

    A frame that cannot be read counts as showing one when strict. Before each
    frame or screen update a view asks strictly, and an unreadable tab holds that
    update back. It then asks again without strict, and only a secret found there
    ends the handoff, since frames come and go with every load. Before a handoff
    starts, the live view is asked strictly and the VNC view, which loads the page
    again, is not.
    """
    values, fields = agent_secrets(session), agent_fields(session)
    if not values and not fields:
        return False
    try:
        async with asyncio.timeout(SHOWN_S):
            if chrome and await tabs_show(session, {f for v in values for f in secret_forms(v)}):
                return True
            return await _shown(session, values, fields, strict)
    except TimeoutError:
        return strict


async def tabs_show(session, forms):
    """Whether a tab's address or title holds one of forms, in a view that shows the
    browser's window. The address is read as the tab holds it and as an address
    bar decodes it. A title that cannot be read is no title shown."""
    if not forms:
        return False
    for page in list(session.tabs):
        if page.is_closed():
            continue
        url = page.url
        shown = [url, unquote(url), unquote_plus(url)]
        with contextlib.suppress(Exception):
            shown.append(await page.title())
        if any(form in text for text in shown for form in forms):
            return True
    return False


async def _shown(session, values, fields, strict):
    # A field the agent's secret went into that holds something and no longer
    # shows dots shows the secret, whatever the page has made of the value: the
    # screenshot refusal's rule (Session.shows_secret). A field whose document
    # is gone shows nothing.
    for page, handle in fields:
        if page.is_closed():
            continue
        with contextlib.suppress(Exception):
            if await handle.evaluate(UNDOTTED_JS):
                return True
    for page in list(session.tabs):
        if page.is_closed():
            continue
        for frame in page.frames:
            if frame.is_detached():
                continue
            try:
                shown = await frame.evaluate(SHOWN_JS)
            except Exception:
                if strict:
                    return True
                continue
            if any(value in (shown or "") for value in values):
                return True
    return False


SHOWN_REFUSAL = (
    "a secret this session's agent typed shows in clear on the page, or in a tab's address or "
    "title where the view shows them, and a handoff would show it to the person"
)


# -- what a person typed before a claim from the agent's own address ----------------


class Earlier:
    """What a session masked as a person's when a view was claimed from the address
    that asked for the handoff: the values the sweeps hid (swept) and the fields
    they watched (Session.swept_fields), as they were at the claim.

    The agent holds the link, and on the person's own machine it shares their
    address, so such a claim may be the agent's. Its view then shows no more of
    these than the agent's own screenshot would (Session.shows_secret, asked
    with only=). What is first typed after the claim is not here. A person at
    that machine is not stopped by new typing of their own.

    Session.shows_secret reads its secrets, typed and scrub() as it reads a
    Session's, and asks of its fields alone."""

    def __init__(self, session):
        theirs = swept.get(session.id, ())
        self.secrets = [v for v in session.secrets if v in theirs]
        self.typed = {v for v in self.secrets if v in session.typed}
        self.fields = [handle for _, handle, _ in session.swept_fields]
        self.masks = sorted({f for v in self.secrets for f in secret_forms(v)}, key=len, reverse=True)
        self.field_masks = sorted(
            {f for v in self.secrets if v not in self.typed for f in secret_forms(v)}, key=len, reverse=True
        )

    @classmethod
    async def at_claim(cls, session):
        """Earlier for session as it stands, less each watched field that holds nothing.
        A field watched while empty, such as a login form's password field that the
        claim's own sweep found, holds nothing a person typed before the claim.
        What goes into it after the claim is no bar to the view. A field that
        cannot be asked is kept."""
        earlier = cls(session)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SHOWN_S):
                kept = await asyncio.gather(*(holds_anything(h) for h in earlier.fields))
                earlier.fields = [h for h, keep in zip(earlier.fields, kept, strict=True) if keep]
        return earlier

    def __bool__(self):
        return bool(self.secrets or self.fields)

    def scrub(self, text, typed=True):
        """text with each of these values as [secret], as Session.scrub() masks it."""
        masks = self.masks if typed else self.field_masks
        if not masks or not isinstance(text, str):
            return text
        for form in masks:
            text = text.replace(form, "[secret]")
        return text


async def holds_anything(field):
    """Whether a watched field holds anything, or could not be asked."""
    try:
        seen = await field.evaluate(FIELD_JS)
    except Exception:
        return True
    return seen is not None and bool(seen[1])


async def shows_earlier(session, earlier, strict, chrome=False):
    """Whether a tab of session shows what a person typed before the claim, by the agent's
    own screenshot rule: a value read from a secret's field anywhere, a typed
    value in clear in a form field, or a field earlier holds that shows what it
    holds. strict and chrome are shows_secret()'s."""
    if not earlier:
        return False
    try:
        async with asyncio.timeout(SHOWN_S):
            if chrome and await tabs_show(session, set(earlier.masks)):
                return True
            for page in list(session.tabs):
                if not page.is_closed() and await session.shows_secret(page, only=earlier, strict=strict):
                    return True
    except TimeoutError:
        return strict
    return False


EARLIER_REFUSAL = (
    "what a person typed earlier in this session shows in clear on the page, and this view, opened "
    "from the agent's own address, would show it to the agent"
)
