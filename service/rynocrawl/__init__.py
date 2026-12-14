"""rynocrawl: a self-hosted browser service with a Firecrawl-compatible API.

It began as a drop-in replacement for Firecrawl's playwright-service and still
answers POST /scrape and GET /health on PORT. It drives Camoufox, a Firefox
build that presents one consistent fingerprint. The API and browser sessions
were added later.

Differences from the stock playwright-service:
  - A User-Agent in the request headers is ignored, because overriding it would
    contradict the fingerprint.
  - pageStatusCode is the status of the last main-frame document. Bot walls
    such as DataDome answer 403 with a challenge, solve it in JavaScript and
    then navigate to the real page, so the first status would report a block
    for a page that loaded.
  - While the page still looks like a challenge, the service waits up to
    CHALLENGE_WAIT_MS for it to clear.
  - A site the browser cannot reach at all (a timeout, a reset or a refused
    connection) receives a final 504 or 502. Firecrawl answers a 500 by
    retrying with its plain-HTTP engine, which sends the same site a second
    request from the same address seconds later and fails the same way. Any
    other failure, such as a download or a crash, is still a 500, because
    Firecrawl's PDF path depends on that fallback.
  - /scrape has no private-address guard. Its caller decides what to load and
    may intend a private address. The API and sessions do use the Guard.
  - Rate limits apply, because every page load leaves from one address and a
    ban there affects everyone behind it:
      - Each registrable domain loads one page at a time.
      - Loads of the same site are separated by a random wait between
        SITE_GAP_MIN_MS and SITE_GAP_MAX_MS, drawn fresh each time, since a
        fixed interval is a machine's signature.
      - Across all sites, at most GLOBAL_PER_MINUTE loads a minute and
        GLOBAL_PER_HOUR an hour are allowed.
      - A site whose page still reads as blocked after the challenge wait is
        left alone for BLOCK_COOLDOWN_S.
      - A request during a cooldown, or one that would queue longer than
        MAX_QUEUE_MS, is answered 429 immediately without loading anything.
      - Private addresses are exempt.
  - Each page load by the API or a session writes an outcome line, so a log
    store can count what the walls do by site:
      outcome site=<registrable domain> result=<passed|cleared|walled|cooling|timeout|error>
              wall=<vendor[+vendor]|-> status=<n|-> via=<api|session> caller=<name> ms=<n>
    "cleared" is a challenge that cleared within the wait, "walled" is one
    that did not, and "cooling" is a request refused during the site's
    cooldown. wall is a guess based on the headers, cookie names and frames
    the page carries (WALL_SIGNS). The line contains no path, query or page
    text.

It behaves like one returning visitor:
  - One identity. CAMOUFOX_IDENTITY "preset:<os>" selects a fingerprint
    captured from a real device and keeps it in DATA_DIR, so every launch and
    restart presents the same machine. "synthetic:<os>" generates a new one at
    each launch.
  - Per-site cookies, kept in DATA_DIR, so a site sees a returning visitor
    along with any trust its bot wall granted last time. A request that brings
    its own Cookie header gets no jar, and neither does a private address. A
    site that blocks the service has its jar discarded.
  - Input. After a page loads, the mouse moves, the page scrolls and the
    visitor lingers, each by a random amount. A page that sees no input at all
    is one of the clearest signs of automation.

Sessions run on SESSION_PORT when it is set. They serve agents that click,
type and scroll: a caller opens a session, acts on it step by step and closes
it.
  - SESSION_CALLERS lists each caller's token by its sha256, with a mode. An
    act caller may submit forms, while a browse caller only reads.
  - A browse session refuses every request other than GET, HEAD and OPTIONS,
    including requests from the page's own scripts. The one exception is a bot
    wall's challenge answer (CHALLENGE_POSTS).
  - Each session is its own context in the same browser. It shares the
    identity but never uses a scrape page.
  - A session starts from the site's cookie jar and never writes back to it.
  - Every main-frame navigation, including a click that navigates, waits its
    turn in the Pacer.
  - All session traffic passes through the Guard, a SOCKS5 proxy in this
    process that refuses private and denied addresses.

The session port uses TLS 1.3 with a self-signed key, created on first start
and kept on the volume. Clients pin the key, and --tls-pin prints the pin, so
no certificate authority or host name is involved.

An act caller can type a secret read from its vault (type_secret). The value
goes only into an https page and frame on one of the item's hosts. Every
reply after that masks the value, and screenshots are refused while it is
visible on the page.

The API runs on API_PORT when it is set. It is a Firecrawl-compatible version
of the /v2 endpoints that agents use to read the web: scrape, search, map and
a small synchronous crawl. Field names and replies match Firecrawl's, so a caller
written for Firecrawl needs no changes.
  - API page loads share the Pacer, cookie jars and identity with /scrape.
  - They pass through a Guard like a session's, so only public pages load.
  - A PDF is read from the response's own bytes, in the same load.
  - Markdown is generated here from the rendered page.
  - Search goes to the SearXNG instance at SEARXNG_URL, which the API
    requires. A 429 from SearXNG's limiter is passed on to the caller.
"""
