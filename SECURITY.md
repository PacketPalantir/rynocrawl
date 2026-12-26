# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub. Open the repository's
**Security** tab and choose **Report a vulnerability**. The report is visible
only to you and the maintainer. Please do not open a public issue.

A useful report includes:

- what is affected
- how to reproduce it
- what an attacker gains

## Scope

In scope:

- the service in `service/`, including the private-address guard, the `/v2` API,
  its gate and its keys, browser sessions, TLS pinning and session tokens
- the image's entrypoint and its egress rules
- the MCP client in `mcp/`
- the CI workflows in `.github/workflows` and `.forgejo/workflows`

Out of scope, and best reported upstream:

- [Camoufox](https://github.com/daijro/camoufox), the browser
- [SearXNG](https://github.com/searxng/searxng), the search backend

A way past `API_KEYS` is in scope. A deployment without `API_KEYS` that exposes
the `/v2` API to an untrusted network is out of scope. Without keys the API
takes every caller. The README says to keep such an API on localhost or a
trusted network.

## Threat model

rynocrawl loads pages that anyone can write, for agents that act on what they
read. It treats these as hostile:

- every page, with its redirects, scripts and DNS answers
- a web page open in a browser on the same network as the API
- text on a page that tries to instruct the agent
- a server that impersonates the session port to a client

Without `API_KEYS`, the service trusts every caller that can reach the API. With
`API_KEYS`, it trusts the holder of each listed key. It trusts the holder of a
session token within that token's mode, `act` or `browse`. A token that
`API_CALLERS` names can also use the API, on the session port. The string that
`setup_server.py` prints holds such a token, and a token that may ask for a
handoff. Whoever has the string can use the service from any address in
`SESSION_SOURCES` until `setup_server.py --new-token` replaces the token.

| Threat | Control |
|---|---|
| A page or a caller reaches a private or denied address | [The Guard](#the-guard) |
| A connection bypasses the Guard | [The egress rules](#the-egress-rules) |
| A web page sends requests to the API | [The API gate](#the-api-gate) |
| A caller without a key uses the API | [`API_KEYS`](#the-api-gate) |
| A page or a caller exhausts the service | [Resource limits](#resource-limits) |
| Text on a page instructs the agent | [Prompt-injection screening](#prompt-injection-screening) |
| A log line or a cookie jar leaks a credential | [Logs and stored cookies](#logs-and-stored-cookies) |
| A session exceeds its token or leaks a secret | [Session controls](#session-controls) |
| A server impersonates the session port | [The pinned key](#session-controls) |
| A handoff exposes a secret or admits the wrong person | [Handoff controls](#handoff-controls) |

[Configuration](docs/configuration.md) and
[Browser sessions](docs/browser-sessions.md) describe the settings and the
requests behind each control.

### The Guard

The Guard is a SOCKS5 proxy inside the service. Every API load and every session
connects through it. It resolves each host name once, checks every address in
the answer, and connects to the address it checked, so a second DNS answer
cannot redirect the connection.

It refuses private, loopback, link-local, shared and reserved addresses, an IPv4
address embedded in a mapped, 6to4 or NAT64 IPv6 address, and the addresses and
domains in the deny settings. It closes a connection that receives more than
`LOAD_MAX_BYTES` from the site.

Pacing, cooldowns and cookie jars are keyed on the site of the host the browser
loads. The service refuses a URL whose host the browser and Python parse
differently, such as `http://a.example\@b.example/`, before it loads anything.

### The egress rules

The image's entrypoint loads an nftables table into the container's network
namespace. It applies the Guard's address rules to connections that bypass the
Guard, such as one from a browser exploit or from WebRTC. Only these leave the
container:

- DNS to the configured nameservers
- TCP to SearXNG, when `SEARXNG_URL` is set
- TCP to the model for the json and summary formats, when `EXTRACT_URL` is set
- new TCP connections to public addresses

The entrypoint then switches to UID 10001 with no capabilities and
`no-new-privileges`, so the service cannot change the rules. The service checks
that the rules are loaded before it listens. The entrypoint refuses to load the
rules into a namespace that holds a bridge, a veth or a physical interface. With
host networking that namespace is the host's, and the rules would cut off the
host's network.

### The API gate

The gate is the API's first middleware. Before it reads a request body, it
refuses:

- a `Host` header that is neither an IP address nor a name in `API_HOSTS`
- any request with an `Origin` header
- a POST whose content type is not `application/json`

A web page can send such requests without a CORS preflight, or read the answers
through DNS rebinding.

With `API_KEYS` set, the gate also requires `Authorization: Bearer <key>` on
every request except `GET /` and `HEAD /`. The service stores the SHA-256 hash
of each key, and compares the hash of the presented key with every stored hash
using `hmac.compare_digest`. The service refuses to start when `API_KEYS` is
empty or malformed, or lists a name or a key twice.

Without a key, `GET /` returns the service's name, version, status and limits,
and whether search is on. The Pacer's counts and cooling sites, the open pages
and sessions, the browser's version and the egress state require a key when
`API_KEYS` is set. Any `GET /` starts the browser when it is not running or is
due for a relaunch.

A scrape's `headers` accept `Cookie`, `User-Agent` and `Accept-Language`. Any
other header is a 400, because the browser would send it with every request the
page makes, to other sites and along redirects. A `Cookie` is limited to the
target's registrable domain.

### Resource limits

- **Time.** `timeout` is the deadline for the whole scrape: the wait for the
  Pacer, the load, a screenshot, PDF reading and conversion. A caller that
  disconnects cancels its load. Crawls and maps have deadlines of their own,
  which cancel the load in progress.
- **Size.** The service refuses a page over `PAGE_MAX_BYTES` before its HTML
  leaves the browser. It refuses a PDF, a download, or a JSON, text or XML
  response over `FILE_MAX_BYTES` without reading it, by its stated length, the
  bytes on the network, or its uncompressed length as measured in the browser.
  It cancels a download when the file passes the limit. It cancels every download
  a page starts by itself, and deletes its file.
- **Worker processes.** PDF reading, page conversion and a crawl's path patterns
  run in separate processes. The service kills them after `PDF_MAX_S`, after
  `CONVERT_MAX_S`, and after 1 second for each page's links.
- **Sitemaps and `robots.txt`.** The service unpacks and parses a sitemap in
  time linear in its size, off the event loop, and reads a bounded part of
  `robots.txt`.
- **Browser and event loop.** The service kills a browser that does not launch
  within `LAUNCH_S` or close within 10 seconds. A watchdog ends the process when
  the event loop stalls for `WATCHDOG_S`, so that a restart policy can start it
  again.
- **Page loads.** The Pacer limits how often the shared address loads pages from
  one site and in total. It refuses a load that cannot get a page slot in time.
  Between two actions, a page in a session can start three navigations by
  itself.
- **Search engines.** With `REFUSE_RESULTS_PAGES` on, the service refuses to
  load a search engine's results page, so one caller cannot get the engine to
  ban the shared address. It is off by default.

### Prompt-injection screening

The service scans every page's text, attributes, links, metadata and hidden
text, the URLs a map returns, and every session reply. It reports text that
matches a rule. For a caller in `UNATTENDED_CALLERS` it also removes that text.
It cannot screen `rawHtml` or a screenshot, so such a caller gets an empty
`rawHtml` with a warning, and a 403 for a screenshot.

For every caller, it removes text that no reader can see, and hidden text that
matches a rule. It joins lines before matching, to find a phrase split across
them. It matches non-ASCII text without invisible format characters, in NFKC
form, with Cyrillic and Greek lookalikes read as Latin letters. The error for a
failed load names the browser's error code and omits the error's text, which can
contain a URL the site chose.

Screening applies per request. A request from another address does not change
what an unattended caller receives.

### Logs and stored cookies

- Log lines identify a page by its host or its site. The line for a page that
  matches an injection rule includes the URL without its user name, password and
  query.
- The service removes the user name and password from every URL it logs,
  including a URL whose `@` is written as `%40`. A reply still contains the
  caller's URL as sent: in `metadata.sourceURL`, in a session's `url`, and in a
  "navigation failed" note.
- No log line contains an API key, its hash or the `Authorization` header.
  aiohttp logs the offending line of a request it cannot parse, which can be
  that header or a URL with a password. The service keeps the reason and drops
  the line.
- The browser's error is logged as one word of at most 100 characters, and a
  caller's `origin` as one word, so neither can forge a log line.
- Cookie jars, one per site and one per account, are files with mode 0600 in
  directories with mode 0700. The stored browser identity also has mode 0600.
  The service sets those modes on existing jars at each start.
- A scrape that sends its own `Cookie` header uses no cookie jar, so cookies the
  site sets for that login never reach another caller.

### Session controls

- The service stores each session token as its SHA-256 hash, and accepts it only
  from an address in `SESSION_SOURCES`.
- The session port uses TLS 1.3 with a self-signed key that clients pin. The MCP
  client accepts only strict DER certificates. OpenSSL also accepts BER, which
  can encode a certificate that the two read as holding different keys.
- A session accepts a request only from the token that opened it. For another
  token's session id, the service answers as it does for an unknown id. A token
  can have `SESSION_MAX_PER_CALLER` sessions open, 3 by default.
- A `browse` token's session refuses every request except GET, HEAD, OPTIONS and
  a bot wall's challenge response. It allows a POST to
  `/cdn-cgi/challenge-platform/` only on the site of the page that sends it.
- Every action has a time limit, `SESSION_ACTION_MAX_S` at most.

`type_secret` types a value from the caller's vault:

- It types only into an https page and frame whose host is one of the vault
  item's hosts, with or without `www.`. It refuses a subdomain of an item's
  host. It types a password only into a password field, and a concealed value
  never into a textarea.
- The service then masks the value in every reply, as typed and in the encodings
  that Firefox and page scripts are likely to use: URL and form encoding,
  percent-encoding with upper-case or lower-case digits, and the snapshot's JSON
  and YAML escapes. It masks the whole value of the field, even when the page
  has changed it.
- `wait` matches the page's text after masking, so it cannot confirm part of a
  secret.
- The service refuses a screenshot while the secret is visible, or while the
  field holds a value and is not a password field.
- A session refuses a navigation from an https page to an http address when it
  is a form's POST or when the address contains the secret. Firefox's own
  warning is off, since nobody can answer it. A redirect from https to http is
  not checked, because the browser follows it without asking the service.

### Handoff controls

During a handoff, a person finishes a session's page in their own browser. The
service rejects every agent action on the session with HTTP 409 `HANDOFF_LIVE`.
`GET /session` returns the session's id, its ages, the handoff's state and the
limits, and nothing about the page.

#### Who can open the link

- `HANDOFF_SOURCES` must list only the devices that people use to open links.
  The agent receives the link, so an agent that can reach the handoff port from
  a listed address can open it. The service refuses to start when
  `HANDOFF_SOURCES` overlaps `UNATTENDED_CALLERS`.
- The service refuses a claim from the address that requested the handoff when
  the session's token is `browse`, or when the address is in
  `UNATTENDED_CALLERS`. An attended agent with an `act` token can claim from its
  own address, because the agent and the person may use the same machine.
- Five refused claims or `/about` requests from one address within a minute
  block further ones from it. A refusal is counted when the request arrives.
  `/about` requires the link's token, as a claim does. It returns the agent's
  reason and the site without using up the link, because a VNC claim takes about
  half a minute to answer.
- With `HANDOFF_TLS=off` the port is behind a TLS proxy, and every request comes
  from the proxy's address. The claim limit and the address checks then see one
  caller, and the proxy must admit only people's devices. The service cannot
  distinguish a person's claim from the agent's, so it refuses to start with
  `HANDOFF_TLS=off` and `HANDOFF_BROWSE_POSTS=on`.
- Without `HANDOFF_TLS_CERT`, the service creates a certificate and the
  authority that signs it, which each device must trust. The authority's
  critical name constraints permit only `HANDOFF_URL`'s host and, for a DNS
  name, its subdomains. Its private key is never written to a file.
  `--handoff-cert` prints its fingerprint.

#### What the agent can read afterwards

The agent must not read what the person typed. It receives `[secret]` instead,
for a user name or a search as well as a password.

- A field scan reads the fields in every tab. It runs before the service relays
  a click, Enter, a space, a copy, a cut or a paste of the session's clipboard,
  when the handoff opens and when it ends. Once a person has opened a handoff on
  a session, it also runs before every agent action and before the action's
  reply, which finds a field the browser fills again after a reload or a step
  back. `GET /session` runs no scan. It returns the page's address and title
  with the values already known masked.
- The field scan tracks every password, one-time-code and secret field from the
  first time it finds one, empty or not. The service also tracks the field with
  focus before each character the person types, including an element the page
  made editable. The service masks a tracked field's whole value from then on,
  whatever it becomes, so an agent that edits the field reads nothing of the old
  value.
- In both views, the service masks every run of typing and every paste of at
  least four characters.
- The service keeps the address, without its fragment, of each document the
  person typed in, and tracks every filled text field in a document at one of
  those addresses. This covers a code entered one digit per field, which is too
  short to mask by value.
- The service refuses the agent's screenshot, and its copy, while a value that
  the agent typed with `type_secret`, or that the field scan read from a
  password or code field, is visible anywhere on the page. For a value known
  only from the person's typing, it refuses them while the value is visible in a
  form field. Page text containing such a value blocks neither, and is masked in
  replies.
- The service refuses the agent's copy when the selection contains, or cuts
  into, a typed value in the page's text. It tracks a field the agent pastes
  into.
- If the final field scan fails, the handoff ends as `failed`, and every action
  on the session returns 409 `UNSWEPT` until a field scan succeeds.

#### What the view can show

- A person's copy or cut in the live view goes to their own device's clipboard,
  and never to the session's. The service refuses it from a password field, and
  while a value the agent typed with `type_secret`, or one read from a password
  or code field, is visible on the page.
- When the link is claimed from the address that requested the handoff, the
  claimant may be the agent. The service then records every masked value and
  every filled tracked field, and applies the agent's screenshot rule to them in
  every live-view frame and every VNC screen update:
  - A value read from a password or code field counts wherever it is visible. A
    value known only from typing counts while it is visible in a form field. A
    recorded field counts while it holds a value that is not shown as dots.
  - If one is visible at the claim, the handoff ends as `failed` before the view
    opens. If one becomes visible later, the stream stops and the handoff ends
    as `failed`. The live view refuses the claim with 409 `UNSWEPT` when the
    page cannot be scanned and a person has typed in the session before.
  - A value first typed after the claim is not restricted. A recorded value
    typed again is, such as the same user name entered a second time.
  - Copying from such a live view follows the agent's copy rule, for text typed
    before or after the claim.

#### The VNC view

These apply to the `-vnc` image with `HANDOFF_VNC=on`:

- The X server listens on no network port. It accepts RFB on a unix socket in a
  directory that only the service's user can enter. The handoff port's
  WebSocket, after the same claim, is the only way to reach it.
- The service parses every RFB message from the person's browser. It closes the
  socket on a message type the view does not support, and limits the encodings
  to the supported ones.
- The X server receives only pointer movement, the left button and the wheel,
  and only below the browser's toolbar.
- The service sends the person's notes, such as one that says a click was
  dropped, as text messages on the same WebSocket. They contain only the
  service's own words.
- The X server receives no keys. The service types them into the session's tab
  through the browser's automation protocol, so they cannot trigger the
  browser's shortcuts. It accepts the live view's keys and drops the rest.
- Copy, cut and paste use the session's own clipboard. The service drops VNC
  clipboard messages in both directions.
- While the session holds a secret the agent typed, the service checks every
  page, and every tab's address and title, before each screen update. If the
  secret is visible, the handoff ends as `failed` and no more is sent.
- Browser policies turn off developer tools, file dialogs, `file:` pages and
  `about:config`. Every load in every window goes through the session's Guard.
- When the handoff ends, the session returns to the headless browser on a blank
  tab without loading a page. The service stops the X server and the headed
  browser.

## Known limits

### Masking and typed values

- The service cannot read a closed shadow root. It does not detect a typed
  secret shown only inside one, and does not refuse a screenshot of it.
- If a page replaces a field with a copy after a secret was typed, the field is
  no longer tracked. The value is still masked where it appears as typed or in a
  known encoding.
- A page that writes a secret in another encoding, such as base64, exposes it in
  a reply.
- Masking replaces a value wherever it appears as a substring. An agent that can
  put candidate values on a page, and see which come back as `[secret]`, can
  confirm a guess. A short value takes few guesses. This applies to a secret the
  agent typed and to what a person typed.
- Outside its field, typing is masked in the runs it was sent in. If a page
  copies a field into its own text while the person types in pieces, with a
  click between them, a piece under four characters is visible. If a page
  rewrites the typed text, the rewritten text is visible.
- The service matches a typed value by its characters. It does not match a page
  that repeats the value in another form, such as one word per element with
  other text between them, and the agent can copy a part of it.
- Text the agent later types or pastes into a tracked field is masked in its own
  replies, and blocks its screenshot while the field holds it.
- At an address the person typed on, every filled text field stays masked for
  the rest of the session, including prefilled fields and the agent's later
  input. The same form at another address, or with a different query string, is
  not covered.
- In a view claimed from the requesting address, a recorded field is known only
  while its document exists. After a reload or a step back, only its value is
  checked, so a value under four characters, such as one digit of a code, is
  then visible. The VNC view reloads the page when it opens, and checks values
  only.
- A vault field that is neither a password nor concealed, such as a member
  number, can be typed into any text input on the item's site.

### The API and sessions

- The API uses plain HTTP, so an API key crosses the network unencrypted. Use a
  TLS proxy for a caller on another network.
- The API does not limit wrong keys. A key from `openssl rand -hex 32` has 256
  bits and cannot be guessed. A short key can.
- The service reads `API_KEYS` at start. A removed key works until the service
  restarts.
- An outcome line's `caller` field contains the `origin` from the caller's
  request body, as one word. The caller chooses it, and the service does not
  remove a password from it.
- A page in a `browse` session can open a WebSocket and send frames to any host
  the Guard allows. The browse rule covers requests, and WebSocket frames are
  not requests. Playwright's `route_web_socket` has no effect under Camoufox.
- The browse rule checks each request as the page sent it. If a site answers its
  own challenge POST with a 307 or 308, the browser sends the same POST to the
  new address, on any site, without asking the service.
- A page that still answers 403, 429 or 503, or still has a challenge page's
  title, after `CHALLENGE_WAIT_MS` starts a cooldown for its whole site,
  whichever caller loaded it. An API load without its own `Cookie` also deletes
  the site's cookie jar. One page that answers a plain 403 is enough.
- With `REFUSE_RESULTS_PAGES` on, a site's own HTTP redirect to a search
  engine's results page still loads, in the API and in a session. The browser
  follows a redirect without asking the service.

### The network and the handoff's certificate

- The Guard and the egress rules classify an IPv6 address by its range, so both
  allow a host on your own network that has a global IPv6 address. List your
  network's IPv6 prefix in `SESSION_DENY_ADDRS` or `DENY_ADDRS_FILE`, which
  accept IPv6 networks. A Docker network has no IPv6 unless it is created with
  it.
- The egress rules apply inside the container's network namespace. A process
  that escapes the container bypasses both them and the Guard.
- The kernel's deny list is read when the container starts. The Guard follows
  changes to `DENY_ADDRS_FILE` while it runs. Until the rules are reloaded or
  the container restarts, a connection that bypasses the Guard can reach an
  address added since the start.
- An authority created for a DNS name in `HANDOFF_URL` can also sign for that
  name's subdomains, which X.509 name constraints cannot exclude. An authority
  created for an address can sign only for that address.
- It is not confirmed that every browser and operating system enforces name
  constraints on an authority that a person added by hand. OpenSSL does.

### Prompt-injection screening

- Screening matches known phrasings. It reports likely attempts and cannot show
  that a page is safe. It does not recognize lookalike letters from scripts
  other than Cyrillic and Greek.
- Hidden-text detection misses text pushed off the right or bottom of the page,
  `text-indent`, and text in its background's color. It does not evaluate
  `zoom`, a filter function other than `opacity()`, a `clip-path` of `path()`,
  `rect()` or `xywh()`, or a polygon whose points use `calc()`. The service
  scans that text as visible page text.

## How the code is checked

CI checks every push to `main` and every pull request into it for committed
secrets, vulnerable dependencies and static-analysis findings. On GitHub it also
builds the image, runs the tests under its entrypoint and egress rules, and
scans it for known vulnerabilities with a fix.
[docs/development.md](docs/development.md) lists each check and the repository's
settings.
