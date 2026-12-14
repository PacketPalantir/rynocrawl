# rynocrawl MCP client

`server.py` is an MCP server. It gives assistants like Claude Code rynocrawl's
search, scrape, map and crawl tools, plus a browser. It is a single file that
uses only the Python standard library.

It needs Python 3.11 or later. On macOS, use a `python3` from Homebrew or
python.org. Apple's `/usr/bin/python3` is 3.9.

Upstream's `firecrawl-mcp` doesn't work with rynocrawl. Since 3.25.0 its
search sends `toolDetail` and `domainTools`. rynocrawl's strict schema rejects
both. This client sends each endpoint only the fields on its
allowlist.

## Modes

| Mode | Command | Needs |
|---|---|---|
| Every tool | `server.py` | `RYNOCRAWL_API_URL`, `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Check the API after a change | `server.py --self-test` | `RYNOCRAWL_API_URL` |
| Store the session token | `server.py --login` | `RYNOCRAWL_SESSION_TOKEN_REF` |
| Browser only, token in a file | `server.py --browser-only --token-file <path>` | `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Browser only, behind a relay | `server.py --browser-only --relay http://127.0.0.1:<port>` | Nothing |

## Settings

All settings are environment variables. If a mode is missing one, it exits
and names it. There are no default addresses.

| Setting | Value |
|---|---|
| `RYNOCRAWL_API_URL` | The `/v2` API, like `http://rynocrawl.example:3002` |
| `RYNOCRAWL_SESSION_URL` | The session API, like `https://rynocrawl.example:3010` |
| `RYNOCRAWL_SESSION_PIN` | The session key's pin. `sha256//` followed by 44 base64 characters |
| `RYNOCRAWL_SESSION_TOKEN_REF` | The `op://` reference that `--login` reads the token from |
| `RYNOCRAWL_KEYCHAIN_SERVICE` | The keychain service for the token. Default `rynocrawl-session` |
| `RYNOCRAWL_SECRET_VAULT` | The one 1Password vault `browser_type_secret` can read |

- The session URL must use https. Plain http is allowed only for 127.0.0.1.
- The service's `--tls-pin` prints the pin.
- If `RYNOCRAWL_SECRET_VAULT` is unset, `browser_type_secret` is not offered.
  The server logs this to stderr.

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

- The client applies `maxChars` itself. It never sends it to the service.
- Every request includes `origin: "claude-code-mcp"`. This labels it in the
  service's logs.
- Unknown arguments are refused by name. Dropping one silently could make the
  model trust a filter that never ran.
- Search operators like `site:` and `filetype:pdf` go in the query.
- Map reads the site's sitemaps with plain HTTP requests. If there are none,
  the service loads the start page in the browser and returns its links.
- When `search` is set, the client asks for every URL and trims to `limit`
  itself. The reply then says how many URLs matched.

The server's instructions and tool descriptions all carry the same rules.
Every page load comes from one shared IP address. So request each site once,
never retry in a loop, and stop at a 429.

## Browser sessions

The `browser_*` tools drive a session on the service's session API.

| Tool | Does |
|---|---|
| `browser_open` | Opens the session. Can load a `url`. `account` saves its cookies under a name |
| `browser_navigate`, `browser_back` | Load a page in the current tab |
| `browser_snapshot` | Returns the accessibility snapshot, with a ref on each element |
| `browser_click`, `browser_type`, `browser_press`, `browser_select`, `browser_scroll` | Act on a ref, or on the page |
| `browser_type_secret` | Types a field from a 1Password item. The model never sees it |
| `browser_wait` | Waits for text to appear, or for a set time |
| `browser_tabs` | Lists, selects or closes tabs |
| `browser_screenshot` | Returns a JPEG of the current tab |
| `browser_close` | Ends the session. `force` ends one another conversation opened |

- Every action returns a snapshot of the page. The client trims it to
  `maxChars`.
- The server holds the session id in memory. Each conversation can only drive
  the session it opened.
- The service allows one session per token. Conversations that share a token
  take turns.
- The tool descriptions tell the model to send a sign-up, post, purchase or
  message only when the user asked for it. The service can't check this.
- URLs passed to `browser_open` and `browser_navigate` go through the same
  guard as scrape URLs. The service checks again inside the browser, on every
  connection the page makes.

### The pin

The session port uses TLS 1.3 with a self-signed key. Before every request,
the client checks the key's SHA-256 against `RYNOCRAWL_SESSION_PIN`.

A pin error means one of two things. The service may have a new key, for
example after a new data volume. Or something between you and the service is
answering in its place. Read the new pin from inside the container:

```bash
docker exec <container> python -I /app/service.py --tls-pin
```

Never read the pin over the network.

### The token

The server reads its token from the macOS keychain. The keychain service is
`RYNOCRAWL_KEYCHAIN_SERVICE` and the account is `claude-code`. The server never
calls `op` for the token.

Store the token once per machine. This runs one `op read`:

```bash
RYNOCRAWL_SESSION_TOKEN_REF='op://<vault>/<item>/credential' \
  python3 -I mcp/server.py --login
```

### Typing a secret

`browser_type_secret` reads a 1Password item with this command, one process
per call:

```bash
op item get <uuid> --vault <RYNOCRAWL_SECRET_VAULT> --reveal --format json
```

It may prompt for Touch ID. If the prompt times out, the tool says so.

The client sends the service the value and the hosts of the item's websites.
The service types the value only into an https page and frame on one of those
hosts.

- An item with no website can't be typed anywhere.
- One-time codes come from the field's `totp` key at the moment of the read.
- Every password or code typed in the session shows as `[secret]` in tool
  results until the session closes. The client and the service both mask it.
- The page snapshot shows field values, including password fields. Never type
  a password with `browser_type`.
- The tool is not offered in `--browser-only` mode. Browse tokens can't use
  it.

## Another agent's browser

With `--browser-only`, the same file is a browser client for another agent.
Use it for an agent on a server with no keychain:

```bash
RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 RYNOCRAWL_SESSION_PIN='sha256//...' \
  python3 -I server.py --browser-only --token-file ~/.config/rynocrawl-session.token
```

- It offers every `browser_*` tool except `browser_type_secret`. It offers no
  other tools.
- Its server name is `camoufox`. Its instructions mention no scrape tools.
- It reads the token file on the first call and again after any 401.
- The file holds the 64-character hex token. Keep it at mode 0600.
- A 401 tells the model to check the service's `SESSION_CALLERS`.
- With a browse token, `browser_open` tells the model that forms and script
  POSTs are refused.

An agent limited to loopback uses
`--browser-only --relay http://127.0.0.1:<port>`. A relay on its host adds the
token and checks the pin. `--relay` only accepts an `http://127.0.0.1:<port>`
URL.

Behind a relay, the client needs no settings. It sends no `Authorization`
header and resolves no names. The service's guard checks each URL's host. The
client still refuses a literal private address.

Each call runs on its own thread. The browser lock takes them in whatever
order the threads arrive. A model sends one call at a time. A test that pipes
`browser_open` and `browser_close` together can close before it opens.

## The internal-target guard

The client resolves each `url`'s host locally. It refuses the URL if the
address isn't globally routable. That covers:

- RFC 1918 private ranges
- loopback
- link-local
- 100.64/10
- IPv6 unique local addresses
- IPv4 inside a mapped, 6to4 or NAT64 address

There is no override. The service refuses the same targets. Use curl for
internal pages.

The client also refuses:

- a backslash, whitespace or a username or password in the URL. Two parsers
  could read these differently.
- a non-ASCII host
- a scheme other than http or https
- a name that doesn't resolve on the client's machine

The service does its own DNS lookups. DNS rebinding and public pages that
redirect inward can get past the client. The service's guard stops them.

## After a change to the API

```bash
RYNOCRAWL_API_URL=http://rynocrawl.example:3002 python3 -I mcp/server.py --self-test
```

It sends each endpoint every field the client uses. It adds one invalid value,
like `limit: 0` or `url: "http://invalid"`. Validation fails on it. Nothing is
searched or loaded.

The service reports all problems at once. A field it no longer accepts shows
up as an unrecognised key. Each line prints `ok`, or `FAIL` with the field. If
something fails, update `ALLOW` and `SELF_TEST` in `server.py`.

## Tests

```bash
python3 -I mcp/test_server.py
```

The tests use a fake API on 127.0.0.1. Nothing goes to the service or the
internet. They cover:

- the stdio handshake
- the settings each mode needs
- request bodies and the allowlist
- error handling
- the internal-target guard
- the TLS pin
- the browser tools
