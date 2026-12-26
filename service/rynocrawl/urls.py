"""A URL as the browser reads it, and the refusal of one that Python reads
another way.

Firefox reads a URL by the WHATWG URL standard and urlsplit by RFC 3986, and
the two differ. To Firefox the backslash in http://a.example\\@b.example/ ends
the host, so it loads a.example. To urlsplit the backslash is part of the
userinfo, and the host is b.example.

Every caller shares one browser identity and one exit address. Pacing, a
blocked site's cooldown and the cookie jar protect them, and each is keyed on
a site. The key has to be the site the browser loads, or a caller writes its
way round a gap or a cooldown, and one site's cookies land in another's jar.
So the site is read here (base.registrable_domain), and a URL the two read
differently is refused before any load and any Pacer turn: by the API in
fetch.check_target, and by a session in goto and on_route.

The Guard does not depend on this. It checks the host of each connection the
browser makes.

bare() takes the userinfo out of every URL in a text, for the log. A caller may
load http://user:password@site.example/, and a browser's error can quote the
URL it was given. Each log line that prints an error, a refusal or a URL
prints it through bare(), or through base.log_line, which cuts it after.
"""

import ipaddress
import re
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

import idna

REFUSAL = (
    "the URL's host can be read in more than one way, or is not one a browser loads. "
    "Write the URL plainly: http:// or https://, then the host as a plain name or address, "
    "with no backslash, space or escape in it"
)

# C0 controls and the space, which the browser strips from a URL's ends.
EDGES = "".join(chr(c) for c in range(0x21))
# Tab, LF and CR, which the browser removes wherever they are.
REMOVED = str.maketrans("", "", "\t\n\r")
SCHEME = re.compile(r"(https?):", re.I)
# What no host holds once it is read: the standard's forbidden domain code points.
FORBIDDEN = re.compile(r'[\x00-\x20"#%/:<>?@\[\\\]^|\x7f]')
# A last label that makes the browser read the whole host as an IPv4 address.
NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*")
PORTS = {"http": 80, "https": 443}

# A URL's start in a text, and what follows up to the end of its authority:
# (the scheme, its colon and its slashes, the authority). The slashes may be
# backslashes, and the colon and slashes escapes, as in a URL that stands in
# another URL's query, escaped any number of times. Common schemes are found
# with no slashes too, as the browser reads them. The authority ends at a
# slash, a ?, a #, their escapes, a space or a quote. A backslash does not end
# it: urlsplit reads the userinfo on past one.
PERCENT = r"%(?:25)*"
STARTS = re.compile(
    r"((?:[a-z][a-z0-9+.-]{0,20}(?::|%s3a)(?:[/\\]|%s(?:2f|5c))+)|(?:https?|wss?|ftp):)"
    r"((?:(?![/?#\s\"'<>`]|%s(?:2f|3f|23)).)*)" % (PERCENT, PERCENT, PERCENT),
    re.I,
)
# The @ that ends a URL's userinfo, written out or escaped.
AT = re.compile(PERCENT + "40|@", re.I)


class Seen(NamedTuple):
    """A URL as the browser reads it. host is lower case, in ASCII, without the
    dots at its end, and an IPv6 address has no brackets. port is the scheme's
    own when the URL names none. path is as written, from its first slash."""

    host: str
    port: int
    path: str
    query: str


def read(url):
    """url as the browser reads it, or None when it reads no http or https page in it.

    A backslash before the query is a slash. Any number of slashes may follow
    the scheme, none included. The host is what follows the last @ before the
    first slash, read by host_of()."""
    url = url.strip(EDGES).translate(REMOVED)
    found = SCHEME.match(url)
    if found is None:
        return None
    rest = url[found.end() :]
    cut = re.search(r"[?#]", rest)
    head, tail = (rest[: cut.start()], rest[cut.start() :]) if cut else (rest, "")
    authority, slash, path = head.replace("\\", "/").lstrip("/").partition("/")
    where = authority.rpartition("@")[2]
    if where.startswith("["):
        name, bracket, port = where[1:].partition("]")
        if not bracket or (port and not port.startswith(":")):
            return None
        host, port = address6(name), port[1:]
    else:
        name, _, port = where.partition(":")
        host = host_of(name)
    if host is None or (port and not (port.isascii() and port.isdigit() and int(port) < 65536)):
        return None
    query = tail[1:].partition("#")[0] if tail.startswith("?") else ""
    return Seen(host, int(port) if port else PORTS[found[1].lower()], slash + path, query)


def host_of(name):
    """name as the browser reads a host: its escapes decoded, letters outside ASCII
    in their xn-- form, and a number as the IPv4 address it stands for. None for
    a name the browser takes no host from."""
    if "%" in name:
        try:
            name = unquote(name, errors="strict")
        except UnicodeDecodeError:
            return None
    if not name.isascii():
        name = to_ascii(name)
        if name is None:
            return None
    name = name.lower()
    if not name or FORBIDDEN.search(name):
        return None
    labels = name.split(".")
    if len(labels) > 1 and not labels[-1]:
        labels.pop()
    if NUMBER.fullmatch(labels[-1]):
        return address4(labels)
    return name.rstrip(".") or None


def to_ascii(name):
    """A name with letters outside ASCII as the browser sends it: mapped by UTS 46,
    with no transitional mapping, then each such label in Punycode. Python's own
    idna codec follows the older IDNA 2003, which writes a sharp s as ss and
    leaves a letter newer than Unicode 3.2 unmapped. None for a name UTS 46 refuses."""
    try:
        labels = idna.uts46_remap(name, std3_rules=False, transitional=False).split(".")
        for i, label in enumerate(labels):
            if label.isascii():
                continue
            idna.check_initial_combiner(label)
            idna.check_bidi(label)
            if any(c in "‌‍" and not idna.valid_contextj(label, at) for at, c in enumerate(label)):
                return None
            labels[i] = "xn--" + label.encode("punycode").decode("ascii")
    except (idna.IDNAError, UnicodeError, ValueError):
        return None
    return ".".join(labels)


def address4(labels):
    """The IPv4 address a host ending in a number stands for to the browser, or
    None when it is none. Each part is decimal, octal after a 0, or hex after
    0x, and the last one fills the bytes the others leave: 127.1 is 127.0.0.1."""
    if len(labels) > 4:
        return None
    numbers = []
    for label in labels:
        try:
            if not NUMBER.fullmatch(label):  # int() also takes a sign and underscores
                return None
            if label.startswith("0x"):
                numbers.append(int(label[2:] or "0", 16))
            elif label.startswith("0") and len(label) > 1:
                numbers.append(int(label, 8))
            else:
                numbers.append(int(label))
        except ValueError:
            return None
    last = numbers.pop()
    if any(n > 255 for n in numbers) or last >= 256 ** (4 - len(numbers)):
        return None
    for i, n in enumerate(numbers):
        last += n << (8 * (3 - i))
    return str(ipaddress.IPv4Address(last))


def address6(name):
    """An IPv6 literal, without its brackets, in its short form, or None."""
    if "%" in name:
        return None
    try:
        return ipaddress.IPv6Address(name).compressed
    except ValueError:
        return None


def refusal(url):
    """Why url is refused as one the browser and urlsplit read differently, in
    words that hold none of the URL's, or None.

    None too for a URL urlsplit cannot split or reads as no http or https URL.
    Those are other checks' to refuse (guard.literal_refusal, base.valid_url).

    Refused: a URL the browser reads another host or port in, one it reads no
    host in, and a number that is an IPv4 address to the browser and a name to
    urlsplit, such as 127.1. A name written with escapes or letters outside
    ASCII is one name to both, and passes."""
    try:
        parts = urlsplit(url)
        raw, port = parts.hostname or "", parts.port
    except ValueError:
        return None
    if parts.scheme not in PORTS:
        return None
    seen = read(url)
    if seen is None:
        return REFUSAL
    same = (address6(raw) if ":" in raw else host_of(raw)) == seen.host
    same = same and (port or PORTS[parts.scheme]) == seen.port
    if ":" not in seen.host and NUMBER.fullmatch(seen.host.rpartition(".")[2]):
        # An IPv4 address. Only its plain form is one address to both.
        same = same and raw.removesuffix(".") == seen.host
    return None if same else REFUSAL


def bare(text):
    """text with the userinfo taken out of every URL in it: what stands before the
    last @ of each URL's authority, the @ included, and an escaped @ as well.
    The rest of the text is unchanged, so a log line keeps its words and each
    URL its host."""

    def without(found):
        authority = found.group(2)
        ats = list(AT.finditer(authority))
        return found.group(1) + (authority[ats[-1].end() :] if ats else authority)

    return STARTS.sub(without, text)
