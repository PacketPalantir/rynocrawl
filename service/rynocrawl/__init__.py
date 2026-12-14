"""rynocrawl: a self-hosted browser service that speaks Firecrawl's API.

It started as a drop-in for Firecrawl's playwright-service. It still answers
POST /scrape and GET /health on PORT. It drives Camoufox, a Firefox build that
keeps one consistent fingerprint. The API and browser sessions came later.

Differences from the stock playwright-service:
  - A User-Agent in the request headers is ignored. Overriding it would
    contradict the fingerprint.
  - pageStatusCode is the status of the last main-frame document. Bot walls
    such as DataDome answer 403 with a challenge, solve it in JavaScript, then
    navigate to the real page. The first status would report a block for a
    page that loaded.
  - While the page still looks like a challenge, it waits up to
    CHALLENGE_WAIT_MS for the challenge to clear.
  - A site the browser can't reach at all gets a 504 or 502. That means a
    timeout, a reset or a refused connection. Firecrawl answers a 500 by
    retrying with its plain-HTTP engine. The retry hits the same site from the
    same address seconds later. It fails the same way. Other failures, such
    as a download or a crash, are still a 500. Firecrawl's PDF path needs that
    fallback.
  - /scrape has no private-address guard. Its caller decides what to load and
    may mean a private address. The API and sessions do have the Guard.
  - Rate limits. Every page load comes from one address. A ban there
    lands on everyone behind it.
      - Per registrable domain, one page at a time.
      - Between loads of one site, a random wait from SITE_GAP_MIN_MS to
        SITE_GAP_MAX_MS, drawn fresh each time. A fixed interval is a
        machine's signature.
      - Across all sites, GLOBAL_PER_MINUTE loads a minute and GLOBAL_PER_HOUR
        an hour.
      - A site still blocked after the challenge wait is left alone for
        BLOCK_COOLDOWN_S.
      - A request during a cooldown, or one that would queue past
        MAX_QUEUE_MS, gets a 429 at once. Nothing loads.
      - Private addresses are exempt.
  - An outcome line for each page load by the API or a session. A log store
    can count what the walls do, by site:
      outcome site=<registrable domain> result=<passed|cleared|walled|cooling|timeout|error>
              wall=<vendor[+vendor]|-> status=<n|-> via=<api|session> caller=<name> ms=<n>
    cleared means a challenge cleared within the wait. walled means it did
    not. cooling means the site's cooldown refused the request. wall is a
    guess from the page's headers, cookie names and frames (WALL_SIGNS). The
    line holds no path, query or page text.

It looks like one returning visitor:
  - One identity. CAMOUFOX_IDENTITY "preset:<os>" picks a fingerprint captured
    from a real device and keeps it in DATA_DIR. Every launch and restart is
    the same machine. "synthetic:<os>" makes a new one for each launch.
  - Cookies per site, kept in DATA_DIR. A site sees a returning visitor, with
    the trust its bot wall granted last time. A request that brings its own
    Cookie header gets no jar. Nor does a private address. A site that blocks
    us loses its jar.
  - Input. After a page loads, the mouse wanders, the page scrolls and the
    visitor lingers, each by a random amount. A page that sees no input at all
    is one of the plainest signs of automation.

Sessions run on SESSION_PORT when it is set. They are for agents that click,
type and scroll. A caller opens one, acts on it step by step, and closes it.
  - SESSION_CALLERS lists each caller's token by its sha256, with a mode. act
    may submit forms. browse only reads.
  - A browse session refuses every request that isn't GET, HEAD or OPTIONS.
    That includes the page's own scripts. A bot wall's challenge answer is the
    exception (CHALLENGE_POSTS).
  - A session is its own context in the same browser. It has the same
    identity. It never uses a scrape page.
  - It starts from the site's cookie jar and never writes back to it.
  - Every main-frame navigation waits its turn in the Pacer. A click that
    navigates counts.
  - All session traffic goes through the Guard, a SOCKS5 proxy in this
    process. It refuses private and denied addresses.

The session port speaks TLS 1.3 with a self-signed key. The key is made on
first start and kept on the volume. Clients pin it. --tls-pin prints the
pin. No CA or hostname is involved.

An act caller can type a secret it read from its vault (type_secret). The
value goes only into an https page and frame on one of the item's hosts.
Every reply after that masks it. Screenshots are refused while it is visible
on the page.

The API runs on API_PORT when it is set. It answers the part of Firecrawl's /v2
API an agent reads the web with: scrape, search, map and a small synchronous
crawl. Field names and replies match Firecrawl's. A Firecrawl caller needs no
change.
  - API page loads share the Pacer, cookie jars and identity with /scrape.
  - They go through a Guard like a session's. Only public pages load.
  - A PDF is read from the response's own bytes, in the same load.
  - Markdown is made here, from the rendered page.
  - Search goes to a SearXNG instance at SEARXNG_URL. The API requires it. A
    429 from SearXNG's limiter is passed on.
"""
