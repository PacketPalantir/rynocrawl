# Configuration

rynocrawl is configured with environment variables. The
[README](../README.md#quick-start) shows a complete `docker run` command.

## Deployment notes

- The build ends by launching the browser once, so a missing system library is
  caught at build time.
- Mount a volume at `/data`. It keeps the fingerprint, cookies and keys
  between restarts. Without it, every restart looks like a new computer to
  websites.
- Set `CAMOUFOX_TIMEZONE`, and `CAMOUFOX_LOCALE` if needed, to match your
  connection's location. A browser whose clock disagrees with its IP address
  stands out.
- Add your own domains to `SESSION_DENY_DOMAINS` and your public IP address to
  `SESSION_DENY_ADDRS`, so rynocrawl cannot be pointed back at you. Private
  addresses are always refused.

## API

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

## Pacing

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

## Browser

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

## Browser sessions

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
[Browser sessions](browser-sessions.md) explains how to issue tokens.

## Blocked destinations and storage

| Setting | Default | Description |
|---|---|---|
| `SESSION_DENY_DOMAINS` | none | Domains rynocrawl never opens, including their subdomains |
| `SESSION_DENY_ADDRS` | none | Public addresses rynocrawl never opens |
| `PORT` | `3000` | Port for the Firecrawl-compatible browser endpoints |
| `DATA_DIR` | `/data` | Location of the fingerprint, cookies and keys |

Both deny lists apply to the API and to browser sessions.

`PORT` serves `POST /scrape` and `GET /health`, which let a self-hosted
Firecrawl use rynocrawl as its browser. This port loads any address Firecrawl
sends, including private ones, and it is always enabled inside the container.
Publish it only to your own Firecrawl server.

`/data` holds the fingerprint, the cookies and the session certificate's
private key. Treat it as a secret.
