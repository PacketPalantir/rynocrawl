# rynocrawl MCP client

An MCP server for rynocrawl: one file of stdlib-only Python that speaks MCP
over stdio to the service's `/v2` API, Firecrawl's API as rynocrawl answers
it, and drives browser sessions on its session API. It needs Python 3.11 or
later, and nothing else. On macOS, run it with a Homebrew or python.org
`python3`, not Apple's `/usr/bin/python3` (3.9).

It replaced upstream's `firecrawl-mcp`, which has become a client for
Firecrawl's hosted service: from 3.25.0 its search sends `toolDetail` and
`domainTools` to every request, which a strict schema rejects. This client
sends each endpoint only the fields it lists.

## Modes and settings

Every value that names a deployment is a setting, read from the environment.
A mode refuses to start without a setting it needs, and names it; nothing
falls back to a built-in address.

| Mode | Command | Needs |
|---|---|---|
| The server, every tool | `server.py` | `RYNOCRAWL_API_URL`, `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Check the API after a change | `server.py --self-test` | `RYNOCRAWL_API_URL` |
| Cache the session token | `server.py --login` | `RYNOCRAWL_SESSION_TOKEN_REF` |
| Another agent's browser, token in a file | `server.py --browser-only --token-file <path>` | `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Another agent's browser, behind a relay | `server.py --browser-only --relay http://127.0.0.1:<port>` | nothing |

| Setting | What |
|---|---|
| `RYNOCRAWL_API_URL` | the service's `/v2` API, such as `http://rynocrawl.example:3002` |
| `RYNOCRAWL_SESSION_URL` | its session API, https, such as `https://rynocrawl.example:3010`. Plain http only to 127.0.0.1 |
| `RYNOCRAWL_SESSION_PIN` | the session key's pin, `sha256//` and 44 characters of base64, as the service's `--tls-pin` prints it |
| `RYNOCRAWL_SESSION_TOKEN_REF` | the `op://` reference of this client's session token, which `--login` reads |
| `RYNOCRAWL_KEYCHAIN_SERVICE` | the keychain service the token is kept under; `rynocrawl-session` if unset |
| `RYNOCRAWL_SECRET_VAULT` | the one 1Password vault `browser_type_secret` reads. Unset, the tool is not offered, and the server says so on stderr |

## Registering it with Claude Code

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://rynocrawl.example:3002 \
  -e RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -e RYNOCRAWL_SECRET_VAULT=Private \
  -- /opt/homebrew/bin/python3 -I /path/to/rynocrawl/mcp/server.py
claude mcp get rynocrawl     # Status: Connected
```

A running session keeps the server it started with, and the environment that
server was given. Only a new session, or `/mcp` reconnecting, picks up a change
to `server.py` or its settings.

## Tools

| Tool | Endpoint | Arguments |
|---|---|---|
| `search` | `POST /v2/search` | `query`, `limit` (5, at most 10) |
| `scrape` | `POST /v2/scrape` | `url`, `formats` (`markdown`, `links`, `html`, `rawHtml`), `onlyMainContent`, `waitFor`, `timeout`, `maxChars` |
| `map` | `POST /v2/map` | `url`, `limit` (200), `search` |
| `crawl` | `POST /v2/crawl` | `url`, `limit` (10, at most 10), `includePaths`, `excludePaths`, `maxDiscoveryDepth`, `maxChars` |

`maxChars` is applied by the client and never sent. Every body also carries
`origin: "claude-code-mcp"`, which tells these requests apart in the service's
logs. An argument a tool does not list is refused with its name. It is not
dropped, because a silently ignored filter returns results the model believes
are filtered.

Search offers only `query` and `limit` because that is all the service acts
on. It passes `lang` and `safe` to SearXNG and drops `tbs`, `location` and
`country`. It returns web results only, so the `news` and `images` sources
come back empty. `categories: ["pdf"]` only appends `filetype:pdf` to the
query. Operators like `site:` and `filetype:` work typed into the query.

Map reads robots.txt and the sitemap, with plain requests and no browser. A
site without a sitemap returns nothing. The service stops reading the sitemap
at `limit` and only then sorts by `search`, so when `search` is set the client
asks for 5000 URLs and cuts to `limit` itself. Otherwise `search` would sort a
handful of URLs.

The server's instructions and every tool description carry the same
etiquette: every load leaves from one address that everyone using the service
shares, so request a site once, never retry in a loop, and stop at a 429.

## Browser sessions

The `browser_*` tools drive a session on the service's session API.

The port speaks TLS 1.3 with a self-signed key, and the client checks one
thing about it: its public key's SHA-256 against `RYNOCRAWL_SESSION_PIN`,
before the request is sent. A pin error means the service has a new key (a
new data volume makes one) or something on the path is answering for it. Read
the new pin inside the service's container, never off the network:

```bash
docker exec <container> python -I /app/service.py --tls-pin
```

| Tool | Does |
|---|---|
| `browser_open` | opens the session, optionally loading `url`; `account` keeps its cookies under a name |
| `browser_navigate`, `browser_back` | load a page in the current tab |
| `browser_snapshot` | the accessibility snapshot, with a ref on each element |
| `browser_click`, `browser_type`, `browser_press`, `browser_select`, `browser_scroll` | act on a ref, or the page |
| `browser_type_secret` | types a 1Password item's username, password, one-time code or other field, read with one `op`, never seen by the model |
| `browser_wait` | for text to appear, or for a time |
| `browser_tabs` | list, select or close tabs |
| `browser_screenshot` | a JPEG of the current tab |
| `browser_close` | ends it; `force` ends one another conversation opened |

Every action returns the page's snapshot, trimmed to `maxChars` by the client.
The session id lives in the server's memory, so each conversation drives only
the session it opened, and every conversation using one token shares one
session at a time: the service allows one per caller. A sign-up, post,
purchase or message is sent only when the user asked for it in the
conversation. The tool descriptions and the server's instructions say so; the
service cannot tell.

The server reads its token from the macOS keychain (service
`RYNOCRAWL_KEYCHAIN_SERVICE`, account `claude-code`) and never runs `op` for
it. To put it there, once per machine:

```bash
RYNOCRAWL_SESSION_TOKEN_REF='op://<vault>/<item>/credential' \
  python3 -I mcp/server.py --login    # one op read
```

`browser_type_secret` runs `op item get <uuid> --vault <RYNOCRAWL_SECRET_VAULT>
--reveal --format json`, one process per call, which may ask for Touch ID; a
timeout says so. It sends the service the value and the hosts of the item's
websites, and the service types it only into a page and frame that are https
on one of those hosts. An item with no website cannot be typed anywhere. A
one-time code comes from the field's `totp` key, current at the read. Every
password or code typed in the session is masked as `[secret]` in every tool
result, by the client as well as the service, until the session closes. The
page snapshot prints field values, a password field's included, so a password
must never go through `browser_type`. `--browser-only` does not offer the
tool, and a browse token is refused it.

A URL given to `browser_open` or `browser_navigate` passes the same guard as a
scrape's before it is sent. The service guards again, inside the browser, on
every connection the page makes.

## Another agent's browser: --browser-only

The same file is a browser client for another agent, such as one on a server
with no keychain:

```bash
RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 RYNOCRAWL_SESSION_PIN='sha256//...' \
  python3 -I server.py --browser-only --token-file ~/.config/rynocrawl-session.token
```

With `--browser-only` it offers 13 `browser_*` tools, all but
`browser_type_secret`, and nothing else. It introduces itself as `camoufox`
with instructions that name no scrape tool, and reads the token from the file
at its first call, and again after a 401 (64 hex characters, 0600). A 401 points at the
service's `SESSION_CALLERS` rather than `--login`. A browse token's
`browser_open` tells the model that forms and script POSTs are refused.

An agent confined to loopback runs `--browser-only --relay
http://127.0.0.1:<port>` instead, against a relay on its host that adds the
token and holds the pin. Behind a relay the client needs no setting, sends no
`Authorization` header and resolves no names, so a URL's host is checked by
the service's guard alone; a literal private address is still refused here.
`--relay` takes only a `http://127.0.0.1:<port>` URL.

The client answers calls concurrently, each on its own thread, and the browser
lock serialises them in whatever order the threads reach it. A model sends one
call at a time; a test that pipes `browser_open` and `browser_close` in one go
can close before it opens.

## The internal-target guard

A `url` whose host resolves, where the client runs, to anything not globally
routable is refused, with no override: RFC 1918, loopback, link-local,
100.64/10, IPv6 ULA, and IPv4 embedded in a mapped, 6to4 or NAT64 address, so
an internal URL never leaves the client. The service refuses the same targets
itself. Read internal pages with curl.

A URL that two parsers might read differently is refused before it is
resolved: a backslash, whitespace, a username or password, a non-ASCII host,
or a scheme other than http and https. So is a name that does not resolve
where the client runs. The service resolves names itself, so DNS rebinding and
a public page that redirects inward get past this check and are stopped by the
service's guard.

## After a change to the API

```bash
RYNOCRAWL_API_URL=http://rynocrawl.example:3002 python3 -I mcp/server.py --self-test
```

It sends each endpoint every field the client uses, together with one invalid
value (`limit: 0`, `url: "http://invalid"`). Validation fails before any search
runs or page loads, and the service reports every issue at once, so a field it
no longer accepts appears as an unrecognised key. Each line reads `ok`, or
`FAIL` with the field. On a failure, fix `ALLOW` and `SELF_TEST` in
`server.py`.

## Tests

```bash
python3 -I mcp/test_server.py
```

They run against a fake API on 127.0.0.1 and send nothing to the service or
the internet. They cover the stdio handshake, the settings each mode needs,
body shaping, the allowlist, error mapping, the internal-target guard, the TLS
pin and the browser tools.
