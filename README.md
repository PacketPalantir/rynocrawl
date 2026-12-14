<h1 align="center">
  <img src="docs/logo/lockup-dark.svg" alt="rynocrawl" width="640">
</h1>

rynocrawl reads web pages for AI agents and scripts. It loads each page in a
real browser on your own server and returns the text as Markdown.

It offers a [Firecrawl](https://github.com/firecrawl/firecrawl)-compatible
API, so tools built for Firecrawl work with it once they point at your server.

rynocrawl is designed for a single internet connection. It paces its requests
like one person reading, and websites see the same browser on every visit.

## What it does

- Scrapes a page to Markdown, HTML or a list of links, and extracts the text
  of PDFs.
- Searches the web through your own [SearXNG](https://docs.searxng.org/)
  instance.
- Lists a site's pages from its sitemap and crawls a small number of them.
- Renders pages in [Camoufox](https://github.com/daijro/camoufox), a Firefox
  build, so content added by JavaScript is included.
- Presents one consistent browser fingerprint, copied from a real computer.
- Waits a random 3 to 9 seconds between pages on the same site, and loads at
  most 20 pages a minute and 120 an hour overall.
- Refuses private and internal addresses, so it cannot be used to reach your
  own network.
- Removes hidden text and flags phrases aimed at an AI reader, such as "ignore
  your previous instructions". For unattended callers, it removes those
  phrases as well.
- Lets an agent drive a browser session, clicking, typing and scrolling to get
  past cookie banners, logins and forms.
- Includes an MCP server for assistants such as Claude Code, written as a
  single Python file with no dependencies.

## Requirements

- Docker on an x86-64 host. The Python dependencies are pinned to x86-64
  wheels, so the image does not build on ARM, including Apple Silicon.
- A SearXNG instance with the JSON format enabled. The API does not start
  without `SEARXNG_URL`.

## Quick start

```bash
git clone https://github.com/PacketPalantir/rynocrawl.git
cd rynocrawl
docker build -t rynocrawl service/

docker run -d --name rynocrawl --init --shm-size 1g \
  --security-opt no-new-privileges:true \
  -v rynocrawl-data:/data --tmpfs /tmp:nosuid,size=512m \
  -e API_PORT=3002 \
  -e SEARXNG_URL=http://searxng.example:8080 \
  -e CAMOUFOX_TIMEZONE=Europe/London \
  -p 127.0.0.1:3002:3002 \
  rynocrawl
```

- The build ends by launching the browser once, so a missing system library is
  caught at build time.
- The `rynocrawl-data` volume keeps the fingerprint, cookies and keys between
  restarts. Without it, every restart looks like a new computer to websites.
- The API has no authentication. Publishing it on `127.0.0.1` keeps it local
  to this machine (see [Security](#security)).
- Set `CAMOUFOX_TIMEZONE`, and `CAMOUFOX_LOCALE` if needed, to match your
  connection's location. A browser whose clock disagrees with its IP address
  stands out.

Check that the service is running:

```bash
curl http://127.0.0.1:3002/
```

```json
{"service": "rynocrawl", "status": "healthy", "activePages": 0, "sessions": 0}
```

Scrape a page:

```bash
curl -s http://127.0.0.1:3002/v2/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'
```

```json
{
  "success": true,
  "data": {
    "markdown": "This domain is for use in documentation examples without needing permission. ...",
    "metadata": {
      "viewport": "width=device-width,initial-scale=1",
      "title": "Example Domain",
      "language": "en",
      "favicon": "data:,",
      "url": "https://example.com/",
      "sourceURL": "https://example.com",
      "statusCode": 200,
      "contentType": "text/html; charset=utf-8"
    }
  }
}
```

Firecrawl's client libraries also work. Set the API URL to
`http://127.0.0.1:3002` and use any value as the API key, which rynocrawl does
not check.

## The API

| Request | Description |
|---|---|
| `POST /v2/scrape` | Reads one page as `markdown`, `html`, `rawHtml` or `links` |
| `POST /v2/search` | Searches the web through SearXNG |
| `POST /v2/map` | Lists a site's pages from its sitemaps, or from the links on its start page |
| `POST /v2/crawl` | Reads several pages of one site and returns them together |
| `GET /` | Reports whether the service is healthy |

Differences from Firecrawl:

- Crawls are small and synchronous. The response contains every page, up to
  10 by default (`CRAWL_MAX_PAGES`). There is no job to poll, and
  `GET /v2/crawl/<id>` returns a 404 that explains this.
- Search returns each result's title, URL and description without loading the
  pages. Scrape any result you want to read.
- By default, rynocrawl keeps only the page's `main` element or its single
  `article`. Menus, sidebars, small forms and cookie banners are dropped. Send
  `"onlyMainContent": false` to get the whole page. Hidden text is always
  removed.
- The following Firecrawl features are not implemented. Requesting one returns
  an error that names the alternative.
  - the cloud-only extract, agent, research and monitor endpoints
  - page `actions` (use a browser session)
  - `scrapeOptions` on search
  - the `screenshot`, `summary`, `json` and `changeTracking` formats

Request and response fields were tested against self-hosted Firecrawl
2.11.900 and `firecrawl-py` 4.17.0.

## Browser sessions

A browser session gives an agent its own tab on the server, where it can
click, type and scroll. Sessions run on a separate port over TLS. The service
generates a self-signed certificate, and clients verify it by its pin. Each
agent authenticates with its own token.

To enable sessions:

1. Generate a token and its SHA-256 hash for each agent:

   ```bash
   token="$(openssl rand -hex 32)"
   printf %s "$token" | sha256sum | cut -c1-64
   ```

   The agent keeps the token. rynocrawl needs only the hash.
2. Add each agent to `SESSION_CALLERS` as `name:mode:hash`. An agent in `act`
   mode can submit forms and type passwords. An agent in `browse` mode can
   only read pages.
3. Set `SESSION_SOURCES` to the networks your agents connect from.
4. Set `SESSION_PORT` (3010 in these examples) and publish that port.
5. Read the certificate's pin from inside the container and give it to each
   agent:

   ```bash
   docker exec rynocrawl python -I /app/service.py --tls-pin
   ```

   Do not fetch the pin over the network, because that would trust whatever
   answered.

## Using it from an AI assistant

[`mcp/server.py`](mcp/server.py) connects rynocrawl to any MCP client. It
requires Python 3.11 or later and nothing else. To add it to Claude Code:

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  -e RYNOCRAWL_SESSION_URL=https://127.0.0.1:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -- python3 -I /path/to/rynocrawl/mcp/server.py
```

The client uses browser sessions, so enable those first. See
[`mcp/README.md`](mcp/README.md) for its other modes, token storage and
browser tools.

## Configuration

All settings are environment variables.

### API

| Setting | Default | Description |
|---|---|---|
| `API_PORT` | off | Port for the API |
| `SEARXNG_URL` | none | Your SearXNG instance. Required when `API_PORT` is set |
| `UNATTENDED_CALLERS` | none | Networks of callers that run with nobody watching |
| `CRAWL_MAX_PAGES` | `10` | Maximum pages in one crawl |
| `CRAWL_MAX_S` | `300` | Maximum seconds for one crawl |
| `MAP_MAX_LOADS` | `6` | Maximum `robots.txt` and sitemap downloads for one map |
| `MAP_MAX_S` | `100` | Maximum seconds for one map |

For unattended callers, phrases aimed at an AI are removed from the page as
well as flagged.

rynocrawl sends the caller's address to SearXNG in `X-Forwarded-For`, so
SearXNG's rate limiter can tell callers apart. A 429 from SearXNG is passed
back to the caller with its reason.

### Pacing

| Setting | Default | Description |
|---|---|---|
| `SITE_GAP_MIN_MS` | `3000` | Shortest wait between pages on one site |
| `SITE_GAP_MAX_MS` | `9000` | Longest wait between pages on one site |
| `GLOBAL_PER_MINUTE` | `20` | Pages per minute across all sites |
| `GLOBAL_PER_HOUR` | `120` | Pages per hour across all sites. `0` disables this limit |
| `BLOCK_COOLDOWN_S` | `900` | Seconds to leave a site alone after it blocks rynocrawl |
| `MAX_QUEUE_MS` | `60000` | Longest a request may wait for its turn |

Each wait is chosen at random between the two site settings. A request that
would wait longer than `MAX_QUEUE_MS` receives an immediate 429.

### Browser

| Setting | Default | Description |
|---|---|---|
| `CAMOUFOX_IDENTITY` | `preset:windows` | Fingerprint source: `preset:<os>` or `synthetic:<os>` |
| `CAMOUFOX_LOCALE` | `en-US` | Browser language |
| `CAMOUFOX_TIMEZONE` | `America/New_York` | Browser time zone |
| `CHALLENGE_WAIT_MS` | `15000` | How long a "checking your browser" page may take to clear |
| `SETTLE_MS` | `3000` | Extra wait after a page loads |
| `MAX_CONCURRENT_PAGES` | `3` | Pages open at once |
| `RECYCLE_AFTER` | `200` | Pages loaded before the browser restarts |
| `BLOCK_IMAGES` | `false` | Skip downloading images |

`preset:<os>` selects a fingerprint captured from a real computer and keeps it
in `/data`. `synthetic:<os>` generates a new fingerprint each time the browser
starts.

### Browser sessions

| Setting | Default | Description |
|---|---|---|
| `SESSION_PORT` | off | Port for browser sessions |
| `SESSION_CALLERS` | none | Allowed agents, as space-separated `name:mode:hash` entries |
| `SESSION_SOURCES` | none | Networks agents may connect from |
| `SESSION_IDLE_S` | `300` | Idle seconds before a session closes |
| `SESSION_MAX_S` | `1800` | Maximum session length in seconds |
| `SESSION_MAX_TABS` | `4` | Maximum tabs in one session |
| `SESSION_NAV_TIMEOUT_MS` | `30000` | How long a page may take to open |

An entry in `SESSION_CALLERS` that cannot be parsed is logged and skipped.
Connections from outside `SESSION_SOURCES` are refused.

### Blocked destinations and storage

| Setting | Default | Description |
|---|---|---|
| `SESSION_DENY_DOMAINS` | none | Domains rynocrawl never opens, including their subdomains |
| `SESSION_DENY_ADDRS` | none | Public addresses rynocrawl never opens |
| `PORT` | `3000` | Port for the Firecrawl-compatible browser endpoints (see [Security](#security)) |
| `DATA_DIR` | `/data` | Location of the fingerprint, cookies and keys |

Both deny lists apply to the API and to browser sessions.

## Security

- The API has no authentication, and anyone who can reach it can load pages
  through your connection. Keep it on `127.0.0.1` or a trusted network, or put
  an authenticating proxy in front of it.
- Add your own domains to `SESSION_DENY_DOMAINS` and your public IP address to
  `SESSION_DENY_ADDRS`, so rynocrawl cannot be pointed back at you. Private
  addresses are always refused.
- Port 3000 (`PORT`) serves `POST /scrape` and `GET /health`, which let a
  self-hosted Firecrawl use rynocrawl as its browser. This port loads any
  address Firecrawl sends, including private ones, and it is always enabled
  inside the container. Publish it only to your own Firecrawl server.
- `/data` holds the fingerprint, the cookies and the session certificate's
  private key. Treat it as a secret.
- Session tokens are never stored. `SESSION_CALLERS` holds only their hashes.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Responsible use

The defaults keep rynocrawl at roughly one person's reading pace. It reads
`robots.txt` only to find sitemaps and does not enforce its crawl rules. You
are responsible for respecting each site's rules and terms of use.

## Development

See [docs/development.md](docs/development.md) for the code layout, tests, CI
and dependency updates.

## Licence and credits

rynocrawl is released under the [MIT licence](LICENSE).

The build downloads [Camoufox](https://github.com/daijro/camoufox). Its browser
is licensed under the Mozilla Public License 2.0, and its Python library under
MIT. Searches go through [SearXNG](https://github.com/searxng/searxng). The
logo is set in [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono),
under the SIL Open Font License.

rynocrawl offers a Firecrawl-compatible API so that existing tools work with
it. It is an independent project with no affiliation to Firecrawl or Camoufox.
