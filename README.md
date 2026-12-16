<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lockup-dark.svg">
    <img src="docs/logo/lockup-light.svg" alt="rynocrawl" width="640">
  </picture>
</h1>

<p align="center">A self-hosted web reader for AI agents, with a Firecrawl-compatible API.</p>

<p align="center">
  <a href="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml"><img src="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue.svg" alt="MIT licence"></a>
</p>

rynocrawl loads web pages in a real browser on your own server and returns
their text as Markdown, ready for a language model to read. Tools built for
[Firecrawl](https://github.com/firecrawl/firecrawl) work with it once they
point at your server.

It is designed to run from a single internet connection. It paces its requests
like one person reading, and websites see the same browser on every visit.

## Features

- **Firecrawl-compatible API.** Scrape, search, map and crawl, with
  Firecrawl's field names and responses.
- **Real browser rendering.** Pages load in
  [Camoufox](https://github.com/daijro/camoufox), a Firefox build, so content
  added by JavaScript is included. PDFs are supported too.
- **One consistent identity.** The browser presents a single fingerprint
  copied from a real computer and keeps cookies for each site.
- **Paced requests.** Per-site and overall limits hold the load to about one
  person's reading pace.
- **Private-network guard.** Internal and private addresses are refused, by a
  proxy inside the service and again by egress rules in the container.
- **Prompt-injection screening.** Text no reader can see is removed, and
  phrases aimed at an AI reader are flagged, in hidden text, links and
  attributes too.
- **Browser sessions.** Agents can click, type and scroll through cookie
  banners, logins and forms.
- **MCP client.** A single Python file connects Claude Code and other MCP
  clients.

## Requirements

- Docker on an x86-64 host, with nf_tables in the kernel that runs the
  containers. The image is built for x86-64 only. On ARM, including Apple
  Silicon, `docker build --platform linux/amd64` builds it under emulation,
  which is slow.
- For web search, a [SearXNG](https://docs.searxng.org/) instance with the
  JSON format enabled. Without one, search is off and the rest of the API
  works.

## Quick start

Build the image and start the service with its API on port 3002:

```bash
git clone https://github.com/PacketPalantir/rynocrawl.git
cd rynocrawl
docker build -t rynocrawl service/

docker run -d --name rynocrawl --init --shm-size 1g --restart unless-stopped \
  --cap-drop ALL --cap-add NET_ADMIN --cap-add SETUID --cap-add SETGID --cap-add SETPCAP \
  --security-opt no-new-privileges:true \
  -v rynocrawl-data:/data --tmpfs /tmp:nosuid,size=512m \
  -e API_PORT=3002 \
  -e SEARXNG_URL=http://searxng.example:8080 \
  -e CAMOUFOX_TIMEZONE=Europe/London \
  -p 127.0.0.1:3002:3002 \
  rynocrawl
```

The API has no authentication, so this example publishes it on `127.0.0.1`
only. The container starts as root to load its egress rules, then runs the
service as uid 10001 with no capabilities. It needs the four capabilities
above for that, and no `--user`. `SEARXNG_URL` turns on search. Its host must
resolve when the container starts. Leave it out to run without search.
[docs/configuration.md](docs/configuration.md) explains the container, the data
volume, the time zone and every other setting.

Check that the service is running, then scrape a page. Call the API by its
IP address: it refuses a host name, such as `localhost`, unless the name is
listed in `API_HOSTS`.

```bash
curl http://127.0.0.1:3002/
curl -s http://127.0.0.1:3002/v2/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'
```

The response holds the page as Markdown, with metadata such as its title,
final URL and status code:

```json
{
  "success": true,
  "data": {
    "markdown": "This domain is for use in documentation examples without needing permission. ...",
    "metadata": {"title": "Example Domain", "url": "https://example.com/", "statusCode": 200}
  }
}
```

Firecrawl's client libraries also work. Set the API URL to
`http://127.0.0.1:3002` and use any value as the API key, which rynocrawl does
not check.

## API

| Request | Description |
|---|---|
| `POST /v2/scrape` | Reads one page as `markdown`, `html`, `rawHtml` or `links` |
| `POST /v2/search` | Searches the web through SearXNG, when `SEARXNG_URL` is set |
| `POST /v2/map` | Lists a site's pages from its sitemaps, or from the links on its start page |
| `POST /v2/crawl` | Reads several pages of one site and returns them together |
| `GET /` | Reports the service's health, the browser's version, the egress rules' state, the Pacer's counts, the API's limits and whether search is on |

The API is compatible with Firecrawl's v2 API, with a few differences such as
synchronous crawls. [docs/api.md](docs/api.md) lists them.

## Using it from an AI assistant

[`mcp/server.py`](mcp/server.py) connects rynocrawl to any MCP client. It
requires Python 3.11 or later and nothing else. To add it to Claude Code:

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  -- python3 -I /path/to/rynocrawl/mcp/server.py
```

That gives scrape, map and crawl, and search when the service has
`SEARXNG_URL`. With browser sessions enabled on the service,
`RYNOCRAWL_SESSION_URL` and `RYNOCRAWL_SESSION_PIN` add the `browser_*` tools.
[mcp/README.md](mcp/README.md) covers both, and where the client keeps the
session token.

## Documentation

- [Configuration](docs/configuration.md): environment variables and deployment
  notes
- [API](docs/api.md): differences from Firecrawl's API
- [Browser sessions](docs/browser-sessions.md): enabling sessions and issuing
  tokens
- [MCP client](mcp/README.md): modes, settings and tools
- [Development](docs/development.md): code layout, tests and CI

## Security

- The API has no authentication, and anyone who can reach it can load pages
  through your connection. Keep it on `127.0.0.1` or a trusted network, or put
  an authenticating proxy in front of it.
- The API refuses requests that only a web page would send, so a page open
  in a browser on your network cannot use it as a proxy. A caller must name
  the service by IP address, send no `Origin` header, and POST
  `application/json`.
- The container's egress rules refuse private addresses and every protocol
  but DNS and TCP, even for a connection that bypasses the service's proxy.
- The `/data` volume holds the browser's cookies and the session certificate's
  private key. Treat it as a secret.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Responsible use

The defaults keep rynocrawl at roughly one person's reading pace. It reads
`robots.txt` only to find sitemaps and does not enforce its crawl rules. You
are responsible for respecting each site's rules and terms of use.

## Contributing

Bug reports and pull requests are welcome.
[CONTRIBUTING.md](CONTRIBUTING.md) explains how to run the tests and what CI
checks.

## Licence and credits

rynocrawl is released under the [MIT licence](LICENSE).

The build downloads [Camoufox](https://github.com/daijro/camoufox). Its browser
is licensed under the Mozilla Public License 2.0, and its Python library under
MIT. Searches go through [SearXNG](https://github.com/searxng/searxng). The
logo is set in [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono),
under the SIL Open Font License.

rynocrawl offers a Firecrawl-compatible API so that existing tools work with
it. It is an independent project with no affiliation to Firecrawl or Camoufox.
