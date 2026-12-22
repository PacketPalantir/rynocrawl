"""What a handoff that cleared a bot wall keeps for the site: the wall's own cookies
go into the site's cookie jar, so a scrape starts cleared. Every other cookie
stays in the session.
"""

import json

from . import psl
from .base import write_site_jar
from .outcomes import WALL_SIGNS


# -- the jar ------------------------------------------------------------------------


# The cookie name prefixes a bot wall's own cookies carry (outcomes.WALL_SIGNS).
WALL_COOKIES = tuple(prefix for _, _, prefixes, _ in WALL_SIGNS for prefix in prefixes)


def wall_cookies(cookies, site):
    """The cookies of site that a bot wall set, from a context's cookies. Everything
    else stays in the session: a login made during a handoff is the person's, and
    a scrape must never load the site as them."""
    return [
        c
        for c in cookies
        if str(c.get("name", "")).startswith(WALL_COOKIES)
        and psl.registrable(str(c.get("domain", "")).lstrip(".").lower()) == site
    ]


def merge_jar(path, cookies):
    """Put cookies into the jar at path, each in place of the one with its name, domain
    and path, and leave the rest of the jar as it was. Run in a thread."""
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}

    def key(c):
        return (c.get("name"), c.get("domain"), c.get("path"))

    new = {key(c) for c in cookies}
    kept = [c for c in state.get("cookies") or [] if isinstance(c, dict) and key(c) not in new]
    state["cookies"] = kept + list(cookies)
    state.setdefault("origins", [])
    write_site_jar(path, state)
