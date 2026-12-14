<h1 align="center">
  <img src="docs/logo/lockup-dark.svg" alt="rynocrawl" width="640">
</h1>

rynocrawl reads web pages for AI agents and scripts. It loads each page in a
real browser on your own server and returns the text as Markdown.

It speaks [Firecrawl](https://github.com/firecrawl/firecrawl)'s API. Tools
built for Firecrawl work with it once you point them at your server.

Every page comes from your own internet connection. rynocrawl paces itself like
one person reading. Websites see the same browser on every visit.

## What it does

- Scrapes a page to Markdown, HTML or a list of links. PDFs work too.
- Searches the web through your own [SearXNG](https://docs.searxng.org/).
- Lists a site's pages from its sitemap.
- Crawls a few pages of one site.
- Loads pages in [Camoufox](https://github.com/daijro/camoufox), a Firefox
  build. Text that scripts add to the page is included.
- Keeps one browser fingerprint, copied from a real computer.
- Waits 3 to 9 seconds, at random, between pages from the same site.
- Loads at most 20 pages a minute and 120 an hour.
- Refuses private addresses like `localhost` and `192.168.1.1`. Nobody can use
  it to reach your own network.
- Removes hidden text. Marks phrases aimed at an AI reader, such as "ignore
  your previous instructions".
- Gives an agent a browser to click, type and scroll in. This handles cookie
  banners, logins and forms.
- Includes an MCP server for assistants like Claude Code. It is one Python file
  with no dependencies. See [`mcp/`](mcp/README.md).

## Requirements

- Docker on x86-64. The image does not build on ARM, including Apple Silicon.
  Its Python packages are pinned to x86-64 wheels.
- A SearXNG server with JSON output turned on. The API won't start without
  `SEARXNG_URL`.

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

- The build launches the browser once at the end. A missing library fails the
  build there.
- The `rynocrawl-data` volume keeps the fingerprint, cookies and keys. Without
  it, every restart looks like a new computer to websites.
- The API has no password. Binding it to `127.0.0.1` keeps it on this machine.
  See [Security](#security).
- Set `CAMOUFOX_TIMEZONE` to match where your connection is. Set
  `CAMOUFOX_LOCALE` too if you need to. A browser whose clock disagrees with
  its IP address stands out.

Check that it's running:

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

Firecrawl's client libraries work too. Point them at `http://127.0.0.1:3002`.
They will ask for an API key. Any value works.

## The API

| Request | Does |
|---|---|
| `POST /v2/scrape` | Reads one page as `markdown`, `html`, `rawHtml` or `links` |
| `POST /v2/search` | Searches through SearXNG |
| `POST /v2/map` | Lists a site's pages from its sitemaps, or from its start page's links |
| `POST /v2/crawl` | Reads several pages of one site |
| `GET /` | Health check |

Differences from Firecrawl:

- Crawls are small and synchronous. The reply holds every page, up to 10 by
  default (`CRAWL_MAX_PAGES`). There is no job to poll. `GET /v2/crawl/<id>`
  returns a 404 that explains this.
- Search returns each result's title, link and description. It doesn't open
  the results. Scrape the ones you want.
- By default, rynocrawl keeps only the page's `main` element or its single
  `article`. It drops menus, sidebars, small forms and cookie banners. Send
  `"onlyMainContent": false` to get the whole page. Hidden text is always
  removed.
- Some Firecrawl features are not implemented. Asking for one returns an error
  that names the alternative.
  - The cloud-only extract, agent, research and monitor endpoints
  - Page `actions`. Use a browser session.
  - `scrapeOptions` on search
  - The `screenshot`, `summary`, `json` and `changeTracking` formats

Requests and replies were tested against self-hosted Firecrawl 2.11.900 and
`firecrawl-py` 4.17.0.

## Browser sessions

A browser session gives an agent a tab on the server to click, type and scroll
in. Sessions use their own port and TLS. The service creates its own
certificate. Clients verify it by its pin. Each agent has its own token.

To turn sessions on:

1. Generate a token and its SHA-256 hash for each agent:

   ```bash
   token="$(openssl rand -hex 32)"
   printf %s "$token" | sha256sum | cut -c1-64
   ```

   Give the token to the agent. rynocrawl only needs the hash.
2. Add each agent to `SESSION_CALLERS` as `name:mode:hash`. An `act` agent can
   submit forms and type passwords. A `browse` agent can only look.
3. Set `SESSION_SOURCES` to the networks your agents connect from.
4. Set `SESSION_PORT` and publish it. These examples use 3010.
5. Read the pin from inside the container. Give it to each agent.

   ```bash
   docker exec rynocrawl python -I /app/service.py --tls-pin
   ```

   Don't fetch the pin over the network. You would be trusting whatever
   answered.

## Using it from an AI assistant

[`mcp/server.py`](mcp/server.py) connects rynocrawl to any MCP client. It needs
Python 3.11 or later and nothing else. To add it to Claude Code:

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  -e RYNOCRAWL_SESSION_URL=https://127.0.0.1:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -- python3 -I /path/to/rynocrawl/mcp/server.py
```

Turn on browser sessions first. [`mcp/README.md`](mcp/README.md) covers the
other modes, the token and the browser tools.

## Configuration

All settings are environment variables.

### API

| Setting | Default | Meaning |
|---|---|---|
| `API_PORT` | off | Port for the API |
| `SEARXNG_URL` | none | Your SearXNG server. Required with `API_PORT` |
| `UNATTENDED_CALLERS` | none | Networks of callers that run with nobody watching |
| `CRAWL_MAX_PAGES` | `10` | Most pages in one crawl |
| `CRAWL_MAX_S` | `300` | Most seconds for one crawl |
| `MAP_MAX_LOADS` | `6` | Most `robots.txt` and sitemap downloads for one map |
| `MAP_MAX_S` | `100` | Most seconds for one map |

For unattended callers, phrases aimed at an AI are removed from the page.

rynocrawl sends the caller's address to SearXNG in `X-Forwarded-For`. SearXNG's
rate limiter can then tell callers apart. If SearXNG returns a 429, rynocrawl
passes it on with the reason.

### Pacing

| Setting | Default | Meaning |
|---|---|---|
| `SITE_GAP_MIN_MS` | `3000` | Shortest wait between pages from one site |
| `SITE_GAP_MAX_MS` | `9000` | Longest wait between pages from one site |
| `GLOBAL_PER_MINUTE` | `20` | Pages a minute, all sites together |
| `GLOBAL_PER_HOUR` | `120` | Pages an hour, all sites together. `0` means no limit |
| `BLOCK_COOLDOWN_S` | `900` | Seconds to leave a site alone after it blocks rynocrawl |
| `MAX_QUEUE_MS` | `60000` | Longest a request may wait its turn |

Each wait is a random value between the two site settings. A request that
would wait longer than `MAX_QUEUE_MS` gets an immediate 429.

### Browser

| Setting | Default | Meaning |
|---|---|---|
| `CAMOUFOX_IDENTITY` | `preset:windows` | The fingerprint: `preset:<os>` or `synthetic:<os>` |
| `CAMOUFOX_LOCALE` | `en-US` | Browser language |
| `CAMOUFOX_TIMEZONE` | `America/New_York` | Browser time zone |
| `CHALLENGE_WAIT_MS` | `15000` | How long a "checking your browser" page may take to clear |
| `SETTLE_MS` | `3000` | Extra wait after a page loads |
| `MAX_CONCURRENT_PAGES` | `3` | Pages open at once |
| `RECYCLE_AFTER` | `200` | Pages before the browser restarts |
| `BLOCK_IMAGES` | `false` | Skip images |

`preset:<os>` picks a fingerprint from a real computer and saves it in
`/data`. `synthetic:<os>` makes a new one every time the browser starts.

### Browser sessions

| Setting | Default | Meaning |
|---|---|---|
| `SESSION_PORT` | off | Port for browser sessions |
| `SESSION_CALLERS` | none | Allowed agents, as space-separated `name:mode:hash` entries |
| `SESSION_SOURCES` | none | Networks agents may connect from |
| `SESSION_IDLE_S` | `300` | Idle seconds before a session closes |
| `SESSION_MAX_S` | `1800` | Most seconds a session lasts |
| `SESSION_MAX_TABS` | `4` | Most tabs in one session |
| `SESSION_NAV_TIMEOUT_MS` | `30000` | How long a page may take to open |

rynocrawl logs and skips a `SESSION_CALLERS` entry it can't parse. It refuses
connections from outside `SESSION_SOURCES`.

### Blocked destinations and storage

| Setting | Default | Meaning |
|---|---|---|
| `SESSION_DENY_DOMAINS` | none | Domains rynocrawl never opens, subdomains included |
| `SESSION_DENY_ADDRS` | none | Public addresses rynocrawl never opens |
| `PORT` | `3000` | Port for Firecrawl's browser endpoints. See [Security](#security) |
| `DATA_DIR` | `/data` | Where the fingerprint, cookies and keys live |

Both deny lists apply to the API and to browser sessions.

## Security

- The API has no authentication. Anyone who can reach it can load pages from
  your connection. Keep it on `127.0.0.1` or a trusted network. Or put an
  authenticating proxy in front of it.
- Add your own domains to `SESSION_DENY_DOMAINS`. Add your public IP to
  `SESSION_DENY_ADDRS`. Then nobody can point rynocrawl back at you. Private
  addresses are refused already.
- Port 3000 (`PORT`) lets a self-hosted Firecrawl use rynocrawl as its
  browser, through `POST /scrape` and `GET /health`. It loads any address
  Firecrawl sends, including private ones. It is always on inside the
  container. Only publish it to your own Firecrawl server.
- `/data` holds the fingerprint, the cookies and the session certificate's
  private key. Treat it as a secret.
- `SESSION_CALLERS` stores token hashes. The tokens themselves are never
  stored.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Responsible use

The defaults keep rynocrawl at about one person's reading pace. It reads
`robots.txt` only to find sitemaps. It does not follow the crawl rules in it.
Respecting each site's rules and terms is up to you.

## Development

See [docs/development.md](docs/development.md) for the code layout, tests, CI
and dependency updates.

## Licence and credits

rynocrawl is released under the [MIT licence](LICENSE).

The build downloads [Camoufox](https://github.com/daijro/camoufox). The browser
is under the Mozilla Public License 2.0. Its Python library is under MIT.
Searches go through [SearXNG](https://github.com/searxng/searxng). The logo
uses [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), under the
SIL Open Font License.

rynocrawl implements Firecrawl's public API so existing tools work with it. It
has no affiliation with Firecrawl or Camoufox.
