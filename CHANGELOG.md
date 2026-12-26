# Changelog

Each release is tagged `v<version>` on the commit that sets its version.
[Releases](docs/development.md#releases) describes how a release is cut.

## 0.3.2 - 2026-12-26

**Update the MCP client.** In every earlier release, its check of the session
port's certificate could be bypassed. Someone on the network path between the
client and the service could have received the session token and the secrets an
agent typed.

**Update the service if you use the handoff.** After a handoff, an agent could
take a screenshot of a short code the person had typed.

This release also fixes bugs in sessions, handoffs and rate limiting. A default
scrape keeps more of a documentation page, and writes code, tables and
superscripts correctly.

An agent on another machine is now set up with two commands and one string.

### Security

- The client parses the session port's certificate as strict DER. OpenSSL also
  accepts other encodings, so a server without the pinned key could send a
  certificate that the client's check read as the pinned one.
- The service refuses the agent's screenshot and copy while a code shorter than
  four characters, or one typed a digit per field, shows in a form field after a
  handoff. It checked those fields only when the session also held a longer
  value.
- The live view does not open from the agent's own address when the service cannot
  check the page for what a person typed in an earlier handoff.
- `wait` matches a page's text after masking. Matching the unmasked text let an
  agent recover a masked secret one character at a time.
- A browser error is masked before it is shortened. The cut could leave part of
  a secret in a note.
- The log names a malformed `SESSION_CALLERS` entry by its position. It quoted
  the entry's first part, which is the token when only a token was pasted.
- A 403 `TARGET_REFUSED` and the log name the refused host without the address
  it resolved to.
- The injection scan reads the URLs of search results, and decodes the URLs in a
  page's metadata.
- A caller's `Cookie` for an https URL is never sent over http, and an error
  from the browser about it is logged without the cookie.
- A load that is redirected to another site no longer saves that site's cookies
  in the first site's jar.
- The fingerprint model's files in the image belong to root.
- An API load cancels every download the page starts by itself. A page that
  started many could fill `/tmp` and crash the browser. Their files are deleted.
- A page can start three main-frame navigations between two session actions.
  A page that reloaded on a timer could use up `GLOBAL_PER_HOUR` for every
  caller.
- A session refuses a form on an https page that would send to an http address,
  and a load from https to http whose address contains a masked secret. The page
  stays as it was, and a note says so. Before, Firefox's own warning stopped the
  page: actions timed out, and a VNC handoff ended as `failed`.

### Connecting an agent

- `python3 -I setup_server.py`, beside `compose.yaml`, turns on browser sessions
  and the handoff, and prints one string. `rynocrawl-mcp connect` takes it on
  the agent's machine, which can be another one.
- `uvx` can run the MCP client from a release's tag, so the agent's machine
  needs no copy of it and no Python of its own.
- The session port can answer the `/v2` API over TLS, for the session tokens
  that the new setting `API_CALLERS` names. It is unset by default, and a
  session token then has no more access than before. The client uses that port
  for searches, scrapes, maps and crawls when `RYNOCRAWL_API_URL` is unset.
- `connect` also saves the certificate a browser must trust to open handoff
  links.
- A client configured with environment variables works as before.

### Scrape

- The default scrape keeps documentation sections whose id or class contains a
  word such as "comments", "menu" or "author", and keeps the headings of GitHub
  and Starlight pages.
- A privacy policy's sections on cookies and consent are kept. Consent banners
  are still dropped.
- Notes, cautions and footnotes written as `aside` inside the text are kept.
- A discussion page keeps its posts, with each author and date.
- Code blocks no longer have a backslash at the end of each line, and keep their
  indentation when each line is its own element. Code that opens a list item or
  a quote keeps its spaces and blank lines.
- A column of line numbers beside a code block is dropped.
- Table cells escape `|` and keep the lines of code in them. Layout tables
  become ordinary text.
- Superscripts and subscripts keep their tags: `10<sup>6</sup>`, where it was
  `106`.
- Every format includes the text and links of open shadow roots.
- RSS, Atom, JSON:API, JSON-LD and other `+json` and `+xml` responses come back
  as text. They were a 422. `text/markdown` and `text/json` come back without a
  code fence, and a byte order mark is dropped. A charset of `windows-31j` or
  `ms932` is read as Shift_JIS.
- Lazy-loaded images keep their address and alt text. Spaces in addresses are
  written `%20`. A video's address is absolute. A `<base>` inside a `<noscript>`
  is ignored.
- An injection rule no longer matches across a line break. For an unattended
  caller, two paragraphs that read as an instruction only together no longer
  remove the whole article.
- An error status with no body keeps its status. It was a 502.
- A 204 or 205 returns empty content.
- Each `$ref` in a `json` format's schema is checked as the validator will read
  it.
- Host names that never resolve no longer pile up threads in the service. All
  loads together hold at most 64 lookups, and one load at most two.

### Map and crawl

- Map warns when a site lists more URLs than it returns, and finds `search`
  matches past that limit. With `search` it may read more sitemaps, up to
  `MAP_MAX_LOADS`.
- Map falls back to the start page when the sitemap lists only pages outside its
  scope.
- A URL that several sitemaps list counts once toward `MAP_MAX_URLS`.
- A byte order mark no longer hides the first `Sitemap` line of a `robots.txt`.
- Crawl counts a page that it loaded and could not read, such as an archive,
  toward `limit` and `creditsUsed`. A later page that the site answers with 429
  counts toward `creditsUsed`.
- Crawl does not load a redirect's target twice, or the front page twice when it
  starts at a bare host. `creditsUsed` counts loads and can be higher than
  `total`.

### Rate limits

- A bare 429 starts the site's cooldown.
- A load that waited for its gap or its slot checks the site's cooldown and gap
  again before it goes.
- With a status other than 403, 429 or 503, a page counts as a bot wall's
  challenge only when its complete title is one. An article whose title
  contained such a phrase started its site's cooldown.
- A load cancelled before it begins gives back its place in the minute and the
  hour.

### Sessions and the handoff

- A named account stays reserved until the closing session has saved it, so a
  session opened meanwhile cannot write old cookies over the new ones.
- The live view tells the person how the handoff ended once the last check of
  the page is done. Until then it says "Handing back…". It could say that a
  handoff had succeeded when the agent was told it had failed.
- A poll on a handoff whose link is replaced answers for the new link.
- A hand-back waits for the input in progress, and a note tells the agent when
  some was dropped.
- The VNC view tells the person when a click or another input was dropped
  because the page's fields could not be checked first.
- A plain 429 or 503 is never reserved for a handoff.
- An action that is stopped answers within `SESSION_ACTION_MAX_S`.
- A session whose browser is gone closes within seconds. It kept its place and
  its account until it was idle for `SESSION_IDLE_S`.
- A handoff that is cancelled while it starts no longer reserves the walled site.
- `GET /session` leaves a pending warning for the next action's reply.
- `GET /` on the session port answers in full when `API_KEYS` is set.

### The client

- A crawl's reply gives the pages it returned and the loads it spent. It called
  the first number pages loaded.
- `browser_close` with `force` ends the session that this client opened. It
  guessed by age, and could end another conversation's session.
- The client forgets a session that a 504 closed.
- It passes on the service's warning with a 429 and with an empty search.
- It no longer reports a refused action as a refused address.
- It waits for a scrape's `timeout` and 30 seconds more. It waited about five
  minutes on a service that had stopped answering.
- `browser_type_secret` types nothing when the session changed while 1Password
  was read, and skips an item's app addresses and any that do not parse.

### Setup and docs

- `setup_server.py` asks for the devices that open handoff links separately from
  the machines that agents run on.
- `compose.yaml` runs the published image, and the quick start is
  `docker compose up -d --wait`. It uses the same data volume as the earlier
  `docker run` command, which is now in `docs/configuration.md`.
- README, SECURITY.md, `docs/` and the client's README are rewritten to name the
  actor, the action and the consequence. CONTRIBUTING.md has the rules.
- The docs said that upstream's `firecrawl-mcp` does not work. It can search,
  scrape, map and crawl from its version 3.43.1, and the docs now say what fails.

## 0.3.1 - 2026-12-24

A person can clear a bot wall's checkbox challenge in the VNC view. An agent
whose scrape met a bot wall can hand that wall to a person without waiting out
the site's cooldown. A browser that stops loading pages can restart itself.

### The handoff

- Clicks reach a bot wall's challenge in the VNC view. Before, every click was
  dropped on a page that isolates itself, as some challenges do, because the
  service could not check the frame that holds the checkbox. The VNC view's
  browser now turns off cross-origin isolation, which put that frame out of
  reach. A page that asks for isolation can tell. The headless browser keeps
  it on, so the live view still drops clicks on such a page.
- A session that can ask for a handoff may load a cooling site once, so that a
  person can finish its wall. The site is then held for the session for
  `HANDOFF_GRACE_S`. A load with no wall ends the cooldown.
- A handoff asked for after `HANDOFF_GRACE_S` still holds the site. Before, the
  person got a blank tab in the VNC view, and the site refused their loads.
- A plain 429 or 503 starts the site's cooldown at once and offers no handoff.
  A person cannot get past a rate limit or a site that is down.
- The VNC view opens on a page with a frame the headless browser cannot read,
  after the agent has typed a secret or a person has typed in an earlier
  handoff. Before, it answered 409. The view checks every frame itself before
  it shows the page.
- The 409 `UNSWEPT` says when the page is a wall that a handoff can still
  clear. `navigate` leaves a page that cannot be checked.
- With `HANDOFF_TLS_CERT`, the handoff reply's `fingerprint` is null, since there
  is no authority of the service's own to trust.

### The service

- `RELAUNCH_STUCK`, off by default, restarts a browser that runs and loads
  nothing. When API loads of three sites in a row time out, the service has
  the browser load a page of its own. A browser that fails is restarted once
  nothing is using it. An exit that is down does not cause a restart.
- A scrape whose page is still blocked carries a `warning`. It says whether the
  page is a bot wall, how long the site is left alone, and whether a browser
  session can still load it.
- A `json` format whose schema has a `$ref` that points at nothing in it is a
  400 before the page loads. Before, it failed after the model's call.

### The client

- With `--token-file`, the session token's file is read at each call, so a
  changed token works at once.
- With the handoff on, the client tells the agent to start a page that needs a
  sign-in, or that may show a bot wall, in a browser session. It also says that
  a bot wall's challenge may need the VNC view.

### Releases and docs

- A release's image push gets up to five tries.
- The README's wait for a healthy service no longer gives up on the first try.
- The docs name the hosts Firefox contacts by itself, and the firecrawl-py
  calls that work.

## 0.3.0 - 2026-12-22

A person can take over an agent's browser session, finish a page the agent
cannot, such as a bot wall's challenge, and hand it back. Scrapes gain the
`json` and `summary` formats through a model the operator chooses. The API can
require a key. Each release publishes signed images for amd64 and arm64 to
GHCR.

### The handoff

- An agent whose token is in `HANDOFF_CALLERS` hands its session to a person
  with `POST /session/handoff`. The person opens a one-time link, finishes the
  page in their own browser and presses Hand back. `GET /session/handoff`
  long-polls the handoff's state. A session has three handoffs.
- `HANDOFF_PORT` turns the handoff on, with `HANDOFF_URL`, `HANDOFF_SOURCES`
  and `HANDOFF_CALLERS`. The port listens only while a handoff is live, over
  TLS 1.3. `HANDOFF_OPEN_S` (600), `HANDOFF_IDLE_S` (180) and `HANDOFF_TTL_S`
  (900) bound the link, the person's idle time and the whole handoff. A
  missing or conflicting setting stops the service at start and names it.
- Without `HANDOFF_TLS_CERT`, the service makes a certificate authority whose
  name constraints permit `HANDOFF_URL`'s host alone. Its key is never written
  to a file. Each device trusts it once, and `--handoff-cert` prints its
  fingerprint.
- The live view, `view: live`, streams the session's own tab and relays
  clicks, scrolling, keys and pastes. It draws the text cursor that headless
  Firefox leaves out.
- The VNC view, `view: vnc`, moves the session into a headed Camoufox with the
  same fingerprint, which the person drives through noVNC. It needs the `-vnc`
  image and `HANDOFF_VNC=on`. `HANDOFF_VNC_MAX` (1) caps how many run at once,
  and one starts only with 900 MB of memory free. Browser policies turn off
  developer tools, `about:config`, file dialogs and `file:` pages. At the end,
  the session is back in the headless browser on a blank tab, with a note
  naming the page the person finished on.
- The person's page shows the agent's reason and the site, a clock to the next
  limit and Hand back. Each way a handoff ends has its own card. Copy and cut
  go to the person's own clipboard. The page follows the device's light or
  dark setting.
- What the person types reaches the agent as `[secret]`: each field they typed
  into, every run of typing or paste of four characters or more, and password
  and one-time-code fields. A secret the agent typed with `type_secret` keeps a
  handoff from starting while it shows. One that comes into view during a
  handoff ends it as `failed`.
- A link holds 32 random bytes, kept only as their hash and spent by the
  first claim. The claim sets a cookie bound to the claiming address. Five
  refused claims in a minute from one address refuse any more from it.
- When a site walls a session of a `HANDOFF_CALLERS` token, the Pacer holds
  the site for that session for `HANDOFF_GRACE_S` (90 seconds), so the agent
  can ask a person. A handoff that leaves the page clear frees the site with
  no cooldown. From a cleared wall, only the wall vendor's cookies go into the
  site's jar.
- The refusals are 501 `HANDOFF_OFF`, 403 `HANDOFF_REFUSED`, 409
  `HANDOFF_LIVE`, 429 `HANDOFF_LIMIT`, 409 `SECRET_SHOWN`, 409 `VIEW_OFF` and
  409 `VIEW_REFUSED`. While a person holds the session, every action answers
  409 `HANDOFF_LIVE`.
- A handoff writes a `handoff` log line, and its outcome line carries
  `via=handoff`.

### The service

- `/v2/scrape` takes the `json` and `summary` formats, made by a model the
  operator runs or rents through an OpenAI-compatible API. `EXTRACT_URL` and
  `EXTRACT_MODEL` turn them on, and `EXTRACT_KEY_FILE` names a file holding
  the provider's key. `EXTRACT_MAX_CHARS` (100000) caps the page text sent,
  `EXTRACT_TIMEOUT_S` (60) bounds one call, and `EXTRACT_PER_MINUTE` (6) and
  `EXTRACT_PER_HOUR` (60) limit calls across the service.
- A `json` format takes a JSON Schema, a prompt or both. The model reads the
  page's markdown as an unattended caller gets it, inside a marker drawn at
  random for each call. Its reply must be JSON, match the schema and pass the
  page's injection rules. A request over a limit answers 429
  `EXTRACT_RATE_LIMITED` before its page loads. A failed call answers 502
  `EXTRACT_FAILED` or 504 `EXTRACT_TIMEOUT`. A page still behind a bot wall
  gets no call.
- `onlyMainContent` takes the main content from the page's `main`, its single
  `article`, a container named as the content, or the body, in that order. A
  candidate left too small once its chrome is stripped gives way to the next.
  Blocks named as page furniture, such as share bars, related stories and
  comment sections, are dropped, as are divs and lists made mostly of links.
  The names and thresholds come from Trafilatura 2.4.0.
- `includeTags` keeps the elements it names whatever they are, `nav`,
  `footer`, `aside`, `form` and `body` included. Before, such an element could
  come back empty.
- Markdown keeps the spaces and blank lines inside fenced code. A `<br>` is a
  backslash at the end of its line.
- A JSON, text, XML or feed response is decoded by the charset its
  `Content-Type` names. A latin-1 or ASCII name is read as windows-1252, as a
  browser reads it. Before, every such response was read as UTF-8.
- A PDF, text or JSON response over 10 MB is read from the browser. Before,
  each was a 500. XML over 10 MB is a 422 `FILE_UNREADABLE`.
- XML without a stylesheet renders without Firefox's pretty-printed tree, so a
  large sitemap no longer crashes its tab.
- Map takes `timeout`, up to 300000 ms, as the limit for the whole map. Its
  `warning` says when the start page gave no links because its load failed or
  its site answered with an error.
- A crawl's path patterns end at `CRAWL_MAX_S`. A crawl whose pattern worker
  fails keeps the pages it loaded and answers with a `warning`. Before, it
  answered 500.
- Map and crawl handle links off the event loop, so a page with very many
  links stalls no other request. Target checks resolve hosts at most 32 at
  once, and a nameserver that never answers holds up only its own check.
- A browser whose Playwright driver dies is relaunched at the next load or
  session. Before, loads failed until `RECYCLE_AFTER`.
- The identity:
  - WebGL is off for every identity. A Linux identity reads its canvas back
    the same on every read.
  - With `CAMOUFOX_IDENTITY` unset, the identity is `preset:macos` in a Mac's
    Docker VM and `preset:linux` elsewhere. The start log names the identity
    and why.
  - Presets are drawn only from those whose screen holds the browser's 1280
    by 806 window. A macOS preset's GPU fits the CPU. A stored preset that
    does not fit is drawn again, and the log says why.
  - On arm64, a Linux identity reports `Linux x86_64`, as Firefox on Linux
    does on any CPU.
- A click lands at a random point near the middle of its target, on a part
  nothing covers. `type` and `type_secret` hold each key for a time of its
  own.
- A site's jar keeps at most 256 KB of localStorage, dropping the largest
  items first. An account's jar keeps its localStorage whole.
- Browser sessions:
  - A call on a session that is already running one answers 409
    `SESSION_BUSY` and does nothing. Before, it waited and could act after
    its client had given up.
  - An action on a session whose browser died closes the session and answers
    410.
  - Every file picker is refused, and the next reply says the page asked for
    a file.
  - `press` handles copy, cut and paste on a clipboard of the session's own,
    up to 2000 characters of plain text. The page sees none of those keys.
    Nothing is copied from a password field or a page showing a typed secret.

### Security

- `API_KEYS` adds an optional key to the API, as space-separated
  `name:sha256` entries. Every request but `GET /` and `HEAD /` then needs
  `Authorization: Bearer <key>`, checked before the body is read. A missing or
  wrong key is a 401 `UNAUTHORIZED`. A malformed entry, a key or name given
  twice, or an empty `API_KEYS` stops the service at start. No error or log
  line holds a key or a hash.
- With `API_KEYS` set, `GET /` without a key answers `service`, `status`,
  `version`, `limits` and `search` alone.
- A refusal's log line writes its path still percent-encoded, without the
  query, at most 100 characters. Before, a decoded path let a caller write a
  log line of its own.
- The `html` format drops every `on*` attribute, and every `javascript:`,
  `data:` or `vbscript:` address, read as a browser reads the scheme. Before,
  `java<tab>script:` passed.
- A compressed text, JSON, XML or PDF response is measured unpacked before it
  is read, and refused unread past `FILE_MAX_BYTES`.
- Each session has its own clipboard. Before, every session shared the
  browser's, so one token's copy could be pasted in another token's session.
- Worker processes no longer write their libraries' logs to the service's
  log. Before, a PDF's own strings could appear there shaped as a service
  line.
- The egress rules let the service reach `EXTRACT_URL`'s address and port
  while it is set. The `json` and `summary` formats send page text to that
  model, a signed-in page's included.

### The MCP client

- `browser_handoff` and `browser_handoff_wait` are offered with
  `RYNOCRAWL_HANDOFF=on`. `browser_handoff` takes `reason`, `view` and
  `cancel`. `browser_handoff_wait` waits up to 120 seconds for the person.
  When the handoff completes, it shows the page as the service masked it,
  with the notes of the reply that ended it.
- `RYNOCRAWL_API_KEY_FILE` names a file holding the `/v2` key, sent as
  `Authorization: Bearer`. The file is read on every call, so a key replaced
  with `mv` needs no restart. No error quotes the file.
- When its stdin closes or it gets SIGTERM, the client closes its browser
  session, unless a person holds it.
- `browser_close` with `force` never ends a session that has had a handoff.
- A 409 `SESSION_BUSY` tells the model another call is running on the
  session. A failed action's error names the action once.
- The client is the whole `mcp/` directory. `server.py` loads the
  `rynocrawl_mcp/` package beside it, under `python3 -I` and under any file
  name. A `server.py` copied alone stops at start and names what is missing.
  `ALLOW` and `SELF_TEST` are set in `rynocrawl_mcp/settings.py`.

### Images and releases

- A `v*` tag publishes `ghcr.io/packetpalantir/rynocrawl:<version>`, an index
  of an amd64 image and an arm64 image, each built and tested on a runner of
  its own architecture. A tag that fails a check on either publishes nothing.
- The index and both images are signed keyless with cosign through Sigstore.
  Each carries SLSA build provenance, and each image an SPDX SBOM made by
  Syft. The README's `cosign verify` checks the release workflow's identity at
  the tag.
- The image builds natively on arm64, Apple Silicon included. The lock files
  hold Camoufox's build and every wheel for both architectures.
- `docker build --build-arg VNC=on` builds the `-vnc` variant for the VNC
  view. It adds TigerVNC's X server, noVNC 1.7.0 pinned by sha256, and the
  view's browser policies. Releases publish the default image alone.
- The README lists what the published image carries and under which
  licences.
- The quick start and the Compose example pin a release's image by digest and
  run it with a read-only root and tmpfs mounts for `/tmp` and the font
  caches.
- Releases build without Docker's layer cache, so each takes Debian's latest
  security fixes. The docs say to build from source with `--no-cache`.

### Documentation

- `docs/configuration.md` covers API keys, the `json` and `summary` formats,
  the handoff and its certificate, the identity on a Mac and on arm64, the
  jar's localStorage cap and a read-only root.
- `docs/browser-sessions.md` covers handing a session to a person, what the
  person sees, each view's keys and clipboard, and `SESSION_BUSY`.
- `docs/api.md` covers the new formats, how the main content is picked, text
  decoding, map's `timeout` and the 401.
- `SECURITY.md` puts a way past `API_KEYS` in scope, and lists the handoff's
  controls and their known limits.
- `docs/development.md` covers the release workflow, checking a release's
  image, and building and testing for arm64.

### Upgrading from 0.2.0

No setting is renamed or removed, and every new one is optional. One default
changes, `CAMOUFOX_IDENTITY` on a Mac. Some behaviour a 0.2.0 deployment relies
on changes too:

- Copy the client's whole `mcp/` directory. Edits to `ALLOW` or `SELF_TEST`
  move to `rynocrawl_mcp/settings.py`.
- On a Mac's Docker with `CAMOUFOX_IDENTITY` unset, the service presents a new
  macOS identity. Set `CAMOUFOX_IDENTITY=preset:linux` to keep the Linux one.
  Under Docker Desktop on an Intel Mac, set `preset:macos` for a Mac identity.
- A stored preset whose screen cannot hold the window, or a macOS preset whose
  GPU does not fit the CPU, is drawn again at first start. Sites see a new
  machine once.
- WebGL is off and a Linux identity's canvas reads back exactly, so a site
  that fingerprinted 0.2.0's browser sees a change.
- Map honours `timeout`.
- A second call on a busy session answers 409 and no longer waits.
- The main content, markdown and `html` output change as described above.
- Log parsers meet new `extract` and `handoff` lines, `via=handoff` on outcome
  lines, and refusal paths left percent-encoded.

## 0.2.0 - 2026-12-15

Two outside reviews of 0.1.1 found the defects this release fixes. Its three
changes to how a page loads (the request deadline, stopping a load when its
caller goes, and giving back a refused load's Pacer slot) ship together.

### The service

- `timeout` is the deadline of the whole request. The wait for a turn and a
  page slot, the load, `waitFor`, a screenshot, a PDF's read and the
  conversion all come out of it, and the answer arrives within `timeout`.
  Before, it bounded each navigation step, and a load could run to twice
  `timeout` and more. `waitFor` is cut to the time left.
- A caller that disconnects stops its request and its load. The outcome line
  says `result=cancelled`.
- A load refused because no page slot came free gives back its place in the
  minute and the hour, and its site's gap.
- `SEARXNG_URL` is optional. Without it, search answers 501
  `SEARCH_NOT_CONFIGURED` and `GET /` reports `"search": false`.
- `REFUSE_RESULTS_PAGES`, off by default, refuses search engines' results
  pages in the API (403 `RESULTS_PAGE_REFUSED`) and in sessions.
  `RESULTS_PAGES_EXTRA` adds pages to the list.
- A URL whose host the browser and Python read differently is a 400
  `URL_AMBIGUOUS`, and a session refuses it. Pacing, a cooldown and the jar
  are keyed on the host the browser loads.
- A crawl follows links on its start host's `www.` form, and loads a page
  once whatever form its links give. Map reads sitemaps whose namespace has a
  prefix.
- `LAUNCH_S` bounds the browser's launch. A browser that will not launch, or
  close within 10 seconds, is killed.
- Browser sessions:
  - A session's page loads count toward `RECYCLE_AFTER`.
  - An action stopped at its bound stops its tabs' loading. A navigation still
    waiting for its turn gives the turn back.
  - An open whose session closes while it starts answers 410.
  - A reply's injection scan grows with the snapshot's length, and stops with
    its action. Masking a typed secret's fields runs off the event loop.
  - Notes a page earns while a reply is built go in the next reply.
- The browser starts no DNS prefetch, predictor or speculative connection.

### Security

- `headers` takes `Cookie`, `User-Agent` and `Accept-Language` only. Any
  other, `Authorization` included, is a 400. Before, every other header went
  with every request the page made, to any site.
- A caller in `UNATTENDED_CALLERS` never gets `rawHtml`, and a session's
  screenshot action answers it 403 `SCREENSHOT_REFUSED`.
- Injection rules read a phrase split across lines: a `<br>`, two paragraphs,
  a PDF's wrapped line. Text at a font size of 2 px or less is removed. Text
  faded, scaled or clipped past reading counts as hidden.
- `type_secret` types only on one of the item's own hosts or its `www.` form.
- A browse session's `/cdn-cgi/challenge-platform/` POST goes only to the
  page's own site.
- Cookie jars and the stored identity are written 0600, in directories of
  0700, and existing ones are set so at start.
- A download is cancelled once it passes `FILE_MAX_BYTES`. A response with no
  `Content-Length` is refused unread when its bytes on the network pass it.
- No log line carries a URL's user name or password.
- CI builds the image on GitHub, runs every test under its entrypoint and
  egress rules, and scans it weekly for fixable advisories. Renovate opens a
  pull request for each new Camoufox browser build. Every image build takes
  Debian's security fixes.

### The MCP client

- It offers search only when the service has it.
- It masks a reply before trimming it, never ends a reply inside a
  `[secret]`, and masks overlapping secrets as one.
- It answers a malformed message with a JSON-RPC error and keeps serving. It
  never answers a notification.
- It follows no redirect, so the session token goes only to
  `RYNOCRAWL_SESSION_URL`.
- `browser_type_secret` refuses a concealed value under 4 characters.

### Documentation

- The README says what rynocrawl is: a browser for AI agents, with Firecrawl's
  API as one feature. It says who it is not for.
- SECURITY.md and the configuration guide say what the code does where they
  overstated it, and how to deny an internal network's global IPv6 prefix.

## 0.1.1 - 2026-12-14

### The service

- Every refused API request writes a warning line: the method, the path, the
  caller's address, the status, the code and the message. Before, a refusal
  from a handler, such as `SCREENSHOT_REFUSED` or a 400 from validation, wrote
  none. A 400's line names each problem's field and code, and never what the
  caller sent. One caller's repeats of one refusal write one line a minute.
- The session port logs each 401 and 403 the same way: a missing or unknown
  token, an address outside `SESSION_SOURCES`, and a `browse` token asked to
  type a secret.

## 0.1.0 - 2026-12-14

The first tagged release.

### The service

- A Firecrawl-compatible `/v2` API: scrape, search through SearXNG, map, and a
  small synchronous crawl, with Firecrawl's field names and replies.
- Scrape takes Firecrawl's `screenshot` format, as a name or as an object with
  `fullPage`, `quality` and `viewport`. The image comes back in
  `data.screenshot` as a JPEG `data:` URL. A viewport larger than the browser
  identity's screen is shrunk to the screen, and a full page is cut at
  `SCREENSHOT_MAX_HEIGHT`. The reply's `warning` says when either happens.
- Pages load in Camoufox, a Firefox build that presents one fingerprint copied
  from a real computer. Cookies are kept for each site.
- The Pacer holds loads to one person's reading pace, per site and overall,
  with limits per minute and per hour.
- Browser sessions run on `SESSION_PORT` over TLS with a pinned key. Each
  caller has its own token. A session can type a secret from its caller's
  vault, and only into the site the item names.
- The service reports its version on `GET /` and in its start line.

### Security

- A gate refuses what a web page would send: a `Host` that is neither an
  address nor a name in `API_HOSTS`, an `Origin` header, or a POST that is not
  JSON.
- Every load goes through a Guard of its own, which refuses private and denied
  addresses. Egress rules in the container refuse the same addresses for a
  connection that never went through the Guard. `DENY_ADDRS_FILE` adds
  addresses to deny.
- A load stops at a hard limit, a crawl at `CRAWL_MAX_S` and a map at
  `MAP_MAX_S`. `GET /` reports the limits a client needs to know how long to
  wait.
- PDFs, page conversion and a crawl's path patterns run in worker processes,
  which are killed past their limits.
- Prompt-injection screening flags phrases aimed at an AI reader in the text,
  hidden text, links, attributes and metadata. For callers in
  `UNATTENDED_CALLERS`, it also cuts them. Those callers are refused a
  screenshot, since an image cannot be screened.

### The MCP client

- `mcp/server.py` connects Claude Code and other MCP clients to the API and to
  browser sessions. It reports the same version as the service.
- Its `scrape` returns a screenshot of the browser's window as an image block.
- It takes its waits from the limits on the service's `GET /`.
