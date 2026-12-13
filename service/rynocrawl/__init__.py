"""rynocrawl: a self-hosted browser tier that answers Firecrawl's API.

It began as a drop-in for Firecrawl's playwright-service: the same POST /scrape
and GET /health, driving Camoufox (a Firefox build that presents one
consistent, real-looking fingerprint) instead of stock headless Chromium with a
random user agent. That face stays on PORT; the API and sessions below are the
rest.

Deliberate differences from the stock service:
  - A User-Agent in the request headers is ignored. Overriding it would contradict
    the fingerprint, which is the whole point of the browser.
  - pageStatusCode is the status of the last main-frame document, not the first.
    Bot walls such as DataDome answer 403 with a challenge, solve it in JavaScript
    and navigate to the real page; the first status would report a block for a
    page that loaded.
  - While the page still looks like a challenge, it waits up to CHALLENGE_WAIT_MS
    for the challenge to clear.
  - A site the browser cannot reach at all (a timeout, a reset or refused
    connection) gets a final 504 or 502 instead of an HTTP 500. Firecrawl
    answers a 500 by trying its plain-HTTP fetch engine, which sends the same
    site a second, non-browser request from the same address seconds after
    the browser's and fails the same way. Any other failure (a download, a
    crash) is still a 500, because Firecrawl's PDF path depends on that fallback.
  - No private-address guard on /scrape: its caller decides what to load, and
    may mean a private address. The API and sessions below have the Guard.
  - Rate limits, because every page load comes from one address and a ban there
    lands on everyone behind it. Per registrable domain: one page at a time, and
    a random SITE_GAP_MIN_MS to SITE_GAP_MAX_MS between loads, drawn fresh each
    time, since a fixed interval is a machine's signature. Across all sites:
    GLOBAL_PER_MINUTE loads a minute and GLOBAL_PER_HOUR an hour. A site whose
    page still reads as blocked after the challenge wait is left alone for
    BLOCK_COOLDOWN_S. A request that is cooling down, or would queue longer than
    MAX_QUEUE_MS, is answered 429 at once instead of loading anything. Private
    addresses are exempt.
  - An outcome line per page load of the API's or a session's, so a log store
    can count by site what the walls do:
      outcome site=<registrable domain> result=<passed|cleared|walled|cooling|timeout|error>
              wall=<vendor[+vendor]|-> status=<n|-> via=<api|session> caller=<name> ms=<n>
    cleared is a challenge that cleared within the wait, walled one that did
    not, cooling a request refused during the site's cooldown. wall is a guess
    from the headers, cookie names and frames the page carries (WALL_SIGNS).
    The line holds no path, query or page text.

It behaves like one returning person rather than a fresh robot each time:
  - One identity. CAMOUFOX_IDENTITY "preset:<os>" picks a fingerprint captured
    from a real device, once, and keeps it in DATA_DIR, so every launch and
    restart is the same machine. "synthetic:<os>" generates one per launch.
  - Cookies per site, kept in DATA_DIR, so a site sees a returning visitor
    and the trust its bot wall granted last time. Not for a request that brings
    its own Cookie header, nor for private addresses; a site that blocks us has
    its jar thrown away.
  - Input. After a page loads, the mouse wanders, the page scrolls and the
    visitor lingers, each by a random amount. A page that sees no input at all
    is one of the plainest signs of automation.

Sessions, on SESSION_PORT when it is set, are for agents that click, type and
scroll. A caller opens one, acts on it step by step, and closes it. Each
caller's token is configured as its sha256 in SESSION_CALLERS, with a mode:
act may submit forms, browse sends nothing but reads. A browse session refuses
every request that is not a GET, HEAD or OPTIONS, a page's own script included,
except a bot wall's challenge answer (CHALLENGE_POSTS). A session is its own context in the same
browser, so the same identity, but never one of the scrape pages. It starts
from the site's cookie jar and never writes back to it. Every main-frame
navigation takes a turn through the Pacer, a click that navigates included.
All of a session's traffic goes through a SOCKS5 proxy inside this process,
the Guard, which refuses private and denied addresses: the reverse of scrapes.

The session port speaks TLS 1.3 with a self-signed key made on first start and
kept on the volume. Clients pin the key (--tls-pin prints the pin), so no CA
or name is involved. An act caller may type a secret it read from its vault
(type_secret): only into a page and frame whose host is one of the item's,
over https. Every reply after that masks the value, and a screenshot is
refused while the value can be seen on the page.

The API, on API_PORT when it is set, answers the part of Firecrawl's /v2 API
an agent reads the web with: scrape, search, map and a small synchronous crawl, with
Firecrawl's field names and replies, so a caller pointed at Firecrawl needs no
change. Its page loads take the same Pacer, jars and identity as a scrape, and
go through a Guard like a session's, so it loads public pages only. A PDF is
read from the response's own bytes, in the same load. Markdown is made here
from the rendered page. Search is a SearXNG instance's (SEARXNG_URL), which
the API needs; a SearXNG limiter's 429 is passed on as one.
"""
