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
  API and its gate, browser sessions, TLS pinning and session tokens
- the image's entrypoint and its egress rules
- the MCP client in `mcp/`
- the CI workflows in `.github/workflows` and `.forgejo/workflows`

Out of scope, and best reported upstream:

- [Camoufox](https://github.com/daijro/camoufox), the browser
- [SearXNG](https://github.com/searxng/searxng), the search backend

Also out of scope is a deployment that exposes the `/v2` API to an untrusted
network. The API has no authentication by design, and the README says to keep
it on localhost or a trusted network.

## Threat model

rynocrawl loads pages that anyone can write, for agents that act on what they
read. It treats these as hostile:

- every page, its redirects, its scripts and the DNS answers for its names
- a web page open in a browser on the same network as the API
- text on a page, as a way to steer the agent that reads it

It trusts the callers on the network the API is published to, and each holder
of a session token within that token's mode.

### Controls

| Threat | Control |
|---|---|
| A load or a session reaches a private or denied address | The Guard |
| A connection goes around the Guard | The egress rules, and the drop to uid 10001 |
| A web page uses the API as a proxy | The gate |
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
`SEARXNG_URL` is set, and new TCP to public addresses leave the container. The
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
network, are over it is refused unread. A download is cancelled once its file
passes the limit. A PDF is read in a worker process that is killed after
`PDF_MAX_S`, a page becomes its answer in worker processes killed after
`CONVERT_MAX_S`, and a crawl's patterns run in a worker process with 1 second
for each page's links. A crawl and a map end at their own deadlines, stopping the
load in progress. A sitemap is unpacked and read in time linear in its size,
off the event loop, and map reads a bounded part of `robots.txt`. A load
that gets no page slot within its wait is refused. A browser that does not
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
- An outcome line's `caller` field holds the `origin` a caller names in its
  request body, as written, within its one word. It is the caller's own label,
  and the service does not read it as a URL.
- A compressed response that states no length is measured only once the
  browser has unpacked it and the service has read it whole. Playwright gives
  no way to read part of a body. `LOAD_MAX_BYTES` bounds it on the network,
  and only the container's memory bounds it unpacked.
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
