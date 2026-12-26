<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lockup-dark.svg">
    <img src="docs/logo/lockup-light.svg" alt="rynocrawl" width="480">
  </picture>
</h1>

<p align="center"><strong>Self-hosted web scraping and browser automation for AI agents, with live human handoff.</strong></p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#connect-your-agent">Connect your agent</a> ·
  <a href="#live-handoff">Live handoff</a> ·
  <a href="docs/api.md">HTTP API</a> ·
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml"><img src="https://github.com/PacketPalantir/rynocrawl/actions/workflows/quality.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT license"></a>
</p>

rynocrawl runs [Camoufox](https://github.com/daijro/camoufox), a Firefox-based
browser, in a Docker container. Agents use it through an MCP server or through
an HTTP API that implements a subset of Firecrawl's v2 API.

- **Scrape** a page, including JavaScript content, and get Markdown, HTML,
  links, or a screenshot. You can also extract text from PDFs with a text layer.
- **Map** a site to discover its URLs, or **crawl** up to 10 pages by default
  and get the results in one response.
- **Search** the web through your own
  [SearXNG](https://docs.searxng.org/) instance.
- **Open a browser session** to navigate, click, and type across multiple pages.

All agents share one browser identity and one set of rate limits. Cookies from
scrape requests are stored per site and persist across restarts.

> Can we upgrade our switches directly from firmware 2.4 to 3.0? Quote the
> relevant line from the vendor's upgrade guide.

The guide is behind a login. Your agent sends you a one-time
[live handoff](#live-handoff) link. Check the domain, sign in, complete MFA,
and click **Hand back**. Your agent can now read the guide and quote the answer.

<p align="center">
  <img src="docs/handoff-sign-in.gif" width="800" alt="A handoff link opens on the agent's request. A person signs in to a demo vendor portal, enters a one-time code, reaches the upgrade guide, and clicks Hand back.">
  <br>
  <sub>Live handoff in the optional <a href="#vnc-view">VNC view</a>, using a demo vendor portal.</sub>
</p>

## Quick start

To run the local HTTP API, you need Docker with Compose 2.24 or later on
amd64 or arm64. The Docker host's kernel must support `nf_tables`.

The default deployment supports scrape, map, and crawl. Search requires
SearXNG. To enable browser sessions and live handoff,
[connect your agent](#connect-your-agent).

### 1. Clone the repository

```bash
git clone --depth 1 --branch v0.3.2 https://github.com/PacketPalantir/rynocrawl.git
cd rynocrawl
```

### 2. Start the service

Compose uses the published release image by default. To verify its signature
or build a local image, choose one of the options below before starting the
service.

<details>
<summary>Verify the image signature before starting the service</summary>

Verification requires cosign 3 or later. Copy the image digest, including the
`sha256:` prefix, from the
[release notes](https://github.com/PacketPalantir/rynocrawl/releases).

```bash
printf 'Image digest from the v0.3.2 release notes: '
read -r DIGEST
IMAGE="ghcr.io/packetpalantir/rynocrawl:0.3.2@$DIGEST"
cosign verify \
  --certificate-identity https://github.com/PacketPalantir/rynocrawl/.github/workflows/release.yml@refs/tags/v0.3.2 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  "$IMAGE" && echo "RYNOCRAWL_IMAGE=$IMAGE" >> .env
```

On success, the command pins the verified image digest in `.env`.
**If verification fails, stop here.** Starting Compose without the pin could
run an unverified image. The
[verification guide](docs/development.md#checking-a-releases-image) also covers
the SBOM and build provenance.

</details>

<details>
<summary>Build the image from source</summary>

```bash
docker build -t rynocrawl:local service/ &&
  echo 'RYNOCRAWL_IMAGE=rynocrawl:local' >> .env
```

</details>

The browser's time zone defaults to `America/New_York`. To match the time zone
of your public IP, set `CAMOUFOX_TIMEZONE` in the repository's `.env` file
(for example, `CAMOUFOX_TIMEZONE=Europe/London`).

Start the service and wait for the health check to pass.

```bash
docker compose up -d --wait
```

By default, `compose.yaml` publishes the API on `127.0.0.1:3002`. Any
process that can reach this port can use the API without authentication
unless you set [`API_KEYS`](docs/configuration.md#api-keys).

The container entrypoint uses `NET_ADMIN`, `SETUID`, `SETGID`, and `SETPCAP`
to load the egress firewall rules and switch to UID 10001. It drops all
capabilities before starting the service. See
[Running it](docs/configuration.md#running-it) for other deployment options.

### 3. Scrape a page

```bash
curl -fsS http://127.0.0.1:3002/v2/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/","formats":["markdown"]}'
```

Use an IP address in the API URL. To prevent DNS rebinding, the API returns 403
for any host name that is not listed in `API_HOSTS`, including `localhost`.

The response contains the page content in `data.markdown`, the final URL in
`data.metadata.url`, and the site's HTTP status in `data.metadata.statusCode`.
An HTTP 200 from the API does not mean that the site returned the requested
page. The content can be an error page or a bot challenge. See the
[example response](docs/api.md#example).

## Connect your agent

`rynocrawl-mcp` is a stdio MCP server. It runs on the same machine as the agent
and connects to the rynocrawl service over TLS. The service can run on another
machine.

### 1. Configure the service

The setup script requires Python 3.11 or later on the Docker host.
Run it from the repository root.

```bash
python3 -I setup_server.py
```

The script prompts for the host address that agents connect to. The default,
`127.0.0.1`, supports only agents on the Docker host. For any other address, the
script also prompts for the client addresses or networks to allow.

It then enables browser sessions and [live handoff](#live-handoff), writes the
settings to `.env`, restarts the service, and prints a connection string. The
connection string contains the service address, a TLS public key pin, and an
access token. **Treat the connection string as a secret.**

- The token grants `act` access, which allows the agent to submit forms and
  enter credentials. [Browse mode](docs/browser-sessions.md#browse-mode) is more
  restrictive.
- The script rejects a non-loopback address if Docker does not preserve client
  source addresses, because the service could not enforce the allowlist.

### 2. Connect the agent

On the agent's machine, run the command that `setup_server.py` prints.
Paste the connection string when prompted.

On the Docker host, the command runs `mcp/server.py` from the checkout.
For a remote agent, the script prints this command, which requires
[uv](https://docs.astral.sh/uv/) and Git.

```bash
uvx --from "git+https://github.com/PacketPalantir/rynocrawl@v0.3.2#subdirectory=mcp" rynocrawl-mcp connect
```

The `connect` command verifies the service's public key before it sends the
token, and saves the connection in `~/.config/rynocrawl`. If Claude Code is
installed, it offers to register the MCP server. Otherwise, it prints the
command to configure as a stdio server in another MCP client. No environment
variables are required.

Handoff links use HTTPS with a certificate issued by a CA that the service
generates. `connect` saves the CA certificate in the same directory. Install it
on each device that opens handoff links, or
[configure a publicly trusted certificate](docs/configuration.md#the-ports-certificate).

To test the connection, start a new agent session and try this prompt.

> Use rynocrawl to read https://docs.python.org/3/library/tomllib.html.
> Does this module support writing TOML files? Quote the sentence that answers
> the question.

### Change or remove the configuration

To change the address or the allowed clients, run `setup_server.py` again. A new
address also generates a new token, so existing agents must reconnect.

To disable browser sessions and live handoff, delete the generated block from
`.env` and run `docker compose up -d --wait`.

For multiple tokens, `browse` tokens, or deployments without Compose, see
[Enabling sessions](docs/browser-sessions.md#enabling-sessions) and the
[MCP server settings](mcp/README.md#settings).

## Live handoff

Live handoff allows a person to complete a step in the agent's browser session,
such as a login or an MFA prompt.

1. The agent opens a session with `browser_open` and navigates to the page that
   requires a person.
2. The agent calls `browser_handoff`, which returns a one-time link. The service
   rejects the agent's actions on the session until the handoff ends.
3. You open the link, verify the site shown above the page, complete the step,
   and click **Hand back**.
4. `browser_handoff_wait` returns, and the agent continues in the same session.

**After you hand back an authenticated session, the agent can act as that
account.** Use an account with the minimum required permissions.

The service listens on the handoff port only while a handoff is active.

For sites that require authentication, use a browser session from the start. A
scrape request closes its page when it completes. If a site blocks a request,
the service stops loading that site for 15 minutes by default. During this
cooldown, a handoff-enabled session can load the site once so that a person can
complete the challenge.

### VNC view

The default live view streams the session's current tab. It limits the rate of
pointer events and generates the pointer path between them. The optional VNC
view passes the person's own pointer movement to the page, which some drag
operations and challenges require.

The published image does not include the VNC view, because its X server and
noVNC increase the image size by about 224 MB, and each VNC handoff runs a
second browser. To enable it, build the
[`-vnc` image](docs/configuration.md#the--vnc-image) and set `HANDOFF_VNC=on`.

Opening the VNC view reloads the page and discards unsaved form input. When the
handoff ends, the session has a blank tab. Its cookies, localStorage, and
IndexedDB data are preserved.

## HTTP API

| Endpoint | Description |
| --- | --- |
| `POST /v2/scrape` | Return a page as Markdown, HTML, links, or a screenshot, or extract text from a PDF. |
| `POST /v2/map` | List a site's URLs from its sitemaps or start page. |
| `POST /v2/crawl` | Crawl one site synchronously and return all pages in one response. |
| `POST /v2/search` | Search through the configured SearXNG instance. |
| `GET /` | Return health status, limits, and search availability. |

The `json` and `summary` scrape formats require an
[OpenAI-compatible API](docs/configuration.md#the-json-and-summary-formats). The
service sends page content to that API, including content from pages loaded with
stored cookies.

### Firecrawl compatibility

- With the Firecrawl Python SDK (tested with `firecrawl-py` 4.17.0 and 4.63.0),
  use `scrape()`, `search()`, or `map()`. For crawls, call `POST /v2/crawl`
  directly. The API rejects the SDK's `crawl()` request because it contains
  unsupported fields. The SDK also expects a job ID, but rynocrawl returns the
  pages in the same response.
- With `firecrawl-mcp` 3.43.1 or later, use only the search, scrape, map, and
  crawl tools.
- Some options are [accepted but ignored](docs/api.md#fields-accepted-and-ignored),
  including `zeroDataRetention`.

See the [API differences](docs/api.md#firecrawl-compatibility) before you
migrate a client.

## Security

rynocrawl is designed for a single operator and trusted agents.

- **API access:** Without `API_KEYS`, any client that can reach the API can load
  pages through your network connection. Keep port 3002 on loopback. For remote
  agents, use the TLS port that [`setup_server.py`](#connect-your-agent)
  configures.
- **Stored data:** The `/data` volume contains cookies and a TLS private key.
  Protect the volume and its backups as you would other credentials.
- **Network restrictions:** The browser's proxy blocks private addresses, and
  the container enforces
  [egress firewall rules](docs/configuration.md#the-egress-rules).
- **Prompt injection:** The service
  [screens page content](docs/api.md#prompt-injection-screening) for known
  patterns. Screening does not detect every attack. Treat all page content as
  untrusted.
- **Credentials:** The MCP server can
  [enter values from 1Password](mcp/README.md#typing-a-secret). The service
  masks passwords and other concealed values in its responses. Review the
  [limits of masking](SECURITY.md#known-limits) and
  [browse mode](docs/browser-sessions.md#browse-mode) before you give an agent
  access to an account.

See [SECURITY.md](SECURITY.md) for the threat model and vulnerability reporting.

## Rate limits and responsible use

The default limits are 20 page loads per minute and 120 per hour across all
agents, with a random delay of 3 to 9 seconds between loads from the same site.
See [Pacing](docs/configuration.md#pacing) to change them.

rynocrawl uses `robots.txt` only to discover sitemaps and does not enforce its
access rules. You are responsible for complying with each site's terms and
crawling policies.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for pull requests, the
[development guide](docs/development.md) for tests and benchmarks, and the
[changelog](CHANGELOG.md) for release notes.

<a name="licence-and-credits"></a>

## License and credits

rynocrawl is an independent project under the [MIT License](LICENSE). It is not
affiliated with Firecrawl or Camoufox.

<details>
<summary>Upstream projects, image components, and licenses</summary>

The build downloads [Camoufox](https://github.com/daijro/camoufox). Its browser
is licensed under the Mozilla Public License 2.0, and its Python library under
the MIT License. The search endpoint uses
[SearXNG](https://github.com/searxng/searxng). The logo uses
[JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), licensed under the
SIL Open Font License.

The class and ID names that identify boilerplate and content containers, and the
thresholds of the link-density test, come from
[Trafilatura](https://github.com/adbar/trafilatura) 2.4.0 by Adrien Barbaresi,
licensed under the Apache License 2.0.
[`service/rynocrawl/boilerplate.py`](service/rynocrawl/boilerplate.py) contains
them and documents the changes. The license text is in
[`service/rynocrawl/trafilatura-LICENSE.txt`](service/rynocrawl/trafilatura-LICENSE.txt).

Image components retain their own licenses. The release image's SBOM lists
package versions and declared licenses.

- Debian 12, from the `python:3.13-slim-bookworm` base image, and the Debian
  packages that `service/install.sh` installs, including GTK, X11, ALSA, D-Bus,
  fonts, CA certificates, and nftables. Many of them are licensed under the GPL
  or LGPL. Each package's license is in the image at
  `/usr/share/doc/<package>/copyright`. Debian archives the source of every
  version it has shipped at [snapshot.debian.org](https://snapshot.debian.org/).
- Python 3.13, under the Python Software Foundation License, and the Python
  packages in `service/requirements.txt`, each under its own license.
- The Camoufox browser, under the Mozilla Public License 2.0. Its source is
  available from the Camoufox repository linked above.

The `-vnc` image, built with `--build-arg VNC=on`, includes additional
components. Debian's [TigerVNC](https://github.com/TigerVNC/tigervnc) X server is
licensed under GPL-2.0. Its Mesa and LLVM dependencies are licensed under MIT
and Apache-2.0 with the LLVM exception. Its Perl dependency is licensed under
the GPL or the Artistic License. [noVNC](https://github.com/novnc/noVNC) is
licensed under MPL-2.0, and its pako library under MIT and Zlib. The default
image does not include these components.

</details>
