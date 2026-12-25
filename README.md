<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lockup-dark.svg">
    <img src="docs/logo/lockup-light.svg" alt="rynocrawl" width="480">
  </picture>
</h1>

<p align="center"><strong>A self-hosted browser your AI agent can hand over to you.</strong></p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#connect-claude-code">Claude Code</a> ·
  <a href="#live-handoff">Live handoff</a> ·
  <a href="docs/api.md">HTTP API</a> ·
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml"><img src="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue.svg" alt="MIT licence"></a>
</p>

> “Our switches run firmware 2.4. Can we go straight to 3.0? Check the
> vendor's upgrade guide and show me the line that answers it.”

Your agent finds the guide. The portal asks you to sign in.

With [**live handoff**](#live-handoff), the agent sends you a one-time link.
Open it and you're looking at **the same tab**. Sign in, complete MFA and
click **Hand back**. Your agent can now read the guide and cite the answer.
You never have to paste a password into chat or copy the guide yourself.

<p align="center">
  <img src="docs/handoff-sign-in.gif" width="800" alt="A handoff link opens on the agent's request. A person signs in to a demo vendor portal, enters a one-time code, reaches the upgrade guide and clicks Hand back.">
  <br>
  <sub>A handoff in the optional <a href="#live-handoff">VNC view</a>, on a demo vendor portal.</sub>
</p>

For public pages, give rynocrawl a URL and get Markdown back, even when
JavaScript builds the page. It can also read PDFs with a text layer, map
a documentation site or crawl a few related pages.

rynocrawl runs [Camoufox](https://github.com/daijro/camoufox), a Firefox
build, on your own hardware. Connect your agent over MCP or call the HTTP API
directly. Your agents share one browser identity and a set of rate limits.
The browser remembers each site's cookies across restarts.

## Quick start

Run the local API with Docker on amd64 or arm64, including Apple Silicon.
The Linux kernel running Docker needs `nf_tables`. One container gives you
**scrape, map and crawl** without a search service or model API key.
[Browser sessions and handoff](#live-handoff) are opt-in.

### 1. Get the code and build the browser image

```bash
git clone --depth 1 --branch v0.3.1 https://github.com/PacketPalantir/rynocrawl.git
cd rynocrawl
IMAGE=rynocrawl:0.3.1
docker build -t "$IMAGE" service/
```

<details>
<summary>Use a signed release image instead</summary>

If the [release notes](https://github.com/PacketPalantir/rynocrawl/releases)
list an image digest for v0.3.1, you can replace the build with the commands
below. Keep the checkout for the MCP client. Paste the digest including its
`sha256:` prefix. Verification requires cosign 3 or later.

```bash
printf 'Image digest from the v0.3.1 release notes: '
read -r DIGEST
IMAGE="ghcr.io/packetpalantir/rynocrawl:0.3.1@$DIGEST"
cosign verify \
  --certificate-identity https://github.com/PacketPalantir/rynocrawl/.github/workflows/release.yml@refs/tags/v0.3.1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  "$IMAGE" && docker pull "$IMAGE"
```

Only continue if verification succeeds. The [verification guide](docs/development.md#checking-a-releases-image)
also covers the software bill of materials and build provenance.

</details>

### 2. Start the service

Use the same shell so `$IMAGE` is still set. Change the time zone to match
your location. This example publishes the API on loopback only. Any process
that can reach it can use it without a key.

```bash
docker run -d --name rynocrawl --init --shm-size 1g --restart unless-stopped \
  --cap-drop ALL --cap-add NET_ADMIN --cap-add SETUID --cap-add SETGID --cap-add SETPCAP \
  --security-opt no-new-privileges:true \
  --read-only -v rynocrawl-data:/data --tmpfs /tmp:nosuid,size=512m \
  --tmpfs /home/camoufox/.cache/fontconfig:uid=10001,gid=10001,mode=0700,size=64m \
  --tmpfs /home/camoufox/.cache/camoufox/fontconfig:uid=10001,gid=10001,mode=0700,size=16m \
  -e API_PORT=3002 -e CAMOUFOX_TIMEZONE=America/New_York \
  -p 127.0.0.1:3002:3002 \
  "$IMAGE"
```

The entrypoint uses those capabilities to install outbound network rules
and switch to UID 10001. It drops all capabilities before the service starts.
See [Docker Compose and deployment options](docs/configuration.md#running-it).

### 3. Read a page

Wait for `"status": "healthy"`, then request a page. Call the API by its IP
address. A host name such as `localhost` gets a 403 unless `API_HOSTS` lists
it.

```bash
curl -fsS --retry 15 --retry-all-errors --retry-delay 2 http://127.0.0.1:3002/
```

```bash
curl -fsS http://127.0.0.1:3002/v2/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/","formats":["markdown"]}'
```

Look for the page text in `data.markdown`, the final URL in
`data.metadata.url` and the site's status in `data.metadata.statusCode`.
An HTTP 200 from the API can still contain a site's error or challenge page.
[See an example response](docs/api.md#example).

## Connect Claude Code

From the checkout on the Docker host, register the included MCP server.
It uses the Python 3.11+ standard library. Keep the whole `mcp/` directory
together if you move it.

```bash
claude mcp add --scope user \
  --env RYNOCRAWL_API_URL=http://127.0.0.1:3002 \
  --transport stdio rynocrawl -- python3 -I "$PWD/mcp/server.py"
claude mcp get rynocrawl
```

Try this in a new conversation.

> Use rynocrawl to read https://docs.python.org/3/library/tomllib.html.
> Can I use this module to update a TOML file and keep its comments?
> Quote the relevant sentence and link to the suggested library.

Other MCP clients can launch the same [stdio server](mcp/README.md) with
`RYNOCRAWL_API_URL` set.

## Live handoff

**Start with a browser session if you expect to sign in.** A standalone
scrape closes its tab when it finishes. If the site blocks that scrape,
the default 15-minute cooldown also applies to new sessions on the site. A
session whose token can ask for a handoff gets one load of the site in that
time, to hand to you.

| Step | What happens |
| --- | --- |
| `browser_open` | The agent opens a session and uses the browser tools to reach the step that needs you. |
| `browser_handoff` | The agent shares a one-time link and explains what it needs. Its actions on the session pause. |
| **Your turn** | Check the site shown above the live tab, complete the step and click **Hand back**. |
| `browser_handoff_wait` | The agent waits for you, then reads the updated page when you hand it back. |

The service listens on the handoff port only while a handoff is active.
**Handing back a signed-in tab gives the agent access to that session.**
Choose an account with only the permissions the task needs.

<details>
<summary>Enable sessions and handoff</summary>

1. [Enable browser sessions](docs/browser-sessions.md#enabling-sessions).
   Publish the separate TLS port, restrict the allowed sources, issue a
   token for the agent and obtain the certificate pin from the container.
   The sign-in example assumes an attended `act` session.
2. [Configure the handoff port](docs/configuration.md#the-handoff). Set
   `HANDOFF_PORT`, `HANDOFF_URL`, `HANDOFF_SOURCES` and `HANDOFF_CALLERS`.
   Publish the port and [configure certificate trust](docs/configuration.md#the-ports-certificate)
   on the device opening the link.
3. [Configure the MCP client](mcp/README.md#settings) with
   `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` and `RYNOCRAWL_HANDOFF=on`.
   Supply the [session token](mcp/README.md#the-token) through a token file or
   the macOS keychain. Reconnect the client.

For tasks that need a full desktop pointer, the optional
[VNC build](docs/configuration.md#the--vnc-image) opens a second browser.
It reloads the page on entry and returns to a blank tab with cookies and
local storage preserved. Use the live view for a form already in progress.

</details>

## API

| Request | Purpose |
| --- | --- |
| `POST /v2/scrape` | Read a page as Markdown or HTML, collect links, take a screenshot or extract PDF text. |
| `POST /v2/map` | Find URLs in a site's sitemaps or on its start page. |
| `POST /v2/crawl` | Follow links within one site and return the pages together, up to 10 by default. |
| `POST /v2/search` | Search through your own [SearXNG](https://docs.searxng.org/) instance when configured. |
| `GET /` | Check health, limits and whether search is available. |

For structured output, configure an
[OpenAI-compatible model](docs/configuration.md#the-json-and-summary-formats).
The HTTP scrape endpoint then accepts `json` and `summary`. These formats send
page text to that model, including text from pages loaded with your cookies.

**Firecrawl compatibility is partial.** Basic scrape, map and search requests
use a subset of Firecrawl's v2 API. For crawls, use the endpoint above or the
bundled MCP server. The Python SDK's `crawl()` does not work: it sends a field
rynocrawl refuses, and it expects a job to poll. rynocrawl returns the pages
in one response. Upstream
`firecrawl-mcp` also sends unsupported fields. Check the
[API differences](docs/api.md#firecrawl-compatibility)
and [ignored options](docs/api.md#fields-accepted-and-ignored), including
`zeroDataRetention`, before migrating a client.

## Security

rynocrawl is built for one person's trusted agents. Anyone who can reach
an unkeyed API can browse through your connection. Keep it on loopback or
[configure API keys](docs/configuration.md#api-keys) and use a TLS proxy for
remote access. Protect the `/data` volume and its backups like credentials.

- The browser proxy refuses private addresses. The container also enforces
  [outbound network rules](docs/configuration.md#the-egress-rules).
- The service [screens page content](docs/api.md#prompt-injection-screening)
  for known prompt-injection patterns. Treat every page as untrusted input.
- The MCP client can [fill a field from 1Password](mcp/README.md#typing-a-secret).
  Review the [limits of masking](SECURITY.md#known-limits) and
  [browse mode](docs/browser-sessions.md#browse-mode) before granting account access.

See [SECURITY.md](SECURITY.md) for the threat model and private reporting.

## Responsible use

Default limits allow 20 page loads per minute and 120 per hour across all
agents, with a 3–9 second gap between loads on the same site. This suits
personal research and small crawls. rynocrawl reads `robots.txt` for sitemap
discovery only. You are responsible for respecting site rules and terms.

## Contributing

See [Contributing](CONTRIBUTING.md) for pull requests, the
[development guide](docs/development.md) for tests and benchmarks, and the
[changelog](CHANGELOG.md) for release notes.

## Licence and credits

rynocrawl is an independent project under the [MIT licence](LICENSE). It has
no affiliation with Firecrawl or Camoufox.

<details>
<summary>Upstream projects, image components and licences</summary>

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

Image components retain their own licences. See the release image's SBOM
for package versions and declared licences.

- Debian 12, from the `python:3.13-slim-bookworm` base, and the Debian packages
  `service/install.sh` adds, including GTK, X11, ALSA, D-Bus, fonts, CA certificates and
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

</details>
