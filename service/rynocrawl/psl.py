"""The public suffix list: which part of a host name anyone can register under,
such as co.uk or github.io, so that a site is bbc.co.uk and never co.uk.

The list is the copy the browser carries for its content blocker, or the file
PUBLIC_SUFFIX_FILE names. It follows the list's own rules: the longest
matching rule wins, *.ck matches any one label under ck, !www.ck takes www.ck
back out of a wildcard, and a name no rule matches has its last label as its
suffix.
"""

import contextlib
import functools
import ipaddress
import os
import sys

from camoufox.pkgman import camoufox_path

# base imports this module for registrable_domain, so its names are read when
# used, by which time both modules have loaded.
from . import base

PUBLIC_SUFFIX_FILE = os.environ.get("PUBLIC_SUFFIX_FILE", "")

# Where the browser bundle keeps the list, under camoufox's install directory.
BUNDLED = ("addons", "UBO", "assets", "thirdparties", "publicsuffix.org", "list", "effective_tld_names.dat")


class Missing(Exception):
    """The list cannot be read; the message names the path."""


def list_path():
    """PUBLIC_SUFFIX_FILE, else the list inside the installed browser."""
    if PUBLIC_SUFFIX_FILE:
        return PUBLIC_SUFFIX_FILE
    try:
        # Never download here: a missing browser is the install's failure.
        return os.path.join(camoufox_path(download_if_missing=False), *BUNDLED)
    except Exception as exc:
        raise Missing(
            "the public suffix list is read from the Camoufox browser's bundle, and camoufox "
            "found no browser (%s). Run camoufox fetch, or set PUBLIC_SUFFIX_FILE." % exc
        ) from None


def forms(rule):
    """A rule as written and, for a rule in Unicode, as the punycode a browser sends."""
    out = {rule}
    # A rule the IDNA 2003 codec cannot encode keeps only its Unicode form.
    with contextlib.suppress(UnicodeError):
        out.add(rule.encode("idna").decode("ascii"))
    return out


class Rules:
    def __init__(self, path, lines):
        self.path = path
        self.exact: set[str] = set()
        self.wild: set[str] = set()  # what follows "*."
        self.exceptions: set[str] = set()  # what follows "!"
        for line in lines:
            words = line.split()
            # A rule is the first word of its line; // starts a comment.
            if not words or words[0].startswith("//"):
                continue
            rule = words[0].lower().rstrip(".")
            if rule.startswith("!"):
                self.exceptions |= forms(rule[1:])
            elif rule.startswith("*."):
                self.wild |= forms(rule[2:])
            else:
                self.exact |= forms(rule)
        if not self.exact:
            raise Missing("%s holds no public suffix rules" % path)

    def suffix_labels(self, labels):
        """How many of labels, from the right, are the public suffix."""
        names = [".".join(labels[i:]) for i in range(len(labels))]
        for i, name in enumerate(names):
            if name in self.exceptions:
                return len(labels) - i - 1
        for i, name in enumerate(names):
            if name in self.exact or (i + 1 < len(names) and names[i + 1] in self.wild):
                return len(labels) - i
        return 1


@functools.cache
def rules():
    path = list_path()
    try:
        with open(path, encoding="utf-8") as f:
            return Rules(path, f)
    except OSError as exc:
        raise Missing("cannot read the public suffix list at %s: %s" % (path, exc.strerror)) from None


def split_host(host):
    """host's labels, or None where the list does not apply: an IP literal, or a name with an empty label."""
    host = host.rstrip(".").lower()
    if not host or ":" in host:
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    labels = host.split(".")
    return None if "" in labels else labels


@functools.lru_cache(maxsize=4096)
def registrable(host):
    """The registrable domain of host: its public suffix and one label more.

    A host that is itself a public suffix, an IP literal or a name with an
    empty label comes back as it is."""
    labels = split_host(host)
    if labels is None:
        return host
    n = rules().suffix_labels(labels)
    return host if n >= len(labels) else ".".join(labels[-n - 1 :])


def is_suffix(name):
    """Whether name is itself a public suffix, such as co.uk or github.io."""
    labels = split_host(name)
    return labels is not None and rules().suffix_labels(labels) >= len(labels)


def drop_suffix_jars():
    """Delete the cookie jars named for a public suffix, and return how many.

    Before the list, a site was its host's last two labels, so every .co.uk
    host shared the jar co.uk.json, and every github.io host github.io.json."""
    folder = os.path.join(base.DATA_DIR, "sites")
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return 0
    dropped = 0
    for name in names:
        site, ext = os.path.splitext(name)
        if ext == ".json" and is_suffix(site):
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(folder, name))
                dropped += 1
    return dropped


def start():
    """Load the list, check it, and drop the jars named for a suffix, at the service's start
    and in --smoke. A list that cannot be read, or reads wrongly, exits naming it."""
    try:
        loaded = rules()
    except Missing as exc:
        sys.exit("rynocrawl: %s" % exc)
    got = registrable("a.bbc.co.uk")
    if got != "bbc.co.uk":
        sys.exit("rynocrawl: by the public suffix list at %s, a.bbc.co.uk's site is %s" % (loaded.path, got))
    base.log.info(
        "public suffix list: %s; dropped %d cookie jars named for a public suffix",
        loaded.path,
        drop_suffix_jars(),
    )
