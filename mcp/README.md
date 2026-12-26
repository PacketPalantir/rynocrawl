# rynocrawl MCP client

`server.py` connects an assistant such as Claude Code to rynocrawl, a
self-hosted browser for AI agents. It offers search, scrape, map and crawl,
and a `browser_*` tool for each action in a browser session. It is an MCP
server that uses only the Python standard library.

[Connect your agent](../README.md#connect-your-agent) is the short way to set it
up: `connect` takes one string from the server. The rest of this page describes
what it does and every setting.

The client is this directory, copied whole, or installed from it as the command
`rynocrawl-mcp`. `server.py` is the entry point in a checkout or a copy, and the
`rynocrawl_mcp/` package beside it holds the code. `server.py` loads
the package from its own directory by path, so it runs under `python3 -I` and
under any file name. A `server.py` copied without the package stops at start
and names the directory it is missing. `rynocrawl_mcp/__init__.py` lists what
each module holds.

It requires Python 3.11 or later. On macOS, use a `python3` from Homebrew or
python.org, because Apple's `/usr/bin/python3` is version 3.9.

This client sends each endpoint only the fields on its allowlist, and lists only
tools that rynocrawl has. Upstream's `firecrawl-mcp` can also search, scrape,
map and crawl, but has no browser sessions or handoff.
[Firecrawl compatibility](../docs/api.md#firecrawl-compatibility) says which of
its versions work and what they cannot do.

## Modes

Installed, the command is `rynocrawl-mcp` in place of `server.py`.

| Mode | Command | Requires |
|---|---|---|
| Save a connection | `server.py connect` | The string `setup_server.py` prints |
| All tools, from the saved connection | `server.py` | A saved connection, and neither URL set |
| All tools, token in the macOS keychain | `server.py` | `RYNOCRAWL_API_URL` or `RYNOCRAWL_SESSION_URL` |
| All tools, token in a file | `server.py --token-file <path>` | `RYNOCRAWL_API_URL` or `RYNOCRAWL_SESSION_URL` |
| Check the API after a change | `server.py --self-test` | `RYNOCRAWL_API_URL` |
| Store the session token | `server.py --login` | `RYNOCRAWL_SESSION_TOKEN_REF` |
| Browser only, token in a file | `server.py --browser-only --token-file <path>` | `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` |
| Browser only, behind a relay | `server.py --browser-only --relay http://127.0.0.1:<port>` | Nothing |

The all-tools modes offer the `browser_*` tools when
`RYNOCRAWL_SESSION_URL` and `RYNOCRAWL_SESSION_PIN` are set, and only search,
scrape, map and crawl when neither is. One without the other is refused at
start. With no `RYNOCRAWL_API_URL`, search, scrape, map and crawl go to the
session API, over its TLS and with the session token. The service must name that
token in its `API_CALLERS`. The keychain is macOS's. On any other system, give the token in a file
with `--token-file`.

## The saved connection

`connect` asks for the string that `setup_server.py` printed. On a terminal the
string stays hidden, and otherwise it is one line on standard input. `connect`
checks that the service has the key the string names, and only then sends the
token. It saves nothing unless the service accepts the token.

| File in `~/.config/rynocrawl` | Holds |
|---|---|
| `settings` | `RYNOCRAWL_SESSION_URL`, `RYNOCRAWL_SESSION_PIN` and `RYNOCRAWL_HANDOFF=on`, as `NAME=value` lines. Add others here, such as `RYNOCRAWL_SECRET_VAULT` |
| `token-<id>` | The session token, in plain text. The ID is made from the service's address and key |
| `handoff-ca.pem` | The certificate a browser must trust to open handoff links, when the service made it |

Only you can read the files. A client started with no arguments reads them,
unless `RYNOCRAWL_API_URL` or `RYNOCRAWL_SESSION_URL` is set. A setting in the
environment wins over the same one in the file. To forget the connection, delete
the directory.

A running client uses a new token for the same service with no restart. When
`connect` saves another service, it deletes the earlier service's token. Restart
the clients that were running: until then their calls fail, and they send the new
service's token nowhere.

## Search

The all-tools modes read the service's `GET /` once when they start, and
wait up to 10 seconds for it. A service without a search backend answers
`"search": false` there. The client then leaves out the `search` tool, and its
instructions name three tools and tell the agent not to scrape a search
engine's results pages instead. It notes this on stderr.

The client keeps `search` when `GET /` cannot be reached, answers anything but
200, or has no `search` field. A service older than 0.2.0 has none, and always
offers search. The tool list is fixed when the client starts. A service
without search answers a search with 501 `SEARCH_NOT_CONFIGURED`.

## Settings

All settings are environment variables. A mode that is missing a required
setting exits with an error that names it. No addresses are built in.

| Setting | Description |
|---|---|
| `RYNOCRAWL_API_URL` | The `/v2` API, for example `http://192.0.2.10:3002`. Unset, the client uses the session API for `/v2` |
| `RYNOCRAWL_SESSION_URL` | The session API, for example `https://rynocrawl.example:3010` |
| `RYNOCRAWL_SESSION_PIN` | The session key's pin: `sha256//` followed by 44 base64 characters |
| `RYNOCRAWL_SESSION_TOKEN_REF` | The `op://` reference that `--login` reads the token from |
| `RYNOCRAWL_KEYCHAIN_SERVICE` | The keychain service that holds the token. Defaults to `rynocrawl-session` |
| `RYNOCRAWL_SECRET_VAULT` | The only 1Password vault that `browser_type_secret` may read |
| `RYNOCRAWL_ORIGIN` | The name the client gives the service in each `/v2` request's `origin` field, for the service's logs. Defaults to `rynocrawl-mcp` |
| `RYNOCRAWL_HANDOFF` | `on` offers `browser_handoff` and `browser_handoff_wait`. Defaults to `off` |
| `RYNOCRAWL_API_KEY_FILE` | The absolute path of a file that holds the `/v2` API's key, for a service with `API_KEYS` set. Unset, the client sends no key |

- Name the API by its IP address. The service refuses a host name that is
  not listed in its `API_HOSTS`.
- The session URL must use https, except for `127.0.0.1`, where plain http is
  allowed. The service's `--tls-pin` option prints the pin.
- If `RYNOCRAWL_SECRET_VAULT` is not set, `browser_type_secret` is not offered
  and the server notes this on stderr.
- `RYNOCRAWL_ORIGIN` is up to 64 letters, digits, dots, hyphens and
  underscores. The server and `--self-test` modes check it.
- Set `RYNOCRAWL_HANDOFF=on` only for a client that a person attends, because a
  person has to open the link. A relay serves an agent that runs unattended, so
  behind one the client never offers the handoff tools, whatever this setting
  says.
- `RYNOCRAWL_API_KEY_FILE` is read by the two all-tools modes and
  `--self-test`. [The API key](#the-api-key) describes it.

## The API key

A service with `API_KEYS` set requires a key on every `/v2` call.
[Configuration](../docs/configuration.md#api-keys) shows how to make one.
Write the key alone on one line in a file only you can read. Name the file
in `RYNOCRAWL_API_KEY_FILE`:

```bash
(umask 077 && printf '%s\n' "$KEY" > ~/.config/rynocrawl-api.key)
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://192.0.2.10:3002 \
  -e RYNOCRAWL_API_KEY_FILE="$HOME/.config/rynocrawl-api.key" \
  -- /opt/homebrew/bin/python3 -I /path/to/rynocrawl/mcp/server.py
```

- The client sends the key as `Authorization: Bearer <key>` on `/v2` calls
  alone. `GET /` and the session API never receive it.
- It reads the file on every `/v2` call, so a new key in it needs no
  restart. To change the key, write the new one to a file in the same
  directory and `mv` it over the old one. A call then never reads a
  half-written file.
- The key never appears on the command line, in a reply or in the client's
  log. An error never quotes the file's contents.
- The setting must be an absolute path. An error about the setting, or about
  a file the client cannot open, names the setting and does not quote its
  value, in case it holds the key itself. An error about a file the client
  opened names the file.
- A key is at most 4096 characters: letters, digits and `-._~+/`, with
  trailing `=` signs allowed. A file that holds anything else is refused
  before a request is sent.
- With the setting unset, the client sends no key.
- A 401 from `/v2` names the setting and the file. It tells the model not to
  retry. `--self-test` stops at the first one.

## How long a call waits

The client's waits follow the service's settings, so changing a setting there
needs no matching change here. When the client starts, it reads the service's
limits from `GET /` ([API](../docs/api.md#get-)). A `search` waits 60 seconds.
Every other `/v2` call waits for the service's own limit and 30 seconds more:

| Call | The service's limit |
|---|---|
| `scrape` | The scrape's `timeout`, which bounds its queue, its load and any screenshot |
| `crawl` | `CRAWL_MAX_S` |
| `map` | `MAP_MAX_S` |

If that read fails, the first scrape, map or crawl reads `GET /` again. When the
service answers without limits, the client uses the service's default limits,
and asks again on the next call.

A `browser_*` call waits for the service's `SESSION_ACTION_MAX_S` and 10 seconds
more. The reply to `browser_open` carries that setting. Until the client has it,
it waits 150 seconds, enough at the service's default of 140.

`browser_handoff_wait` waits up to 2 minutes, in polls of up to 50 seconds each.
A poll allows 40 seconds more, because the service scans the page's fields once
the handoff ends. The call can therefore take about 160 seconds in all. Claude
Code allows a tool call far longer by default. In an MCP host with a shorter
limit per call, raise the limit.

## Adding it to Claude Code

```bash
claude mcp add rynocrawl -s user \
  -e RYNOCRAWL_API_URL=http://192.0.2.10:3002 \
  -e RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 \
  -e RYNOCRAWL_SESSION_PIN='sha256//...' \
  -e RYNOCRAWL_SECRET_VAULT=Private \
  -- /opt/homebrew/bin/python3 -I /path/to/rynocrawl/mcp/server.py
claude mcp get rynocrawl     # Status: Connected
```

A running session keeps the server and environment it started with. To pick
up a change to the client or its settings, start a new session or reconnect
with `/mcp`.

## Tools

| Tool | Endpoint | Arguments |
|---|---|---|
| `search` | `POST /v2/search` | `query`, `limit` (5, at most 10) |
| `scrape` | `POST /v2/scrape` | `url`, `formats` (`markdown`, `links`, `html`, `rawHtml`, `screenshot`), `onlyMainContent`, `waitFor`, `timeout`, `maxChars` |
| `map` | `POST /v2/map` | `url`, `limit` (200), `search` |
| `crawl` | `POST /v2/crawl` | `url`, `limit` (10, at most 1000), `includePaths`, `excludePaths`, `maxDiscoveryDepth`, `maxChars` |

- The client applies `maxChars` itself and never sends it to the service.
- Every request includes `origin`, set from `RYNOCRAWL_ORIGIN`, which
  identifies it in the service's logs.
- The client refuses a scrape whose `waitFor` is more than half its
  `timeout`, before sending it. Without a `timeout`, it takes the API's
  default, 30000.
- An argument the tool does not list is refused by name. Dropping it silently
  could lead the model to trust a filter that was never applied.
- Search operators such as `site:` and `filetype:pdf` go in the query.
- Scrape's `screenshot` returns an image block, a JPEG of the top of the page
  in the browser's window. The client does not offer a full-page screenshot. A
  full page can be many thousands of pixels tall, and a model's image input
  refuses such an image or shrinks it until it is unreadable.
- Map reads the site's `robots.txt` and sitemaps. If they give no URLs, the
  service loads its start page and returns that page's links. Each of these
  is a paced browser load from the shared address, as a scrape is: up to the
  service's `MAP_MAX_LOADS`, 6 by default, on `robots.txt` and sitemaps, plus
  the start page. The reply says how many loads the map spent.
- When `search` is set, the client requests every URL and trims the list to
  `limit` itself, so the reply can report how many URLs matched.
- The service loads at most its `CRAWL_MAX_PAGES` pages in a crawl, 10 by
  default, and says so when it cuts `limit`. It stops a crawl at its
  `CRAWL_MAX_S`, 5 minutes by default, and answers with the pages it has. The
  crawl tool's description names both settings and their defaults.
- `browser_wait` takes `ms` from 100 to 30000 with `text`, and up to 10000
  without, as the service does. `browser_tabs` does not check for the highest
  tab index, because the service's `SESSION_MAX_TABS` sets it.

All page loads leave from one shared IP address. The client's instructions
therefore tell the model to request each site once, never retry in a loop, and
stop at a 429. Several tool descriptions repeat the rules that apply to them.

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
| `browser_close` | Ends this conversation's session. `force` ends a session this conversation opened and lost |
| `browser_handoff` | Gives the user a link to finish the session's page in their own browser. `cancel` takes the session back |
| `browser_handoff_wait` | Waits for the user to hand the session back, and returns the handoff's state |

- Every action returns a snapshot of the page, which the client trims to
  `maxChars`.
- For a caller in the service's `UNATTENDED_CALLERS`, `browser_screenshot`
  returns the service's refusal, says the session is still open, and names
  `browser_snapshot`. The tool stays listed.
- The server keeps the session ID in memory, so each conversation can drive
  only the session it opened.
- When the server's stdin closes, or it gets SIGTERM, it closes its session
  before it exits, so an abandoned session does not count against the token's
  limit. It leaves a session with a live handoff open for the person.
- A token may have several sessions open at once, up to the service's
  `SESSION_MAX_PER_CALLER`, 3 by default. Conversations that share a token
  each have their own. An `account` is open in one session at a time.
- When the token is at its limit, `browser_open` relays the service's list of
  open sessions, with their ages and idle times. They belong to other
  conversations, and each closes itself once idle for the service's
  `SESSION_IDLE_S`.
- When the client tells the model how long a session may be idle or last, it
  quotes the limits the service last sent. Before the service has answered, and
  in the tool descriptions, it quotes the service's defaults and says that they
  are defaults: 5 minutes idle and 30 in all.
- `browser_close` with `force` is for a `browser_open` that got no answer. The
  client sends a random name with each `browser_open`, and `force` ends the
  session opened with that name. It never ends a session another conversation
  opened. A service older than 0.3.2 does not know the name, and `force` then
  ends no session.
- The tool descriptions tell the model to submit a sign-up, post, purchase or
  message only when the user has asked for it. The service cannot enforce
  this.
- URLs passed to `browser_open` and `browser_navigate` go through
  [the same check](#the-internal-target-guard) as scrape URLs. The service
  checks again, on every connection the page makes.
- `browser_press` with Control+c, Control+x or Control+v uses the session's own
  clipboard, which holds plain text up to 2000 characters.
  [Copy and paste](../docs/browser-sessions.md#copy-and-paste) gives the rules.

The handoff tools need `RYNOCRAWL_HANDOFF=on` here, and the session's token in
the service's `HANDOFF_CALLERS`.
[Browser sessions](../docs/browser-sessions.md#handing-a-session-to-a-person)
describes the handoff on the service.

- `browser_handoff` requires a `reason`, a line of up to 500 characters that the
  person reads above the page, unless `cancel` is set.
- Its `view` is `live`, the session's own tab, or `vnc`, a second browser, where
  the service offers it. A bot wall's challenge may need `vnc`.
- Until the person hands the session back, the service refuses every action on
  the session, and the tools tell the model that a person holds it.
  `browser_close` still works. It closes the session and cancels the handoff.

### The pin

The session port uses TLS 1.3 with a self-signed key. Before every request,
the client checks the key's SHA-256 hash against `RYNOCRAWL_SESSION_PIN`.

A pin error means that either the service has a new key, for example after
its data volume was replaced, or something between the client and the
service is answering in its place. Read the new pin from inside the service's
container, never over the network:

```bash
docker exec -u 10001 <container> python -I /app/service.py --tls-pin
```

### The token

The server reads its token from the macOS keychain, under the service named in
`RYNOCRAWL_KEYCHAIN_SERVICE` and the account `claude-code`. It never calls
`op` for the token. With `--token-file <path>`, it reads the token from that
file at each call, so a new token there is used with no restart. Keep the
file 0600.

The client follows no redirect from the API or the session API. It reports a
3xx as an error that names the status, and sends nothing to the redirect's
target. The token goes only to `RYNOCRAWL_SESSION_URL`, over the pinned key.
Behind a relay the client holds no token.

To store the token in the keychain, run this once on each Mac. It makes one
`op read`:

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
not answered. The client sends the service the value, its kind and the hosts
of the item's websites. The kind is `password` for a password or concealed
field, `code` for a one-time code, and `text` for anything else.

The service types the value only on an https page of one of those hosts, and a
password only into a password field.
[Secrets](../docs/browser-sessions.md#secrets) gives the rules. If the service
refuses a subdomain that is the same login, add the host its error names to the
item's websites.

- An item with no website cannot be typed anywhere.
- The client takes a one-time code from the field's `totp` key when it reads the
  item.
- The client sends every value as concealed, except a username whose field is
  not of the concealed type. A concealed value appears as `[secret]` in tool
  results until the session closes. The service masks it, and the client masks
  it again, in at least the spellings that
  [Secrets](../docs/browser-sessions.md#secrets) lists. A page that writes the
  value any other way, such as base64, exposes it.
- The client masks the whole reply before it trims it to `maxChars`, and never
  ends a trimmed reply inside a `[secret]`. Secrets that overlap or touch in a
  reply become one `[secret]`.
- The client refuses a concealed value of fewer than 4 characters, as the
  service does, and types nothing. Masking a value that short would mask
  ordinary text.
- An item's notes, and any value of more than one line, are never typed.
- The service refuses a value that is too long to type within one action, and
  types nothing. At the default `SESSION_ACTION_MAX_S` the most is 333
  characters. [Time limits](../docs/browser-sessions.md#time-limits) explains
  why.
- The page snapshot includes field values, password fields among them, so a
  password must never be entered with `browser_type`.
- The tool is not available in `--browser-only` mode or to a browse token.

## Another agent's browser

With `--browser-only`, the same client serves as a browser client for another
agent, such as one running on a server without a keychain:

```bash
RYNOCRAWL_SESSION_URL=https://rynocrawl.example:3010 RYNOCRAWL_SESSION_PIN='sha256//...' \
  python3 -I server.py --browser-only --token-file ~/.config/rynocrawl-session.token
```

- It offers every `browser_*` tool except `browser_type_secret`, and no other
  tools. The handoff tools come with `RYNOCRAWL_HANDOFF=on`, as in the other
  modes.
- Its server name is `camoufox`, and its instructions mention no scrape tools.
- It reads the token file at each call.
- The file holds the 64-character hex token and should have mode 0600.
- A 401 tells the model to check the service's `SESSION_CALLERS`.
- With a browse token, `browser_open` tells the model that forms and script
  POST requests will be refused.

An agent restricted to loopback runs
`--browser-only --relay http://127.0.0.1:<port>`, against a relay on its host
that adds the token and checks the pin. `--relay` accepts only an
`http://127.0.0.1:<port>` URL.

Behind a relay, the client needs no settings, sends no `Authorization` header
and resolves no host names. It still refuses a literal private address. The
Guard, the service's SOCKS5 proxy, checks every address a host name resolves
to.

The client runs each tool call on its own thread, and a lock lets one browser
call run at a time, except that `browser_handoff_wait` waits without it so that
a cancel gets through. The threads can reach the lock in a different order than
the calls were sent. A model sends one call at a time, so this affects only a
test that pipes `browser_open` and `browser_close` together, which can close the
session before it opens.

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
Guard stops them.

## Requests the API's gate refuses

The API's gate checks each request's headers before the service reads the body.
The client sends `Content-Type: application/json` on every request, and never
an `Origin` header. The gate refuses a request that names the service by a host
name not in its `API_HOSTS` (403 `HOST_REFUSED`), carries an `Origin` header
(403 `ORIGIN_REFUSED`), or has another content type (415).

The client's error for these starts "rynocrawl refused the request at its front
door". It blames the configuration between the client and the service, and tells
the model that the site is fine and not to retry. `--self-test` stops at the
first such refusal, since every endpoint would be refused the same way.

A service with `API_KEYS` set refuses a `/v2` call without a key it holds,
with a 401 `UNAUTHORIZED`. The client again tells the model that the site is
fine and not to retry. [The API key](#the-api-key) covers the setting.

## Malformed messages

The client answers a message it cannot take with a JSON-RPC error, and keeps
serving. No message ends the process.

| Code | When |
|---|---|
| -32700 | The line is not UTF-8, is not JSON, or nests deeper than 32 |
| -32600 | The message is not a request |
| -32601 | The client has no such method |
| -32602 | `params` is not an object, or a tool call's `name` is not a string or names no tool |

A notification, a message with no `id`, is never answered. A `tools/call`
sent as a notification runs nothing.

## After a change to the API

```bash
RYNOCRAWL_API_URL=http://192.0.2.10:3002 python3 -I mcp/server.py --self-test
```

The self-test sends each endpoint every field the client uses, together with
one invalid value such as `limit: 0` or `url: "http://invalid"`. The invalid
value fails validation, so nothing is searched or loaded.

The service reports every problem at once, so a field it no longer accepts
appears as an unrecognized key. Each line reads `ok`, or `FAIL` with the
field name. After a failure, update `ALLOW` and `SELF_TEST` in
`rynocrawl_mcp/settings.py`.

## Tests

```bash
python3 -I mcp/test_server.py
```

The tests run against a fake API on 127.0.0.1 and send nothing to the service
or the internet. They cover:

- the stdio handshake
- the settings each mode requires
- request bodies and the allowlist
- error handling, and malformed JSON-RPC messages
- redirects, which the client never follows
- the internal-target guard
- the TLS pin
- the browser tools, with two client processes on one token
- the masks, against each spelling of a typed secret, and their order with
  the trim
- the refusals of the API's gate
- the API key: sent on `/v2` calls alone, only when set, and never in a reply
  or the log
