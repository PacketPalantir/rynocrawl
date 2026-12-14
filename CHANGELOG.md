# Changelog

Each release is tagged `v<version>` on the commit that sets its version.
[Releases](docs/development.md#releases) describes how a release is cut.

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
