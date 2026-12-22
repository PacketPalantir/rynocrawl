<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lockup-dark.svg">
    <img src="docs/logo/lockup-light.svg" alt="rynocrawl" width="640">
  </picture>
</h1>

<p align="center">A self-hosted browser for AI agents, for the pages a plain fetch cannot read.</p>

<p align="center">
  <a href="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml"><img src="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue.svg" alt="MIT licence"></a>
</p>

An agent asks for a web page that you can read in your own browser without
trouble, and gets nothing it can use. The site's bot filter refuses its fetch,
or the page needs JavaScript and comes back empty.

rynocrawl gives the agent a real browser on your own server for pages like
that. Pages load in [Camoufox](https://github.com/daijro/camoufox), a Firefox
build, so content that JavaScript adds is there to read. PDFs are read too.
The browser keeps one consistent identity and each site's cookies, and it
loads pages at one person's pace. The agent can search, read a page as
Markdown, map or crawl a site, or open a session and click, type and scroll
through cookie banners, logins and forms.

Every load leaves from one internet connection, with that one identity.
rynocrawl is built for one person's agents on their own connection. It is not
for high-volume scraping, for many users behind one exit address, or for
untrusted callers on an open API.

## Features

- **Browser sessions an agent drives.** An agent opens a session and reads the
  page as an accessibility snapshot, with a ref on each element. It clicks,
  types, presses keys, selects and scrolls by those refs, and lists, switches
  and closes tabs. A token in `act` mode can submit forms. A token in
  `browse` mode can only read.
- **Secrets from a password vault.** The MCP client reads a field from a
  1Password item, and the service types it at a person's pace. It goes only
  into an https page on one of the item's own hosts, and a password only into
  a password field. A concealed value, such as a password, shows as
  `[secret]` in every reply after that.
- **A person finishes what the agent cannot.** An agent can hand its session
  to a person, who opens a link and finishes the page in their own browser,
  such as a bot wall's challenge. The live view streams the tab and relays
  clicks and keys. An optional `-vnc` image adds a VNC view, for a challenge
  that scores real pointer movement. What the person types comes back to the
  agent as `[secret]`.
- **One identity, one reader's pace.** The browser presents one fingerprint,
  copied from a real computer, and keeps cookies for each site, so a site sees
  the same visitor each time. By default the Pacer leaves a random 3 to 9
  seconds between pages of one site, and allows 20 pages a minute and 120 an
  hour across all sites.
- **Prompt-injection screening.** Phrases aimed at an AI reader are flagged in
  a page's text, hidden text, links, attributes and metadata, and in every
  session reply. For a caller that runs with nobody watching, they are cut as
  well. Text that no reader can see is always removed.
- **Private addresses refused.** Every connection a load or a session makes
  goes through the Guard, a proxy inside the service that refuses private and
  denied addresses. Egress rules in the container's network namespace refuse
  the same for a connection that goes around it.
- **MCP client.** One Python file, with no dependencies, connects Claude Code
  and other MCP clients. It offers search, scrape, map and crawl, and a tool
  for each browser action.
- **Web search, if you want it.** Search goes through your own
  [SearXNG](https://docs.searxng.org/) instance. Without one, everything else
  works.
- **Search engines' results pages left alone, on request.** With
  `REFUSE_RESULTS_PAGES` on, the service refuses a search engine's results
  page, in the API and in sessions, so one caller cannot get the shared
  identity blocked by an engine. It is off by default.
- **Firecrawl's v2 API.** Scrape, search, map and crawl take
  [Firecrawl](https://github.com/firecrawl/firecrawl)'s field names and give
  its responses. `firecrawl-py` and Open WebUI's Firecrawl loader work with
  rynocrawl once they point at it. Crawls are synchronous. Firecrawl's hosted
  features, such as extract and page actions, are not offered.
  [docs/api.md](docs/api.md) lists the differences. Upstream's
  `firecrawl-mcp` does not work: since its version 3.25.0, its search sends
  fields that rynocrawl refuses. Use rynocrawl's own MCP client.

## Requirements

- Docker on an x86-64 or arm64 host, with nf_tables in the kernel that runs
  the containers. Each release publishes the image for amd64 and arm64, each
  built and tested natively on its own architecture. Docker pulls the one
  for its host, and `docker build` builds for the host, Apple Silicon
  included. In Docker on a Mac, the browser presents a macOS identity by
  default. [Browser](docs/configuration.md#browser) says why, and how it
  knows a Mac's Docker VM.
- For web search, a [SearXNG](https://docs.searxng.org/) instance with the
  JSON format enabled. Without one, search is off and the rest of the API
  works.

## Quick start

Each release publishes the image to GitHub's container registry, signed, with
an SBOM and build provenance attached. Pull a release:

```bash
IMAGE=ghcr.io/packetpalantir/rynocrawl:0.3.0
docker pull "$IMAGE"
```

A digest names one image for good. To run exactly the image a release built,
pin the digest that the release's notes give. Then check its signature with
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 3 or
later:

```bash
IMAGE=ghcr.io/packetpalantir/rynocrawl:0.3.0@sha256:<digest from the release notes>
cosign verify \
  --certificate-identity https://github.com/PacketPalantir/rynocrawl/.github/workflows/release.yml@refs/tags/v0.3.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  "$IMAGE"
```

cosign checks that the release workflow at tag `v0.3.0` of this repository
signed that digest.
[Checking a release's image](docs/development.md#checking-a-releases-image)
shows how to check the SBOM and the provenance too.

To build the image from source instead, at a release's tag:

```bash
git clone --branch v0.3.0 https://github.com/PacketPalantir/rynocrawl.git
cd rynocrawl
docker build -t rynocrawl service/
IMAGE=rynocrawl
```

Start the service with its API on port 3002:

```bash
docker run -d --name rynocrawl --init --shm-size 1g --restart unless-stopped \
  --cap-drop ALL --cap-add NET_ADMIN --cap-add SETUID --cap-add SETGID --cap-add SETPCAP \
  --security-opt no-new-privileges:true \
  --read-only -v rynocrawl-data:/data --tmpfs /tmp:nosuid,size=512m \
  --tmpfs /home/camoufox/.cache/fontconfig:uid=10001,gid=10001,mode=0700,size=64m \
  --tmpfs /home/camoufox/.cache/camoufox/fontconfig:uid=10001,gid=10001,mode=0700,size=16m \
  -e API_PORT=3002 \
  -e SEARXNG_URL=http://searxng.example:8080 \
  -e CAMOUFOX_TIMEZONE=Europe/London \
  -p 127.0.0.1:3002:3002 \
  "$IMAGE"
```

This example runs the API without a key, so it publishes it on `127.0.0.1`
only. With `API_KEYS` set, every caller needs a key
([API keys](docs/configuration.md#api-keys)). The container starts as root to
load its egress rules, then runs the service as uid 10001 with no
capabilities. It needs the four capabilities above for that, and no `--user`.
`--read-only` keeps the service from changing the image's files, the
browser's among them. The tmpfs mounts hold what it writes outside `/data`.
`SEARXNG_URL` turns on search. Its host must resolve when the container
starts. Leave it out to run without search.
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

`firecrawl-py` works too. Set the API URL to `http://127.0.0.1:3002`. Without
`API_KEYS`, rynocrawl does not check the API key. Any value works. With
`API_KEYS` set, give `firecrawl-py` a key it holds.

## Using it from an AI assistant

[`mcp/server.py`](mcp/server.py) connects rynocrawl to any MCP client. It
requires Python 3.11 or later and nothing else. Its code is the
`mcp/rynocrawl_mcp/` package beside it, so a copy on another host takes the
whole `mcp/` directory. To add it to Claude Code:

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  -- python3 -I /path/to/rynocrawl/mcp/server.py
```

That gives scrape, map and crawl, and search when the service has
`SEARXNG_URL`. For a service with `API_KEYS`, `RYNOCRAWL_API_KEY_FILE` names
a file that holds the client's key. With browser sessions enabled on the
service, `RYNOCRAWL_SESSION_URL` and `RYNOCRAWL_SESSION_PIN` add the
`browser_*` tools. [mcp/README.md](mcp/README.md) covers each of these, and
where the client keeps the session token.
[docs/browser-sessions.md](docs/browser-sessions.md) explains how to enable
sessions and issue a token to each agent.

## API

| Request | Description |
|---|---|
| `POST /v2/scrape` | Reads one page as `markdown`, `html`, `rawHtml`, `links` or a screenshot, and with a model set, as `json` or a `summary` |
| `POST /v2/search` | Searches the web through SearXNG, when `SEARXNG_URL` is set |
| `POST /v2/map` | Lists a site's pages from its sitemaps, or from the links on its start page |
| `POST /v2/crawl` | Reads several pages of one site and returns them together |
| `GET /` | Reports the service's health, the browser's version, the egress rules' state, the Pacer's counts, the API's limits and whether search is on |

Browser sessions run on a port of their own, over TLS with a pinned key. Each
agent has its own token.

## Documentation

- [Configuration](docs/configuration.md): environment variables and deployment
  notes
- [API](docs/api.md): the `/v2` API, its refusals, and its differences from
  Firecrawl's
- [Browser sessions](docs/browser-sessions.md): enabling sessions, issuing
  tokens, and what a session does
- [MCP client](mcp/README.md): modes, settings and tools
- [Development](docs/development.md): code layout, tests and CI

## Security

- By default the API takes no key. Anyone who can reach it can load pages
  through your connection. Keep it on `127.0.0.1` or a trusted network, or
  set `API_KEYS` so that every caller needs a key. `GET /` stays open for
  health checks.
- A key crosses the network in the clear, since the API speaks plain HTTP.
  For a caller on another network, put a TLS proxy in front of the API.
- The API refuses requests that only a web page would send, so a page open
  in a browser on your network cannot use it as a proxy. A caller must name
  the service by IP address, send no `Origin` header, and POST
  `application/json`.
- The container's egress rules refuse private addresses and every protocol
  but DNS and TCP, even for a connection that bypasses the service's proxy.
- The `/data` volume holds the browser's cookies and the session certificate's
  private key. Treat it as a secret.
- The `json` and `summary` formats send the page's text to the model that
  `EXTRACT_URL` names. A page loaded with a caller's `Cookie` may be a
  signed-in page. Its text goes to the model too.
- The model is given the page with what trips a prompt-injection rule cut
  out. The page sits in a block the model is told holds data. The model has
  no tools. Its reply is scanned with the same rules before the caller reads
  it. The rules match phrasings they know. An instruction reworded past them
  still reaches the model, and can shape what it writes.

To report a vulnerability, see [SECURITY.md](SECURITY.md). It also describes
the threat model, each control and its known limits.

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

The class and id names that mark page furniture and content containers, and
the thresholds of the link-density test, come from
[Trafilatura](https://github.com/adbar/trafilatura) 2.4.0 by Adrien
Barbaresi, under the Apache License 2.0.
[`service/rynocrawl/boilerplate.py`](service/rynocrawl/boilerplate.py) holds
them and says what was changed. The licence's text is in
[`service/rynocrawl/trafilatura-LICENSE.txt`](service/rynocrawl/trafilatura-LICENSE.txt).

The published image carries the software it runs on, each part under its own
licence. The SBOM attached to each release lists every package in it, with its
version and the licence it declares.

- Debian 12, from the `python:3.13-slim-bookworm` base, and the Debian packages
  `service/install.sh` adds: GTK, X11, ALSA, D-Bus, fonts, CA certificates and
  nftables. Many of them are GPL or LGPL. Each package's licence is in the
  image at `/usr/share/doc/<package>/copyright`. Debian keeps the source of
  every version it has shipped at
  [snapshot.debian.org](https://snapshot.debian.org/).
- Python 3.13, under the Python Software Foundation License, and the Python
  packages in `service/requirements.txt`, each under its own licence.
- Camoufox's browser, under the Mozilla Public License 2.0. Its source is at
  the Camoufox link above.

The `-vnc` image, built with `--build-arg VNC=on`, adds more. Debian's
[TigerVNC](https://github.com/TigerVNC/tigervnc) X server is GPL-2.0, and
the Mesa and LLVM libraries it pulls in are MIT and Apache-2.0 with the LLVM
exception. Perl, which it also pulls in, is under the GPL or the Artistic
License. [noVNC](https://github.com/novnc/noVNC) is MPL-2.0, with its pako
library under MIT and Zlib. The default image carries none of them.

rynocrawl offers a Firecrawl-compatible API so that existing tools work with
it. It is an independent project with no affiliation to Firecrawl or Camoufox.
