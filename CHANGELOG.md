# Changelog

Each release is tagged `v<version>` on the commit that sets its version.
[Releases](docs/development.md#releases) describes how a release is cut.

## 0.2.0 - 2026-12-15

Two outside reviews of 0.1.1 found the defects this release fixes. Its three
changes to how a page loads (the request deadline, stopping a load when its
caller goes, and giving back a refused load's Pacer slot) ship together.

### The service

- `timeout` is the deadline of the whole request. The wait for a turn and a
  page slot, the load, `waitFor`, a screenshot, a PDF's read and the
  conversion all come out of it, and the answer arrives within `timeout`.
  Before, it bounded each navigation step, and a load could run to twice
  `timeout` and more. `waitFor` is cut to the time left.
- A caller that disconnects stops its request and its load. The outcome line
  says `result=cancelled`.
- A load refused because no page slot came free gives back its place in the
  minute and the hour, and its site's gap.
- `SEARXNG_URL` is optional. Without it, search answers 501
  `SEARCH_NOT_CONFIGURED` and `GET /` reports `"search": false`.
- `REFUSE_RESULTS_PAGES`, off by default, refuses search engines' results
  pages in the API (403 `RESULTS_PAGE_REFUSED`) and in sessions.
  `RESULTS_PAGES_EXTRA` adds pages to the list.
- A URL whose host the browser and Python read differently is a 400
  `URL_AMBIGUOUS`, and a session refuses it. Pacing, a cooldown and the jar
  are keyed on the host the browser loads.
- A crawl follows links on its start host's `www.` form, and loads a page
  once whatever form its links give. Map reads sitemaps whose namespace has a
  prefix.
- `LAUNCH_S` bounds the browser's launch. A browser that will not launch, or
  close within 10 seconds, is killed.
- Browser sessions:
  - A session's page loads count toward `RECYCLE_AFTER`.
  - An action stopped at its bound stops its tabs' loading. A navigation still
    waiting for its turn gives the turn back.
  - An open whose session closes while it starts answers 410.
  - A reply's injection scan grows with the snapshot's length, and stops with
    its action. Masking a typed secret's fields runs off the event loop.
  - Notes a page earns while a reply is built go in the next reply.
- The browser starts no DNS prefetch, predictor or speculative connection.

### Security

- `headers` takes `Cookie`, `User-Agent` and `Accept-Language` only. Any
  other, `Authorization` included, is a 400. Before, every other header went
  with every request the page made, to any site.
- A caller in `UNATTENDED_CALLERS` never gets `rawHtml`, and a session's
  screenshot action answers it 403 `SCREENSHOT_REFUSED`.
- Injection rules read a phrase split across lines: a `<br>`, two paragraphs,
  a PDF's wrapped line. Text at a font size of 2 px or less is removed. Text
  faded, scaled or clipped past reading counts as hidden.
- `type_secret` types only on one of the item's own hosts or its `www.` form.
- A browse session's `/cdn-cgi/challenge-platform/` POST goes only to the
  page's own site.
- Cookie jars and the stored identity are written 0600, in directories of
  0700, and existing ones are set so at start.
- A download is cancelled once it passes `FILE_MAX_BYTES`. A response with no
  `Content-Length` is refused unread when its bytes on the network pass it.
- No log line carries a URL's user name or password.
- CI builds the image on GitHub, runs every test under its entrypoint and
  egress rules, and scans it weekly for fixable advisories. Renovate opens a
  pull request for each new Camoufox browser build. Every image build takes
  Debian's security fixes.

### The MCP client

- It offers search only when the service has it.
- It masks a reply before trimming it, never ends a reply inside a
  `[secret]`, and masks overlapping secrets as one.
- It answers a malformed message with a JSON-RPC error and keeps serving. It
  never answers a notification.
- It follows no redirect, so the session token goes only to
  `RYNOCRAWL_SESSION_URL`.
- `browser_type_secret` refuses a concealed value under 4 characters.

### Documentation

- The README says what rynocrawl is: a browser for AI agents, with Firecrawl's
  API as one feature. It says who it is not for.
- SECURITY.md and the configuration guide say what the code does where they
  overstated it, and how to deny an internal network's global IPv6 prefix.

## 0.1.1 - 2026-12-14

### The service

- Every refused API request writes a warning line: the method, the path, the
  caller's address, the status, the code and the message. Before, a refusal
  from a handler, such as `SCREENSHOT_REFUSED` or a 400 from validation, wrote
  none. A 400's line names each problem's field and code, and never what the
  caller sent. One caller's repeats of one refusal write one line a minute.
- The session port logs each 401 and 403 the same way: a missing or unknown
  token, an address outside `SESSION_SOURCES`, and a `browse` token asked to
  type a secret.

## 0.1.0 - 2026-12-14

The first tagged release.

### The service

- A Firecrawl-compatible `/v2` API: scrape, search through SearXNG, map, and a
  small synchronous crawl, with Firecrawl's field names and replies.
- Scrape takes Firecrawl's `screenshot` format, as a name or as an object with
  `fullPage`, `quality` and `viewport`. The image comes back in
  `data.screenshot` as a JPEG `data:` URL. A viewport larger than the browser
  identity's screen is shrunk to the screen, and a full page is cut at
  `SCREENSHOT_MAX_HEIGHT`. The reply's `warning` says when either happens.
- Pages load in Camoufox, a Firefox build that presents one fingerprint copied
  from a real computer. Cookies are kept for each site.
- The Pacer holds loads to one person's reading pace, per site and overall,
  with limits per minute and per hour.
- Browser sessions run on `SESSION_PORT` over TLS with a pinned key. Each
  caller has its own token. A session can type a secret from its caller's
  vault, and only into the site the item names.
- The service reports its version on `GET /` and in its start line.

### Security

- A gate refuses what a web page would send: a `Host` that is neither an
  address nor a name in `API_HOSTS`, an `Origin` header, or a POST that is not
  JSON.
- Every load goes through a Guard of its own, which refuses private and denied
  addresses. Egress rules in the container refuse the same addresses for a
  connection that never went through the Guard. `DENY_ADDRS_FILE` adds
  addresses to deny.
- A load stops at a hard limit, a crawl at `CRAWL_MAX_S` and a map at
  `MAP_MAX_S`. `GET /` reports the limits a client needs to know how long to
  wait.
- PDFs, page conversion and a crawl's path patterns run in worker processes,
  which are killed past their limits.
- Prompt-injection screening flags phrases aimed at an AI reader in the text,
  hidden text, links, attributes and metadata. For callers in
  `UNATTENDED_CALLERS`, it also cuts them. Those callers are refused a
  screenshot, since an image cannot be screened.

### The MCP client

- `mcp/server.py` connects Claude Code and other MCP clients to the API and to
  browser sessions. It reports the same version as the service.
- Its `scrape` returns a screenshot of the browser's window as an image block.
- It takes its waits from the limits on the service's `GET /`.
