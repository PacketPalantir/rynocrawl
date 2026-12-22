"""What a session masks in its replies: the forms a typed secret can come back in,
the page scripts that ask a field what it shows, and the reading of a snapshot's
lines for the fields a secret was typed into.
"""

import json
import re
import string
from urllib.parse import quote, quote_plus

from . import session_scan


# What a screenshot could show, as [the page's text, what its fields hold]:
# every frame's text, and beside it the value of every field that is not a
# password field and the text of everything the page made editable, inside
# open shadow roots too. Read in the page, compared here, so the secrets
# themselves are never handed to a page or a frame. A closed shadow root cannot
# be read from the page; shows_secret also reads the aria snapshot, which is
# the browser's own view of what is shown.
SHOWN_JS = """() => {
  const text = [document.body ? document.body.innerText : ""], fields = [];
  const walk = (root) => {
    for (const e of root.querySelectorAll("*")) {
      if ((e.localName === "input" || e.localName === "textarea")
          && e.type !== "password" && e.type !== "hidden") fields.push(e.value);
      else if (e.isContentEditable && !(e.parentElement && e.parentElement.isContentEditable))
        fields.push(e.innerText || e.textContent || "");
      if (e.shadowRoot) {
        text.push(e.shadowRoot.textContent || "");
        walk(e.shadowRoot);
      }
    }
  };
  walk(document);
  return [text.join("\\n"), fields.join("\\n")];
}"""


SHOWS_DOTS_JS = "e => e.localName === 'input' && e.type === 'password'"


# Whether an element is a form field that shows what it holds: a field that is
# not a password field, or something the page made editable.
CLEAR_FIELD_JS = """e => e.localName === "textarea" || e.isContentEditable
  || (e.localName === "input" && e.type !== "password")"""


SNAPSHOT_REF = re.compile(r"\[ref=([A-Za-z0-9_-]{1,24})\]")


# A field a concealed value was typed into is masked by what it is, whatever its
# value has become: a page reformats a card number, upper-cases a code or cuts a
# value at maxlength, and no list of forms holds those. FIELD_JS reads one such
# field: whether it shows dots, whether it holds anything, and whether its line
# in a snapshot may have a role that is no field's: 1 when it names a role of
# its own, 2 when it is an element the page made editable, whose text is its
# own and its children's.
FIELD_JS = """e => e.isConnected
  ? [e.localName === "input" && e.type === "password",
     e.isContentEditable ? !!(e.textContent || "").trim() : !!e.value,
     e.isContentEditable ? 2 : (e.hasAttribute("role") ? 1 : 0)]
  : null"""


# Whether an element is the field given (1), or is an editable field's root or
# inside it (2), else 0.
IS_FIELD_JS = """(e, field) => field.isContentEditable
  ? (e === field || field.contains(e) ? 2 : 0)
  : (e === field ? 1 : 0)"""


# The roles a snapshot gives a field's line.
FIELD_ROLES = ("textbox", "searchbox", "spinbutton", "combobox")


# How many snapshot lines are asked whether they are such a field, those that
# show a concealed field's text first (shown_weights). Past it, a line that
# could be one is masked unasked: one with a field's role, and one that shows
# a concealed field's text, with the lines under it when it has no value.
FIELD_LINES_MAX = 200


# What a concealed field shows, read to match it to its lines in a snapshot:
# an editable element's text, as rendered and as written, or a field's value.
# Nothing of a field that shows dots, whose line shows none of it.
FIELD_TEXT_JS = """(e, most) => (e.localName === "input" && e.type === "password")
  ? []
  : (e.isContentEditable ? [e.innerText || "", e.textContent || ""] : [e.value || ""])
      .map(t => t.slice(0, most))"""


# The most of a field's text read for that. A longer one is matched by its start.
FIELD_TEXT_MAX = 16384


# A ref starts with its frame's number, when the frame has one. The main frame
# has none in a tab's first document, and has one of its own in a document
# that came later. So the main frame's part is read off the first line of the
# snapshot that has a ref, which is always the main frame's (field_lines).
# A ref is only ever read from a line's own attributes, as line_parts() parses
# them: a name is the page's to write, and "[ref=f9e1]" in one is text.
FRAME_REF = re.compile(r"f[0-9]+e")


def frame_of(ref):
    """The frame part of a ref: "f2" of f2e5, and "" of e5."""
    found = FRAME_REF.match(ref)
    return found.group(0)[:-1] if found else ""


# How many snapshot lines are read for fields between two looks at whether the
# reply still wants them.
FIELD_LINES_STEP = 256


def field_lines(text, stop, bare=False):
    """(a snapshot's lines, [(index, field_line)] for each that has one, with bare
    [(index, bare_line)] for each that has one, the frame part of the main
    frame's refs). Run in a thread: it reads every line, and raises
    session_scan.Stopped once stop, an event, is set."""
    lines = text.split("\n")
    found: list[tuple[int, tuple[str, str, int]]] = []
    under: list[tuple[int, tuple[str, str, int]]] = []
    top = None
    for i, raw in enumerate(lines):
        if not i % FIELD_LINES_STEP and stop.is_set():
            raise session_scan.Stopped
        if top is None:
            # The first line with a ref of its own is the main frame's.
            parts = line_parts(raw)
            if parts is not None:
                top = frame_of(parts[1])
        field = field_line(raw)
        if field is not None:
            found.append((i, field))
        elif bare:
            field = bare_line(raw)
            if field is not None:
                under.append((i, field))
    return lines, found, under, top or ""


def indent(raw):
    return len(raw) - len(raw.lstrip(" "))


def spaced(text):
    """text with each run of spaces and line ends as one space, as a snapshot shows text."""
    return " ".join(text.split())


def shown_text(value):
    """A snapshot's value or name as the page wrote it: one in JSON's quotes unquoted."""
    value = value.strip()
    if len(value) > 1 and value[0] == value[-1] == '"':
        try:
            found = json.loads(value)
        except ValueError:
            return value
        return found if isinstance(found, str) else value
    return value


def line_words(raw):
    """The text a snapshot line shows of the page: its name and its value. A /property's
    line, such as a link's /url, shows none. A line that does not parse is all text."""
    item = session_scan.ITEM.match(raw)
    if item is None:
        return [raw]
    rest = item.group(2)
    quoted = session_scan.QUOTED_KEY.match(rest)
    key, after = (quoted.group(1).replace("''", "'"), quoted.group(2)) if quoted else (rest, None)
    parts = session_scan.KEY.match(key)
    if parts is None:
        return [rest]
    role, name, _, tail = parts.groups()
    if role.startswith("/"):
        return []
    words = [shown_text('"%s"' % name)] if name else []
    value = (after if after is not None else tail).strip()
    if value.startswith(":") and value[1:].strip():
        words.append(shown_text(value[1:]))
    return words


def shown_weights(lines, wanted, bare_from, texts, stop):
    """For each wanted line, how much of a concealed field's text it shows, or 0 when it
    shows something else. A field's line is its value; a bare line, the first
    wanted at bare_from, is every word on the lines under it. texts are the
    fields' texts, spaced(). Run in a thread: it can read most of a long
    snapshot's lines, and raises session_scan.Stopped once stop is set."""
    if not texts:
        return [0] * len(wanted)
    read = 0

    def looked():
        nonlocal read
        read += 1
        if not read % FIELD_LINES_STEP and stop.is_set():
            raise session_scan.Stopped

    def theirs(word):
        word = spaced(word)
        return word, not word or any(word in text for text in texts)

    weights = []
    for k, (i, f) in enumerate(wanted):
        looked()
        if k < bare_from:
            word, inside = theirs(shown_text(lines[i][f[2] :]))
            weights.append(len(word) if word and inside else 0)
            continue
        weight, under = 0, i + 1
        while under < len(lines) and lines[under].strip() and indent(lines[under]) > indent(lines[i]):
            looked()
            words = [theirs(w) for w in line_words(lines[under])]
            if not all(inside for _, inside in words):
                weight = 0
                break
            weight += sum(len(word) for word, _ in words)
            under += 1
        weights.append(weight)
    return weights


def fields_masked(lines, wanted, hits):
    """The snapshot with the value of each wanted line that is a hit as [secret]. A hit
    of 2 is an editable field's line, whose text is in the lines under it as
    well: those go, and the line says [secret] for all of them. Run in a
    thread: wanted can be most of a long snapshot's lines."""
    gone = set()
    for (i, f), hit in zip(wanted, hits, strict=True):
        if not hit:
            continue
        head = lines[i][: f[2]].rstrip(" ")
        lines[i] = head + ("" if head.endswith(":") else ":") + " [secret]"
        if hit == 2:
            under = i + 1
            while under < len(lines) and lines[under].strip() and indent(lines[under]) > indent(lines[i]):
                gone.add(under)
                under += 1
    return "\n".join(raw for i, raw in enumerate(lines) if i not in gone)


def line_parts(raw):
    """(role, ref, what follows the key) of a snapshot line that has a ref, else None."""
    item = session_scan.ITEM.match(raw)
    if item is None:
        return None
    rest = item.group(2)
    quoted = session_scan.QUOTED_KEY.match(rest)
    key, after = (quoted.group(1), quoted.group(2)) if quoted else (rest, None)
    parts = session_scan.KEY.match(key)
    if parts is None:
        return None
    role, _, attrs, tail = parts.groups()
    ref = SNAPSHOT_REF.search(attrs)
    if ref is None:
        return None
    return role, ref.group(1), after if after is not None else tail


def field_line(raw):
    """(role, ref, where the value starts) of a snapshot line that has a ref and a value, else None."""
    parts = line_parts(raw)
    if parts is None:
        return None
    role, ref, value = parts
    if not value.startswith(":") or not value[1:].strip():
        return None
    return role, ref, len(raw) - len(value) + 1


def bare_line(raw):
    """(role, ref, the line's length) of a snapshot line that has a ref and no value, such
    as "- generic [ref=e2]:" with its text in the lines under it, else None."""
    parts = line_parts(raw)
    if parts is None or parts[2].strip() not in ("", ":"):
        return None
    return parts[0], parts[1], len(raw)


# The forms a typed secret can come back in. Each set is what Firefox leaves
# unencoded, read off the wire and off page.url by tests/session_many_test.py:
# a form field keeps only * - . _ and sends a space as +; a query or a fragment
# set by script encodes only a space, " < > and `; a path encodes { } ^ as well
# and turns a backslash into a slash. The others are what a page's own script or
# its server is likely to write: encodeURIComponent, and everything encoded.
QUERY_SAFE = "".join(c for c in string.punctuation if c not in '"<>`')


PATH_SAFE = "".join(c for c in QUERY_SAFE if c not in "{}^")


COMPONENT_SAFE = "-_.!~*'()"


def lower_hex(text):
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), text)


def secret_forms(value):
    """The forms of value a reply is masked in: as typed, as a URL or a form carries
    it, and each of those as the aria snapshot's YAML escapes it. A page that
    writes the value another way, such as base64, is not masked."""
    urls = {
        value,
        quote_plus(value, safe="*").replace("~", "%7E"),  # a form field, GET or POST
        quote(value, safe="*").replace("~", "%7E"),
        quote(value, safe=QUERY_SAFE),
        quote(value, safe=QUERY_SAFE.replace("'", "")),
        quote(value, safe=PATH_SAFE),
        quote(value.replace("\\", "/"), safe=PATH_SAFE),
        quote(value, safe=COMPONENT_SAFE),
        quote(value, safe=""),
        quote_plus(value),
    }
    urls |= {lower_hex(u) for u in urls}
    forms = set()
    for u in urls:
        # A snapshot value is double-quoted with JSON's escapes. A name is that
        # inside a single-quoted key, where each ' is doubled.
        for text in (u, json.dumps(u)[1:-1], json.dumps(u, ensure_ascii=False)[1:-1]):
            forms.add(text)
            forms.add(text.replace("'", "''"))
    return forms
