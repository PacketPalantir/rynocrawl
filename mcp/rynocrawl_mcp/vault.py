"""browser_type_secret: one op read of an item in RYNOCRAWL_SECRET_VAULT, and one of its
values typed by the service into a page on the item's own sites. The value never
reaches the model."""

from __future__ import annotations

import json
import subprocess
from urllib.parse import urlsplit

from .errors import ToolError
from .session import render, session_call
from .settings import HOST_RE, ITEM_RE, OP_TIMEOUT, SECRET_MIN, SECRET_VAULT
from .state import _browser, _browser_lock


def vault_item(item):
    """One op process: the item in SECRET_VAULT, values included. No value ever reaches an error."""
    try:
        res = subprocess.run(
            ["op", "item", "get", item, "--vault", SECRET_VAULT, "--reveal", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=OP_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ToolError(
            f"op did not answer within {OP_TIMEOUT} s: a Touch ID prompt went "
            "unanswered. Ask the user to say they are at the machine, then try once "
            "more."
        ) from None
    except OSError as e:
        raise ToolError(f"Could not run op ({e}).") from None
    if res.returncode != 0:
        lines = res.stderr.strip().splitlines()
        why = lines[-1][:200] if lines else f"exit status {res.returncode}"
        hint = (
            f" It is not in the {SECRET_VAULT} vault, and only that vault's items are typed."
            if "isn't an item" in why
            else " An instant failure is usually op's hourly limit on sessions. Do not retry; tell the user."
            if "session" in why.lower()
            else ""
        )
        raise ToolError(f"op could not read item {item}: {why}.{hint}")
    try:
        data = json.loads(res.stdout)
    except ValueError:
        raise ToolError("op answered with something that is not an item.") from None
    if not isinstance(data, dict):
        raise ToolError("op answered with something that is not an item.")
    return data


FIELD_KINDS = {
    "username": lambda f: f.get("purpose") == "USERNAME" or f.get("id") == "username",
    "password": lambda f: f.get("purpose") == "PASSWORD" or f.get("id") in ("password", "credential"),
    "one-time code": lambda f: f.get("type") == "OTP",
}


def item_field(item, field):
    """(label, value, concealed, kind) of the item's field: a kind in FIELD_KINDS, or a label.
    Every value but a username's is concealed. kind is what the service goes by for where the
    value may be typed: password for a password and for any field the vault conceals, code for
    a one-time code, text for the rest. Notes and a value of more than one line are refused."""
    fields = [f for f in item.get("fields") or [] if isinstance(f, dict)]
    want = field.strip().lower()
    match = FIELD_KINDS.get(want, lambda f: str(f.get("label", "")).strip().lower() == want)
    found = [f for f in fields if match(f)]
    title = item.get("title") or "the item"
    if not found:
        labels = ", ".join(sorted({str(f.get("label")) for f in fields if f.get("label")})) or "none"
        raise ToolError(f"{title} has no {field} field. Its fields are: {labels}.")
    f = found[0]
    label = f.get("label") or field
    if f.get("id") == "notesPlain" or f.get("purpose") == "NOTES":
        raise ToolError(
            f"The notes of {title} are never typed: notes are free text, and often hold more than one secret."
        )
    otp = f.get("type") == "OTP"
    value = f.get("totp") if otp else f.get("value")
    if not isinstance(value, str) or not value:
        raise ToolError(
            f"The {label} field of {title} is empty"
            + (", or op returned no current code for it." if otp else ".")
        )
    if value.splitlines() != [value]:
        raise ToolError(
            f"The {label} field of {title} is more than one line. Only a one-line value is typed."
        )
    hidden = f.get("type") == "CONCEALED"
    concealed = not FIELD_KINDS["username"](f) or hidden
    kind = "code" if otp else "password" if hidden or FIELD_KINDS["password"](f) else "text"
    return label, value, concealed, kind


def item_sites(item):
    """The hosts of the item's websites: the only sites its values may be typed into. An
    app's address, such as android-app://, and one that does not parse are passed over."""
    hosts = []
    for u in item.get("urls") or []:
        href = str(u.get("href") or "") if isinstance(u, dict) else ""
        try:
            parts = urlsplit(href if "://" in href else "https://" + href)
        except ValueError:
            continue
        host = parts.hostname if parts.scheme in ("http", "https") else None
        if host and HOST_RE.fullmatch(host) and "." in host and host not in hosts:
            hosts.append(host)
    if not hosts:
        raise ToolError(
            f"{item.get('title') or 'The item'} has no website in 1Password, so there "
            "is no site it may be typed into. Tell the user: its sign-in URL goes on "
            "the item."
        )
    return hosts[:20]


def run_browser_type_secret(a):
    sid = _browser["id"]
    if not sid:
        raise ToolError("No browser session is open in this conversation. Call browser_open first.")
    if not ITEM_RE.fullmatch(a["item"]):
        raise ToolError(
            f"`item` is the UUID of an item in the {SECRET_VAULT} vault: 26 lowercase "
            "letters and digits, not its title."
        )
    item = vault_item(a["item"])
    label, value, concealed, kind = item_field(item, a["field"])
    sites = item_sites(item)
    if concealed and len(value) < SECRET_MIN:
        # Before it joins the masks: masked() would hide it wherever it stands on a page,
        # which garbles the page and shows, by what is missing, what the value is.
        raise ToolError(
            f"The {label} field of {item.get('title') or a['item']} is shorter than {SECRET_MIN} "
            "characters. A concealed value that short cannot be masked without masking ordinary "
            "text, so it is never typed, here or by the service. Nothing was sent. Tell the user."
        )
    body = {
        "ref": a["ref"],
        "text": value,
        "sites": sites,
        "concealed": concealed,
        "kind": kind,
        "submit": a["submit"],
    }
    with _browser_lock:
        # 1Password can wait on a person for a minute, and calls run side by side.
        if _browser["id"] != sid:
            raise ToolError(
                "The browser session changed while 1Password was read, so nothing was typed. "
                "Call browser_snapshot, and choose the field again."
            )
        if concealed and value not in _browser.setdefault("secrets", []):
            _browser["secrets"].append(value)
        out = session_call("type_secret", body)
    shown = " It shows as [secret] in every reply for the rest of this session." if concealed else ""
    return render(
        out,
        a["maxChars"],
        lead=f"Typed the {label} of {item.get('title') or a['item']}, an item for {', '.join(sites)}.{shown}",
    )
