# rynocrawl MCP client

`server.py` is an MCP server that gives assistants such as Claude Code access
to rynocrawl's search, scrape, map and crawl tools and to its browser
sessions. It is a single file that uses only the Python standard library.

It requires Python 3.11 or later. On macOS, use a `python3` from Homebrew or
python.org, because Apple's `/usr/bin/python3` is version 3.9.

Upstream's `firecrawl-mcp` does not work with rynocrawl. Since version 3.25.0
its search sends `toolDetail` and `domainTools`, which rynocrawl's strict
schema rejects. This client sends each endpoint only the fields on its
allowlist.

## Modes

| Mode | Command | Requires |
|---|---|---|
| All tools | `server.py` | `RYNOCRAWL_API_URL`, `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Check the API after a change | `server.py --self-test` | `RYNOCRAWL_API_URL` |
| Store the session token | `server.py --login` | `RYNOCRAWL_SESSION_TOKEN_REF` |
| Browser only, token in a file | `server.py --browser-only --token-file <path>` | `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Browser only, behind a relay | `server.py --browser-only --relay http://127.0.0.1:<port>` | Nothing |

## Settings

All settings are environment variables. A mode that is missing a required
setting exits with an error that names it. No addresses are built in.

| Setting | Description |
|---|---|
| `RYNOCRAWL_API_URL` | The `/v2` API, for example `http://rynocrawl.example:3002` |
| `RYNOCRAWL_SESSION_URL` | The session API, for example `https://rynocrawl.example:3010` |
| `RYNOCRAWL_SESSION_PIN` | The session key's pin: `sha256//` followed by 44 base64 characters |
| `RYNOCRAWL_SESSION_TOKEN_REF` | The `op://` reference that `--login` reads the token from |
| `RYNOCRAWL_KEYCHAIN_SERVICE` | The keychain service that holds the token. Defaults to `rynocrawl-session` |
| `RYNOCRAWL_SECRET_VAULT` | The only 1Password vault that `browser_type_secret` may read |

The session URL must use https, except for `127.0.0.1`, where plain http is
allowed. The service's `--tls-pin` option prints the pin. If
`RYNOCRAWL_SECRET_VAULT` is not set, `browser_type_secret` is not offered and
the server notes this on stderr.

## Adding it to Claude Code

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://rynocrawl.example:3002 \
  -e RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -e RYNOCRAWL_SECRET_VAULT=Private \
  -- /opt/homebrew/bin/python3 -I /path/to/rynocrawl/mcp/server.py
claude mcp get rynocrawl     # Status: Connected
```

A running session keeps the server and environment it started with. To pick
up a change to `server.py` or its settings, start a new session or reconnect
with `/mcp`.

## Tools

| Tool | Endpoint | Arguments |
|---|---|---|
| `search` | `POST /v2/search` | `query`, `limit` (5, at most 10) |
| `scrape` | `POST /v2/scrape` | `url`, `formats` (`markdown`, `links`, `html`, `rawHtml`), `onlyMainContent`, `waitFor`, `timeout`, `maxChars` |
| `map` | `POST /v2/map` | `url`, `limit` (200), `search` |
| `crawl` | `POST /v2/crawl` | `url`, `limit` (10, at most 10), `includePaths`, `excludePaths`, `maxDiscoveryDepth`, `maxChars` |

- The client applies `maxChars` itself and never sends it to the service.
- Every request includes `origin: "claude-code-mcp"`, which identifies it in
  the service's logs.
- An argument the tool does not list is refused by name. Dropping it silently
  could lead the model to trust a filter that was never applied.
- Search operators such as `site:` and `filetype:pdf` go in the query.
- Map reads the site's sitemaps with plain HTTP requests. If the site has no
  sitemap, the service loads its start page in the browser and returns that
  page's links.
- When `search` is set, the client requests every URL and trims the list to
  `limit` itself, so the reply can report how many URLs matched.

The server's instructions and every tool description carry the same rules.
All page loads leave from one shared IP address, so the model is told to
request each site once, never retry in a loop, and stop at a 429.

## Browser sessions

The `browser_*` tools drive a session on the service's session API.
[Browser sessions](../docs/browser-sessions.md) explains how to enable
sessions on the service and issue a token.

| Tool | Description |
|---|---|
| `browser_open` | Opens the session and optionally loads a `url`. `account` saves the session's cookies under a name |
| `browser_navigate`, `browser_back` | Load a page in the current tab |
| `browser_snapshot` | Returns the accessibility snapshot, with a ref on each element |
| `browser_click`, `browser_type`, `browser_press`, `browser_select`, `browser_scroll` | Act on a ref, or on the page |
| `browser_type_secret` | Types a field from a 1Password item without the model seeing it |
| `browser_wait` | Waits for text to appear, or for a set time |
| `browser_tabs` | Lists, selects or closes tabs |
| `browser_screenshot` | Returns a JPEG of the current tab |
| `browser_close` | Ends the session. `force` ends a session that another conversation opened |

- Every action returns a snapshot of the page, which the client trims to
  `maxChars`.
- The server keeps the session ID in memory, so each conversation can drive
  only the session it opened.
- The service allows one session per token, so conversations that share a
  token take turns.
- The tool descriptions tell the model to submit a sign-up, post, purchase or
  message only when the user has asked for it. The service cannot enforce
  this.
- URLs passed to `browser_open` and `browser_navigate` go through the same
  guard as scrape URLs. The service checks again inside the browser, on every
  connection the page makes.

### The pin

The session port uses TLS 1.3 with a self-signed key. Before every request,
the client checks the key's SHA-256 hash against `RYNOCRAWL_SESSION_PIN`.

A pin error means that either the service has a new key, for example after
its data volume was replaced, or something between the client and the
service is answering in its place. Read the new pin from inside the service's
container, never over the network:

```bash
docker exec <container> python -I /app/service.py --tls-pin
```

### The token

The server reads its token from the macOS keychain, under the service named in
`RYNOCRAWL_KEYCHAIN_SERVICE` and the account `claude-code`. It never calls
`op` for the token.

To store the token, run this once on each machine. It makes one `op read`:

```bash
RYNOCRAWL_SESSION_TOKEN_REF='op://<vault>/<item>/credential' \
  python3 -I mcp/server.py --login
```

### Typing a secret

`browser_type_secret` reads a 1Password item with one `op` process per call:

```bash
op item get <uuid> --vault <RYNOCRAWL_SECRET_VAULT> --reveal --format json
```

This may prompt for Touch ID, and the tool reports a timeout if the prompt is
not answered. The client sends the service the value and the hosts of the
item's websites. The service types the value only into an https page and
frame on one of those hosts.

- An item with no website cannot be typed anywhere.
- A one-time code is taken from the field's `totp` key at the time of the
  read.
- Every password or code typed in the session appears as `[secret]` in tool
  results until the session closes. Both the client and the service mask it.
- The page snapshot includes field values, password fields among them, so a
  password must never be entered with `browser_type`.
- The tool is not available in `--browser-only` mode or to a browse token.

## Another agent's browser

With `--browser-only`, the same file serves as a browser client for another
agent, such as one running on a server without a keychain:

```bash
RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 RYNOCRAWL_SESSION_PIN='sha256//...' \
  python3 -I server.py --browser-only --token-file ~/.config/rynocrawl-session.token
```

- It offers every `browser_*` tool except `browser_type_secret`, and no other
  tools.
- Its server name is `camoufox`, and its instructions mention no scrape tools.
- It reads the token file on the first call and again after any 401.
- The file holds the 64-character hex token and should have mode 0600.
- A 401 tells the model to check the service's `SESSION_CALLERS`.
- With a browse token, `browser_open` tells the model that forms and script
  POST requests will be refused.

An agent restricted to loopback runs
`--browser-only --relay http://127.0.0.1:<port>`, against a relay on its host
that adds the token and checks the pin. `--relay` accepts only an
`http://127.0.0.1:<port>` URL.

Behind a relay, the client needs no settings, sends no `Authorization` header
and resolves no host names. The service's guard checks each URL's host, and
the client still refuses a literal private address.

Each call runs on its own thread, and the browser lock serves them in the
order the threads reach it. A model sends one call at a time. A test that
pipes `browser_open` and `browser_close` together can close the session
before it opens.

## The internal-target guard

The client resolves each `url`'s host locally and refuses the URL if the
address is not globally routable. That includes:

- RFC 1918 private ranges
- loopback
- link-local addresses
- 100.64.0.0/10
- IPv6 unique local addresses
- IPv4 addresses embedded in a mapped, 6to4 or NAT64 address

There is no override, and the service refuses the same targets. Use curl to
read internal pages.

The client also refuses:

- a URL containing a backslash, whitespace, or a username or password, since
  two parsers could read it differently
- a non-ASCII host name
- a scheme other than http or https
- a host name that does not resolve on the client's machine

The service performs its own DNS lookups. DNS rebinding and public pages that
redirect to internal addresses can get past the client, and the service's
guard stops them.

## After a change to the API

```bash
RYNOCRAWL_API_URL=http://rynocrawl.example:3002 python3 -I mcp/server.py --self-test
```

The self-test sends each endpoint every field the client uses, together with
one invalid value such as `limit: 0` or `url: "http://invalid"`. The invalid
value fails validation, so nothing is searched or loaded.

The service reports every problem at once, so a field it no longer accepts
appears as an unrecognised key. Each line reads `ok`, or `FAIL` with the
field name. After a failure, update `ALLOW` and `SELF_TEST` in `server.py`.

## Tests

```bash
python3 -I mcp/test_server.py
```

The tests run against a fake API on 127.0.0.1 and send nothing to the service
or the internet. They cover:

- the stdio handshake
- the settings each mode requires
- request bodies and the allowlist
- error handling
- the internal-target guard
- the TLS pin
- the browser tools
