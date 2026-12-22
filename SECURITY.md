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

- the service in `service/`, including the private-address guard, the `/v2`
  API, its gate and its keys, browser sessions, TLS pinning and session
  tokens
- the image's entrypoint and its egress rules
- the MCP client in `mcp/`
- the CI workflows in `.github/workflows` and `.forgejo/workflows`

Out of scope, and best reported upstream:

- [Camoufox](https://github.com/daijro/camoufox), the browser
- [SearXNG](https://github.com/searxng/searxng), the search backend

A way past `API_KEYS` is in scope. A deployment without `API_KEYS` that
exposes the `/v2` API to an untrusted network is out of scope. Without keys
the API takes every caller. The README says to keep such an API on localhost
or a trusted network.

## Threat model

rynocrawl loads pages that anyone can write, for agents that act on what they
read. It treats these as hostile:

- every page, its redirects, its scripts and the DNS answers for its names
- a web page open in a browser on the same network as the API
- text on a page, as a way to steer the agent that reads it

Without `API_KEYS`, it trusts the callers on the network the API is published
to. With `API_KEYS`, it trusts the holder of each key listed there. It trusts
each holder of a session token within that token's mode.

### Controls

| Threat | Control |
|---|---|
| A load or a session reaches a private or denied address | The Guard |
| A connection goes around the Guard | The egress rules, and the drop to uid 10001 |
| A web page uses the API as a proxy | The gate |
| A caller without a key uses the API | `API_KEYS`, at the gate |
| A page or a caller stalls or exhausts the service | Hard stops, size limits, the worker process and the watchdog |
| Text on a page steers the agent | Prompt-injection screening |
| A session leaks a secret or acts beyond its token | Session controls |

The Guard is a SOCKS5 proxy inside the service, and every load and every
session connection goes through it. It resolves each name once, checks every
answer, and connects to the address it checked. It refuses private, loopback,
link-local, shared and reserved addresses, an IPv4 address inside a mapped,
6to4 or NAT64 IPv6 address, and the addresses and domains in the deny
settings. It closes a connection that brings more than `LOAD_MAX_BYTES`.

The egress rules are an nftables table in the container's network namespace,
loaded by the image's entrypoint. They refuse what the Guard refuses for a
connection that never went through it, such as one from a browser exploit or
from WebRTC. Only DNS to the configured nameservers, TCP to SearXNG when
`SEARXNG_URL` is set, TCP to the json and summary formats' model when
`EXTRACT_URL` is set, and new TCP to public addresses leave the container. The
entrypoint then drops to uid 10001 with no capabilities and no-new-privs, so
the service cannot change the rules. The service checks that the rules are
loaded before it listens. The entrypoint refuses to load them into a namespace
that holds a bridge, a veth or a physical interface: under host networking
that namespace is the host's, and the rules would cut the host off.

The gate is the API's first middleware. It refuses a request whose `Host` is
not an IP address or an `API_HOSTS` name, any request with an `Origin` header,
and a POST that is not `application/json`, before it reads the body. Those are
the requests a web page can send with no preflight, or read back through DNS
rebinding.

With `API_KEYS` set, the gate first refuses any request but `GET /` and
`HEAD /` that brings no key it holds, as `Authorization: Bearer`. The service
keeps each key as its SHA-256 hash. It compares the hash of the key a request
brings with every stored hash, each by `hmac.compare_digest`. A malformed
`API_KEYS`, an empty one, a name given twice or one key under two names stops
the service at start. No log line holds a key, a hash or the `Authorization`
header. aiohttp logs a request its parser refuses with the line it failed on.
The service keeps the parser's reason and drops that line, which can be an
`Authorization` header or a request line with a password in its URL.

`GET /` answers a request without a key with the service's name, version,
status and limits, and whether search is on. The Pacer's counts and cooling
sites, the open pages and sessions, the browser's version and the egress state
go only to a request with a key, or to any request when `API_KEYS` is not set.
Any `GET /` launches the browser when it is not running or is due a relaunch.

Pacing, a blocked site's cooldown and the cookie jar are keyed on the site of
the host the browser loads. A URL whose host the browser and Python read
differently, such as `http://a.example\@b.example/`, is refused before any
load and any turn at the Pacer, in the API and in a session.

Each scrape stops at its `timeout`, the deadline of the whole request. The
wait for its turn, the load, a screenshot, a PDF's read and the conversion all
come out of it. A caller that disconnects stops its load. A page may bring at
most `PAGE_MAX_BYTES` of HTML, and a page over it is refused before its HTML
leaves the browser. A PDF, a download, or a JSON, text or XML response may be
at most `FILE_MAX_BYTES`. One whose stated length, or whose bytes on the
network, are over it is refused unread. One sent compressed is measured
unpacked in the browser, and one over it is refused before it is read. A
download is cancelled once its file passes the limit. A PDF is read in a
worker process that is killed after `PDF_MAX_S`, a page becomes its answer in
worker processes killed after `CONVERT_MAX_S`, and a crawl's patterns run in a
worker process with 1 second for each page's links. A crawl and a map end at
their own deadlines, stopping the load in progress. A sitemap is unpacked and
read in time linear in its size, off the event loop, and map reads a bounded
part of `robots.txt`. A load that gets no page slot within its wait is
refused. A browser that does not
launch within `LAUNCH_S`, or close within 10 seconds, is killed. A watchdog
ends the process when the event loop stalls for `WATCHDOG_S`, so a restart
policy can start it again. The Pacer limits how often the shared
address loads a page, from one site and from all of them. With
`REFUSE_RESULTS_PAGES` on, the service loads no search engine's results page,
so one caller cannot get the shared identity blocked by an engine. It is off
by default.

Prompt-injection screening scans every page's text, attributes, links,
metadata and hidden text, map's URLs, and every session reply. It flags what
trips a rule. For a caller in `UNATTENDED_CALLERS` it removes that text as
well. Such a caller gets no `rawHtml` and no screenshot, from a scrape or a
session, since neither can be screened. Text that no reader can see is always
removed, and hidden text that trips a rule is dropped whole. A phrase split
across lines is found in the lines rejoined. Text outside ASCII is matched
without invisible format characters, in NFKC form, and with Cyrillic and Greek
lookalikes read as Latin. A failed load's error names the browser's error
code, and never quotes the error's own text, which can carry a URL the site
chose.

The service's log lines name a page by its host or its site. The line for a
page that trips an injection rule gives its URL without the userinfo or the
query. A failed load's line gives the browser's error as one word of at most
100 characters, so a site's words cannot start a log line. A caller's
`origin` is cut to one word, so it cannot start a log line of its own.

No log line carries a URL's user name and password. Each error, refusal and
URL is logged with the userinfo taken out of every URL in it, an `@` written
as `%40` included, and the host kept. A reply still holds the caller's URL as
the caller wrote it: in `metadata.sourceURL`, in a session's `url`, and in a
"navigation failed" note.

A scrape's `headers` take `Cookie`, `User-Agent` and `Accept-Language` only,
and any other is a 400. A header set on a page goes with every request the
page makes, to other sites and along redirects. A `Cookie` stays on the
target's registrable domain. A scrape that brings its own `Cookie` gets no
cookie jar, so what a site sets for that login never reaches another caller.
The cookie jars, per site and per account, are files of mode 0600 in
directories of mode 0700, and the stored browser identity is 0600 too. The
service sets those modes on the jars it holds each time it starts.

Session controls:

- Each token is stored as its SHA-256 hash, and works only from an address in
  `SESSION_SOURCES`.
- The session port uses TLS 1.3 with a self-signed key that clients pin.
- A `browse` token's session refuses every request but GET, HEAD and OPTIONS,
  and a bot wall's challenge answer. An answer to
  `/cdn-cgi/challenge-platform/` goes only to the site of the page that sends
  it.
- `type_secret` types only into an https page and frame on one of the vault
  item's hosts, or that host with `www.` added or taken away. A subdomain of
  an item's host is refused. A password goes only into a password field, and
  a textarea takes no concealed value.
- A typed secret is masked in every reply: as typed, in the URL and form
  encodings Firefox uses and the ones a page's script is likely to write,
  percent-encoded in upper or lower case, and with the snapshot's JSON and
  YAML escapes. The field it went into is masked whatever the page made of
  it. A screenshot is refused while the secret can be seen, or while that
  field holds anything and is not a password field.
- Each reply is cut for the caller that asked, so a poll from another address
  never changes what an unattended caller's reply holds.
- A token may hold `SESSION_MAX_PER_CALLER` sessions at once, 3 by default,
  each driven by its own id. Another token's id answers as an unknown one.
- Every action is bounded, and none takes longer than `SESSION_ACTION_MAX_S`.

Handoff controls, for a session a person finishes in their own browser:

- `HANDOFF_SOURCES` must name only the devices people open a handoff link
  on. The link goes to the agent that asked for it. An agent that can reach
  the handoff port from an address in `HANDOFF_SOURCES` can open its own
  link. The service refuses to start when `HANDOFF_SOURCES` overlaps
  `UNATTENDED_CALLERS`.
- A claim from the address that asked for the handoff is refused when the
  session's token browses only, or when that address is in
  `UNATTENDED_CALLERS`. An attended agent whose token acts may claim from
  its own address, as an agent on the person's own machine does. Such a
  view shows no more of what a person typed before the claim than the
  agent's own screenshot would.
- At a claim from the asking address the service notes what a person has
  typed into the session: every value the sweeps masked, and every field
  they watched that holds anything. The agent's screenshot rule then applies
  to those in every frame of the live view and every screen update of the
  VNC view. A value read from a password or code field bars the view
  wherever it shows. A value known only because a person typed it bars the
  view while it shows in clear in a form field. A noted field bars it while
  it holds anything and shows no dots. A claim made while one shows ends the
  handoff as `failed` before the view opens. A view that comes to show one
  stops, and the handoff ends as `failed`.
- A value first typed after the claim is no bar to that view. A noted value
  typed again bars it, such as the same user name typed into the login form
  a second time.
- The live view's copy from the asking address follows the agent's copy
  rule. What a person typed bars it as it bars the agent's copy, typed
  before the claim or after it.
- With `HANDOFF_TLS=off` the port sits behind a TLS proxy, and every request
  comes from the proxy's address. The proxy must then admit only people's
  devices. The claim's rate limit and the address checks see one caller.
  The service cannot tell a person's claim from the asking agent's there, so
  it refuses to start with `HANDOFF_TLS=off` and `HANDOFF_BROWSE_POSTS=on`.
- The certificate the service makes is signed by an authority made with it.
  A device trusts that authority. Its critical name constraints permit
  `HANDOFF_URL`'s host alone, and its private key is never written to a
  file. `--handoff-cert` prints the authority's fingerprint.
- Every password, one-time-code and secret field is watched from the moment
  a sweep first sees it, empty or not, and read again on every sweep. The
  live view also masks every run of typing and every paste of four
  characters or more. The agent reads `[secret]` in place of each, a typed
  user name or search included.
- The field a person types into is watched as a secret's field is, an
  element the page made editable included. The focus is asked before every
  character, so a field the page moves to mid-run is watched too. A watched
  field's whole value is masked whatever it becomes, so an agent that edits
  the field reads nothing of it.
- Once a person has typed into a session, the sweep runs before every action
  of the agent's and before every reply to it. It finds a field the browser
  filled again after a reload or a step back.
- The service keeps the address, without its fragment, of each document the
  person typed on. Every filled text field of a document at one of those
  addresses is watched whenever the sweep runs there, whatever it holds. One
  digit of a code in a box of its own is too short for any mask, and is
  masked as its field.
- A value known only because a person typed it bars the agent's screenshot
  and its copy while it shows in clear in a form field: an input, a
  textarea, or an element the page made editable. Page text that holds it
  bars neither, and stays masked in what the agent reads. A secret the agent
  typed, and a value read from a password or code field, bar both wherever
  they show.
- The agent's copy is refused when its selection holds, or cuts into, a
  typed value where the page's text says it. A field the agent pastes into
  is watched from then on.
- A person's copy or cut in the live view goes to their own device's
  clipboard, under the refusals of the agent's copy. Nothing leaves from a
  password field, or while a secret the agent typed, or a value read from a
  password or code field, shows on the page. The session's clipboard takes
  no part.
- A handoff whose last sweep fails ends as `failed`. Every action on the
  session then answers 409 `UNSWEPT` until a sweep succeeds.
- While a handoff is live, `GET /session` returns the session's id, its
  ages, the handoff's state and the limits. It returns nothing of the page.
- The person's page reads the agent's reason and the site at `/about`
  before it claims the link, since the VNC view's claim takes half a
  minute to answer. `/about` takes the link's token, spends nothing, and is
  refused as a claim is.
- A refused claim, or a refused `/about`, is counted when it arrives. Five
  in a minute from one address refuse every further claim and `/about` from
  it.

The VNC view's controls, in the `-vnc` image with `HANDOFF_VNC=on`:

- The X server listens on no port. It takes RFB on a unix socket in a
  directory only the service's user can enter. The handoff port's WebSocket,
  past the same claim, is the only way to it.
- The service reads every RFB message the person's browser sends. A message
  of a kind the view does not carry ends the socket. The encodings are cut to
  the ones it carries.
- The pointer reaches the X server with the left button and the wheel alone.
  It is kept below the browser's toolbar.
- No key reaches the X server. Keys are typed into the session's tab through
  the browser's automation channel, so none reaches the browser's own
  shortcuts. The view takes the live view's keys and drops every other.
- Copy, cut and paste use the session's own clipboard. The VNC clipboard is
  dropped both ways.
- While the session holds a secret the agent typed, each screen update goes
  to the person only after a check of what the tabs show: each page, and each
  tab's address and title, which the browser's window shows. A check that
  finds the secret ends the handoff as `failed`, and nothing more is sent.
- The headed browser runs under policies that turn off developer tools, file
  dialogs, `file:` pages and `about:config`. Every load in any of its windows
  goes through the session's Guard.
- When the handoff ends, the session moves back to the headless browser on a
  blank tab and loads nothing. The X server and the headed browser are
  stopped.

[Configuration](docs/configuration.md) and
[Browser sessions](docs/browser-sessions.md) give the details of each.

### Known limits

- A closed shadow root cannot be read from the page. A typed secret shown only
  inside one is not seen, and a screenshot is not refused for it.
- A page that replaces a field with a copy after a secret went in moves the
  value out of the field masking's reach. The value is still masked wherever
  it appears as typed or in a known encoding.
- A page that writes a secret in any other spelling, such as base64, shows it
  in a reply.
- The authority made for a DNS name in `HANDOFF_URL` can also sign for that
  name's subdomains. X.509 name constraints have no way to leave them out.
  An authority made for an address signs for that address alone.
- Whether each browser and operating system enforces name constraints on an
  authority a person added by hand is not confirmed. OpenSSL does.
- A mask replaces a value wherever it appears as a substring. An agent that
  can put candidates on a page and see which come back as `[secret]` can
  confirm a guess, and a short value takes few guesses. That holds for a
  secret the agent typed and for what a person typed alike.
- Outside its field, typing is masked in the runs it was sent in. A page that
  copies a field into its own text while the person types in pieces, with a
  click between them, shows a piece under four characters. A page that
  rewrites what was typed into its own text shows the rewritten text.
- A typed value is found in a page's text as the characters that were typed.
  A page that says it back another way, such as one word to an element with
  other text between, is not matched, and the agent can copy a piece of it.
- After a handoff, each sweep masks whatever a watched field holds. Text the
  agent itself later types or pastes into a watched field is masked in what
  the agent reads, and bars its screenshot while the field holds it.
- At an address the person typed on, every filled text field stays masked
  for the rest of the session, the page's own prefilled fields and the
  agent's later typing included. The same form at another address, or a
  query string that differs, is not covered by this rule.
- A view claimed from the asking agent's address knows each field noted at
  the claim only while the field's document stays. After a reload or a step
  back the field is barred by its value alone. A value under four
  characters, such as one digit of a code in a box of its own, then shows in
  that view. The VNC view loads its page again as it opens, and goes by the
  values alone.
- An API key crosses the network in the clear, since the API speaks plain
  HTTP. A caller on another network needs a TLS proxy in front of the API.
- The API sets no limit on wrong keys. A key from `openssl rand -hex 32` has
  256 bits, past any guessing. A short key can be guessed.
- `API_KEYS` is read at start. A removed key works until the service
  restarts.
- An outcome line's `caller` field holds the `origin` a caller names in its
  request body, as written, within its one word. It is the caller's own label,
  and the service does not read it as a URL.
- A vault field that is neither a password nor concealed, such as a member
  number, may go into any text-like input on the item's site.
- A `browse` session's page can open a WebSocket and send frames to any host
  the Guard allows. The browse-only rule covers requests, and WebSocket
  frames are not requests. Playwright's `route_web_socket` would cover them,
  but it has no effect under Camoufox.
- A `browse` session's rule reads each request as the page sent it. A site
  that answers its own challenge POST with a 307 or 308 sends the browser on,
  with the same POST, to the address it names, on any site. The session does
  not see that request to refuse it.
- The Guard and the egress rules judge an IPv6 address by its range. A host
  on your own network with a global IPv6 address passes both. List your
  network's IPv6 prefix in `SESSION_DENY_ADDRS` or `DENY_ADDRS_FILE`, which
  take IPv6 networks. A Docker network has no IPv6 unless it is created with
  it.
- The egress rules hold inside the container's network namespace. A process
  that escapes the container is outside them, and outside the Guard.
- The kernel's deny list is the copy read when the container started. The
  Guard follows `DENY_ADDRS_FILE` while it runs. A connection that goes around
  the Guard can reach an address added to the file since the start, until the
  rules are reloaded or the container restarts.
- The hidden-text marking does not see text pushed off the right or the bottom
  of the page, `text-indent`, or text in its background's colour. It does not
  read `zoom`, a filter function other than `opacity()`, a `clip-path` of
  `path()`, `rect()` or `xywh()`, or a polygon whose points use `calc()`. That
  text is scanned as page text.
- Injection screening matches phrasings it knows. It flags likely attempts,
  and cannot show that a page is safe. Lookalike letters from scripts other
  than Cyrillic and Greek pass unread.
- A page that still answers 403, 429 or 503, or still has a challenge's
  title, after the challenge wait cools its whole site for
  `BLOCK_COOLDOWN_S` and discards the site's jar, whichever caller's load met
  it. A plain 403 on one page does that too.
- A site's own HTTP redirect to a search engine's results page loads, in the
  API and in a session, with `REFUSE_RESULTS_PAGES` on. The browser follows a
  redirect without asking the service.

## How the code is checked

CI checks every push to `main` and every pull request into it for committed
secrets, vulnerable dependencies and static-analysis findings. On GitHub it
also builds the image, runs the tests under its entrypoint and egress rules,
and scans it for known vulnerabilities with a fix.
[docs/development.md](docs/development.md) lists each check and the
repository's settings.
