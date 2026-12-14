<h1 align="center">
  <img src="docs/logo/lockup-dark.svg" alt="rynocrawl" width="640">
</h1>

rynocrawl lets AI agents and scripts read the web. Give it a web address and
it opens the page in a real browser on your own server, waits for the page to
finish loading, and hands back its text as clean Markdown, ready for a
language model to read.

It speaks the same API as [Firecrawl](https://github.com/firecrawl/firecrawl),
a popular service that does this job. Tools and code written for Firecrawl
work with rynocrawl once you point them at your server's address.

rynocrawl is built to read the way one person does. Every page it opens comes
from your internet connection and the same browser, so it spaces out its
visits, keeps a steady pace across all sites, and looks like the same
returning visitor every time.

## What it does

- **Reads a web page** and returns its text as Markdown, or as HTML, or as the
  list of links on it.
- **Searches the web** through your own [SearXNG](https://docs.searxng.org/)
  search engine.
- **Lists a site's pages** from the site's own sitemap.
- **Reads a few pages of a site at once**, following its links and its
  sitemap, and staying on that one site.
- **Handles modern websites.** Pages open in
  [Camoufox](https://github.com/daijro/camoufox), a version of Firefox, so text
  that only appears after the page's scripts run is included.
- **Looks like one real browser.** Websites can see details such as the browser
  version, screen size and installed fonts, together called a fingerprint.
  Camoufox shows one consistent fingerprint copied from a real computer.
- **Takes its time.** It waits a random 3 to 9 seconds between pages from the
  same site, and opens at most 20 pages a minute and 120 an hour in total. You
  can change all of these.
- **Stays out of your own network.** It only opens addresses on the public
  internet. A link to `localhost`, `192.168.1.1` or any other private address
  is refused, so nobody can use rynocrawl to reach machines behind your
  firewall.
- **Protects the AI reading the page.** Web pages sometimes hide instructions
  meant to trick an AI ("ignore your previous instructions..."). rynocrawl
  removes text a person can't see, and marks phrases that talk to an AI
  reader. For callers that run with nobody watching, it removes those phrases
  as well.
- **Reads PDFs**, from the same download.
- **Lets an agent use the browser like a person**, optionally: open a page,
  click, type and scroll. This helps with cookie banners, logins and forms.
- **Plugs into AI assistants.** The [`mcp/`](mcp/README.md) folder holds an
  MCP server, the standard way to give tools to assistants such as Claude
  Code. It is one Python file with no dependencies.

## What you need

- **Docker on an Intel or AMD 64-bit computer.** The Python packages are pinned
  to builds for those processors, so the image does not build on ARM machines
  such as Apple Silicon Macs or a Raspberry Pi.
- **A SearXNG server** with its JSON output turned on. rynocrawl sends every
  web search there, and its API will not start without `SEARXNG_URL` set.

## Quick start

Build the image, then start it with its API on port 3002:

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

A few notes on that command:

- The build downloads the browser and runs a quick self-test, so a missing
  library shows up while building, before any real request.
- `-v rynocrawl-data:/data` keeps the browser's fingerprint, its cookies and
  its keys between restarts. Without it, every restart looks to every website
  like a brand new computer.
- `-p 127.0.0.1:3002:3002` makes the API reachable from this computer only.
  The API has no password, so keep it that way unless the network is one you
  trust (see [Security](#security)).
- Set `CAMOUFOX_TIMEZONE`, and `CAMOUFOX_LOCALE` if needed, to match where your
  internet connection is. A browser whose clock disagrees with its location
  stands out.

Check that it is running:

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

To use one of Firecrawl's own client libraries instead, give it
`http://127.0.0.1:3002` as the API address. It will ask for an API key; any
value works, because rynocrawl does not check it.

## The API

| Request | What it does |
|---|---|
| `POST /v2/scrape` | Reads one page and returns it as `markdown`, `html`, `rawHtml` or `links` |
| `POST /v2/search` | Runs a web search through SearXNG and returns the results |
| `POST /v2/map` | Lists a site's pages, from the sitemaps its `robots.txt` names or from `/sitemap.xml` |
| `POST /v2/crawl` | Reads several pages of a site and returns them all at once |
| `GET /` | Reports whether the service is healthy |

How it differs from Firecrawl:

- **A crawl is small and answers when it finishes.** It returns every page it
  read, up to 10 by default (`CRAWL_MAX_PAGES`). There is no job to check on
  later, and asking for one (`GET /v2/crawl/<id>`) gets a 404 that explains
  this.
- **Search does not open its results.** It returns each result's title, link
  and description. To read one, scrape it.
- **Some Firecrawl features are not here:** its cloud-only extract, agent,
  research and monitor endpoints; scripted page `actions`; scraping each search
  result (`scrapeOptions`); and the `screenshot`, `summary`, `json` and
  `changeTracking` formats. Asking for one gets an error that says what to use
  instead. For page actions, that is a browser session.
- **Only the main part of a page is kept by default.** rynocrawl keeps the
  page's `main` element, or its only `article`, and drops menus, sidebars,
  small forms and cookie banners. Send `"onlyMainContent": false` to get the
  whole page. Hidden text is removed either way.

The request and reply fields were checked against self-hosted Firecrawl
2.11.900 and against what Firecrawl's Python library (`firecrawl-py` 4.17.0)
sends.

## Browser sessions

Some pages need a person's hands: a cookie banner, a login, a form. A browser
session lets an agent open a tab on the rynocrawl server and work in it,
clicking, typing and scrolling.

Sessions run on a port of their own, over an encrypted connection. The service
makes its own certificate the first time sessions are turned on. No public
authority has signed it, so clients are given its fingerprint, called a pin,
and check it on every connection. Each agent also has its own secret token.

To turn sessions on:

1. Make a token for each agent, and its SHA-256 hash:

   ```bash
   token="$(openssl rand -hex 32)"
   printf %s "$token" | sha256sum | cut -c1-64
   ```

   The agent keeps the token. rynocrawl only needs the hash.
2. List each agent in `SESSION_CALLERS` as `name:mode:hash`. An agent in `act`
   mode may submit forms and type passwords. An agent in `browse` mode may only
   look.
3. Set `SESSION_SOURCES` to the networks your agents connect from.
4. Start the container with `SESSION_PORT` set (3010 in these examples) and
   that port published.
5. Read the certificate's pin from inside the container, and give it to each
   agent. Reading it over the network would trust whatever answered.

   ```bash
   docker exec rynocrawl python -I /app/service.py --tls-pin
   ```

## Using it from an AI assistant

[`mcp/server.py`](mcp/server.py) connects rynocrawl to any assistant that
supports MCP. It needs Python 3.11 or later and nothing else. To add it to
Claude Code:

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  -e RYNOCRAWL_SESSION_URL=https://127.0.0.1:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -- python3 -I /path/to/rynocrawl/mcp/server.py
```

It uses browser sessions as well as the API, so turn sessions on first. Its
other modes, how it stores its token, and the browser tools it offers are in
[`mcp/README.md`](mcp/README.md).

## Configuration

Every setting is an environment variable.

### API

| Setting | Default | Meaning |
|---|---|---|
| `API_PORT` | off | Port for the API |
| `SEARXNG_URL` | none | Address of your SearXNG server; required when `API_PORT` is set |
| `UNATTENDED_CALLERS` | none | Networks of callers that run with nobody watching |
| `CRAWL_MAX_PAGES` | `10` | Most pages in one crawl |
| `CRAWL_MAX_S` | `300` | Most seconds for one crawl |
| `MAP_MAX_LOADS` | `6` | Most `robots.txt` and sitemap downloads for one site listing |
| `MAP_MAX_S` | `100` | Most seconds for one site listing |

For callers in `UNATTENDED_CALLERS`, phrases that try to instruct an AI are
removed from pages as well as marked.

rynocrawl tells SearXNG which caller asked, in the `X-Forwarded-For` header,
so a rate limit on SearXNG can tell callers apart. If SearXNG answers "too
many requests" (HTTP 429), rynocrawl passes that answer on with its reason.

### Pacing

| Setting | Default | Meaning |
|---|---|---|
| `SITE_GAP_MIN_MS` | `3000` | Shortest wait between pages from one site |
| `SITE_GAP_MAX_MS` | `9000` | Longest wait between pages from one site |
| `GLOBAL_PER_MINUTE` | `20` | Pages a minute, all sites together |
| `GLOBAL_PER_HOUR` | `120` | Pages an hour, all sites together; `0` turns this limit off |
| `BLOCK_COOLDOWN_S` | `900` | Seconds to leave a site alone after it blocks rynocrawl |
| `MAX_QUEUE_MS` | `60000` | Longest a request may wait for its turn |

Each wait between pages from one site is picked at random between the two
site settings. A request that would have to wait longer than `MAX_QUEUE_MS` is
answered "too many requests" (HTTP 429) straight away.

### Browser

| Setting | Default | Meaning |
|---|---|---|
| `CAMOUFOX_IDENTITY` | `preset:windows` | Which fingerprint to show: `preset:<os>` or `synthetic:<os>` |
| `CAMOUFOX_LOCALE` | `en-US` | Browser language |
| `CAMOUFOX_TIMEZONE` | `America/New_York` | Browser time zone |
| `CHALLENGE_WAIT_MS` | `15000` | How long a site's "checking your browser" page may take to clear |
| `SETTLE_MS` | `3000` | Extra wait after a page loads |
| `MAX_CONCURRENT_PAGES` | `3` | Pages open at once |
| `RECYCLE_AFTER` | `200` | Pages before the browser restarts |
| `BLOCK_IMAGES` | `false` | Skip downloading images |

`preset:<os>` picks one fingerprint copied from a real computer and keeps it in
`/data` for good. `synthetic:<os>` makes up a new one each time the browser
starts.

### Browser sessions

| Setting | Default | Meaning |
|---|---|---|
| `SESSION_PORT` | off | Port for browser sessions |
| `SESSION_CALLERS` | none | The agents allowed in, as space-separated `name:mode:hash` entries |
| `SESSION_SOURCES` | none | Networks the agents may connect from |
| `SESSION_IDLE_S` | `300` | Seconds of inactivity before a session closes |
| `SESSION_MAX_S` | `1800` | Most seconds a session lasts |
| `SESSION_MAX_TABS` | `4` | Most tabs in one session |
| `SESSION_NAV_TIMEOUT_MS` | `30000` | How long a page may take to open |

An entry in `SESSION_CALLERS` that can't be read is logged and skipped. A
connection from outside `SESSION_SOURCES` is refused.

### Blocked destinations and storage

| Setting | Default | Meaning |
|---|---|---|
| `SESSION_DENY_DOMAINS` | none | Domains, with all their subdomains, that rynocrawl must never open |
| `SESSION_DENY_ADDRS` | none | Public addresses that rynocrawl must never open |
| `PORT` | `3000` | Port for the Firecrawl compatibility endpoints (see [Security](#security)) |
| `DATA_DIR` | `/data` | Where the fingerprint, cookies and keys are kept |

Both block lists apply to the API and to browser sessions.

## Security

- **The API has no password.** Anyone who can reach it can make your server
  open web pages from your internet connection. Keep it on `localhost`, as the
  quick start does, or on a network you trust, or put a proxy that asks for a
  login in front of it.
- **Block your own sites and address.** rynocrawl already refuses private
  addresses. Add your own domains to `SESSION_DENY_DOMAINS` and your public IP
  address to `SESSION_DENY_ADDRS`, so nobody can point it back at you.
- **Port 3000 is for Firecrawl only.** rynocrawl can also act as the browser
  behind a self-hosted Firecrawl server, through `POST /scrape` and
  `GET /health` on `PORT`. That port opens whatever address it is given,
  private ones included, because Firecrawl makes that decision. It is always
  on inside the container. Publish it only to a Firecrawl server you run.
- **Treat `/data` as a secret.** It holds the browser's fingerprint, its
  cookies and the session certificate's private key.
- **Session tokens are never stored.** `SESSION_CALLERS` holds each token's
  hash only.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Responsible use

rynocrawl reads the web at about the pace of one person, and its defaults keep
it there. It reads a site's `robots.txt` only to find its sitemaps, and it
does not follow the crawling rules in that file. Respecting each site's rules
and terms of use is up to you.

## Development

The tests run inside the Docker image with networking switched off. Every
page they open is a small test server inside the container, and searches go
to a stand-in for SearXNG.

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

How the code is laid out, what CI checks, how dependencies are updated, and
how to re-lock `requirements.txt` are in
[docs/development.md](docs/development.md).

## Licence and credits

rynocrawl is released under the [MIT licence](LICENSE).

The browser is [Camoufox](https://github.com/daijro/camoufox). The build
downloads the browser, under the Mozilla Public License 2.0, and its Python
library, under MIT. Searches go through
[SearXNG](https://github.com/searxng/searxng). The logo's lettering is
[JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), under the SIL
Open Font License.

rynocrawl implements Firecrawl's public API so that existing tools work with
it. It is an independent project, not affiliated with Firecrawl or Camoufox.
