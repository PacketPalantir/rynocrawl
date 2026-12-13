# rynocrawl

rynocrawl is a self-hosted web reader for AI agents and scripts. It loads
pages in a real browser, turns them into clean markdown, and answers the same
`/v2` API as [Firecrawl](https://github.com/firecrawl/firecrawl). Code written
for Firecrawl's API can use it by changing the base URL.

It is built to behave like one person reading. Every page load leaves from
your address with one browser identity, so rynocrawl paces itself per site and
overall, and keeps the same identity from one visit to the next.

## What it does

- **Scrape, search, map and crawl** through Firecrawl's `/v2` endpoints, with
  Firecrawl's field names and replies.
- **Renders JavaScript** in [Camoufox](https://github.com/daijro/camoufox), a
  Firefox build that presents one consistent fingerprint captured from a real
  device.
- **Paces itself.** A random 3 to 9 second gap between loads of one site, and
  at most 20 loads a minute and 120 an hour overall. All of it is configurable.
- **Refuses private addresses.** A built-in guard resolves every name itself
  and connects only to public addresses, so a URL cannot reach into your own
  network.
- **Defends the model reading the page.** Text a person cannot see is dropped,
  and phrases aimed at an AI reader are flagged in the reply, or cut for
  callers you mark as unattended.
- **Reads PDFs** from the same page load.
- **Browser sessions for agents**, optional: open a page, then click, type and
  scroll, over TLS with a pinned key and a token per caller.
- **An MCP client** in [`mcp/`](mcp/README.md): one stdlib-only Python file
  that gives Claude Code and other MCP hosts search, scrape, map, crawl and the
  browser tools.

## Requirements

- Docker on an x86_64 (amd64) host. The Python dependencies are pinned to
  x86_64 Linux wheels by hash.
- A [SearXNG](https://docs.searxng.org/) instance with the JSON output format
  enabled. `/v2/search` sends every query there, and the API does not start
  without `SEARXNG_URL`.

## Quick start

Build the image and start it with the API on port 3002:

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

The build downloads the browser and runs a smoke test, so a missing library
fails the build before it can fail a request. Keep `/data` on a volume: it
holds the browser identity, the cookie jars and the session key. Without it,
every restart looks like a new machine to every site.

Set `CAMOUFOX_TIMEZONE` and `CAMOUFOX_LOCALE` to match where your internet
connection is. A browser whose clock disagrees with its address stands out.

Check that it is up:

```bash
curl http://127.0.0.1:3002/
```

```json
{"service": "rynocrawl", "status": "healthy", "activePages": 0, "sessions": 0}
```

Read a page:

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

Firecrawl's SDKs take an API URL. Give them `http://127.0.0.1:3002` and any
API key; rynocrawl does not check one.

## The API

| Endpoint | Does |
|---|---|
| `POST /v2/scrape` | Loads one page and returns `markdown`, `html`, `rawHtml` or `links` |
| `POST /v2/search` | Searches through SearXNG and returns the results |
| `POST /v2/map` | Lists a site's URLs from the sitemaps its `robots.txt` names, or `/sitemap.xml` |
| `POST /v2/crawl` | Loads a site's pages and returns them all in one reply |
| `GET /` | Health |

Where rynocrawl differs from Firecrawl:

- A crawl is synchronous and small. `POST /v2/crawl` answers once it is done,
  with every page it loaded, up to `CRAWL_MAX_PAGES` (10). There is no job to
  poll, and `GET /v2/crawl/<id>` answers 404 with a note saying so.
- Search returns results without loading them. Scrape the ones you want.
- Firecrawl's hosted-only endpoints (extract, agent, research, monitor) are
  not offered. Neither are scrape's page `actions`, search's `scrapeOptions`,
  or the `screenshot`, `summary`, `json` and `changeTracking` formats. Each
  refusal says what the service offers instead, and the one for `actions`
  points to browser sessions.
- With `onlyMainContent` (the default), the page's `main` element is kept, or
  its only `article`. Navigation, asides, small forms and consent banners are
  dropped.

The `/v2` fields were checked against self-hosted Firecrawl 2.11.900 and
against what the `firecrawl-py` 4.17.0 SDK sends.

## Browser sessions

Some pages need a person's hands: a consent wall, a login, a form. The
session API lets an agent open a browser tab on the service and act in it.
It runs on its own port, over TLS 1.3 with a key the service makes the first
time it starts with `SESSION_PORT` set. Clients pin that key, and each caller has its own bearer token.

To turn it on, set `SESSION_PORT`, `SESSION_CALLERS` and `SESSION_SOURCES`,
publish the port, and give each client its token and the key's pin.

1. Make a token for each caller and its sha256:

   ```bash
   token="$(openssl rand -hex 32)"
   printf %s "$token" | sha256sum | cut -c1-64
   ```

2. Add the caller to `SESSION_CALLERS` as `name:mode:sha256`. The mode `act`
   may submit forms and type secrets. The mode `browse` may only read.
3. Start the container with `SESSION_PORT` set (3010 in the examples here)
   and the port published, then read the pin from inside it. Reading it over the network would trust whatever answered.

   ```bash
   docker exec rynocrawl python -I /app/service.py --tls-pin
   ```

## The MCP client

[`mcp/server.py`](mcp/server.py) is an MCP server over stdio for rynocrawl.
It is one file of Python 3.11 or later with no dependencies. With Claude Code:

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  -e RYNOCRAWL_SESSION_URL=https://127.0.0.1:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -- python3 -I /path/to/rynocrawl/mcp/server.py
```

The full server needs the session API as well as `/v2`. Its modes, the token
login and the browser tools are in [`mcp/README.md`](mcp/README.md).

## Configuration

Everything is set through the environment.

### API

| Setting | Default | Meaning |
|---|---|---|
| `API_PORT` | off | Port for the `/v2` API |
| `SEARXNG_URL` | none | SearXNG base URL; required when `API_PORT` is set |
| `UNATTENDED_CALLERS` | none | Networks whose callers no person watches |
| `CRAWL_MAX_PAGES` | `10` | Most pages in one crawl |
| `CRAWL_MAX_S` | `300` | Most seconds for one crawl |
| `MAP_MAX_LOADS` | `6` | Most `robots.txt` and sitemap loads for one map |
| `MAP_MAX_S` | `100` | Most seconds for one map |

Each search carries the caller's address in `X-Forwarded-For`, so a limiter
on SearXNG sees who asked. A 429 from that limiter is passed back with its
reason. For callers in `UNATTENDED_CALLERS`, text that reads as a prompt
injection is cut from the page as well as flagged.

### Pacing

| Setting | Default | Meaning |
|---|---|---|
| `SITE_GAP_MIN_MS` | `3000` | Shortest gap between loads of one site |
| `SITE_GAP_MAX_MS` | `9000` | Longest gap between loads of one site |
| `GLOBAL_PER_MINUTE` | `20` | Loads a minute across all sites |
| `GLOBAL_PER_HOUR` | `120` | Loads an hour across all sites; `0` turns it off |
| `BLOCK_COOLDOWN_S` | `900` | Seconds a site that still looks blocked is left alone |
| `MAX_QUEUE_MS` | `60000` | Longest wait before a request is answered 429 instead |

The gap for each load is drawn at random between the two site settings.

### Browser

| Setting | Default | Meaning |
|---|---|---|
| `CAMOUFOX_IDENTITY` | `preset:windows` | `preset:<os>` or `synthetic:<os>` |
| `CAMOUFOX_LOCALE` | `en-US` | Browser locale |
| `CAMOUFOX_TIMEZONE` | `America/New_York` | Browser timezone |
| `CHALLENGE_WAIT_MS` | `15000` | How long a bot check may take to clear |
| `SETTLE_MS` | `3000` | Wait after a page loads |
| `MAX_CONCURRENT_PAGES` | `3` | Pages open at once |
| `RECYCLE_AFTER` | `200` | Loads before the browser restarts |
| `BLOCK_IMAGES` | `false` | Skip images |

`preset:<os>` keeps one fingerprint, captured from a real device, in `/data`
for good. `synthetic:<os>` makes a new one at each launch.

### Sessions

| Setting | Default | Meaning |
|---|---|---|
| `SESSION_PORT` | off | Port for the session API |
| `SESSION_CALLERS` | none | Space-separated `name:mode:sha256` entries |
| `SESSION_SOURCES` | none | Networks a session caller may connect from |
| `SESSION_IDLE_S` | `300` | Idle seconds before a session closes |
| `SESSION_MAX_S` | `1800` | Most seconds a session lasts |
| `SESSION_MAX_TABS` | `4` | Most tabs in one session |
| `SESSION_NAV_TIMEOUT_MS` | `30000` | Navigation timeout |

A malformed `SESSION_CALLERS` entry is logged and left out. A caller from
outside `SESSION_SOURCES` is refused.

### Guard and other

| Setting | Default | Meaning |
|---|---|---|
| `SESSION_DENY_DOMAINS` | none | Domains, with their subdomains, that no load may reach |
| `SESSION_DENY_ADDRS` | none | Public addresses that no load may reach |
| `PORT` | `3000` | Port for the Firecrawl playwright-service endpoints |
| `DATA_DIR` | `/data` | Where state is kept |

Both deny lists apply to the API and to sessions.

## Security

- The `/v2` API has no authentication. Anyone who can reach it can make your
  server load pages from your address. Publish it on localhost, as the quick
  start does, or on a network you trust, or put an authenticating proxy in
  front of it.
- The guard lets the API and sessions reach public addresses only. Add your
  own domains to `SESSION_DENY_DOMAINS` and your own public address to
  `SESSION_DENY_ADDRS`, so a page cannot be pointed back at you.
- `PORT` serves `POST /scrape` and `GET /health` in the shape of Firecrawl's
  playwright-service, for a self-hosted Firecrawl that wants rynocrawl as its
  browser. That endpoint has no guard, because its caller decides what to
  load. It is always on inside the container; publish it only to a Firecrawl
  you run.
- `/data` holds the browser identity, its cookies and the session key. Treat
  the volume as a secret.
- `SESSION_CALLERS` holds each token's sha256, never the token itself.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Responsible use

rynocrawl reads the web at about the pace of one person, and its defaults keep
it there. It reads `robots.txt` only to find sitemaps for `/v2/map`, and it
does not apply a site's crawl rules. Respecting a site's rules and terms of
use is up to you.

## Development

The tests run inside the image with no network. Every page they load is a
server on 127.0.0.1 inside the container, and search goes to a stub.

```bash
# the MCP client, against a fake API on 127.0.0.1
python3 -I mcp/test_server.py

# the service, inside its image
docker build -t rynocrawl-test service/
for t in tests/session_test.py tests/api_test.py; do
  docker run --rm -i --network none --shm-size 1g --memory 2g \
    --add-host site.test:127.0.0.1 --add-host other.test:127.0.0.1 \
    --add-host inside.test:127.0.0.1 --add-host denied.test:127.0.0.1 \
    rynocrawl-test python -I - < "$t" || break
done
```

The code layout, the CI gate, dependency updates and how to re-lock
`requirements.txt` are in [docs/development.md](docs/development.md).

## Licence and credits

rynocrawl is released under the [MIT licence](LICENSE).

The browser is [Camoufox](https://github.com/daijro/camoufox). The build
downloads the browser, under the Mozilla Public License 2.0, and its Python
library, under MIT. Search goes through
[SearXNG](https://github.com/searxng/searxng).

rynocrawl implements Firecrawl's public API so that existing tools work with
it. It is an independent project, not affiliated with Firecrawl or Camoufox.
