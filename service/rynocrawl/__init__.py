"""rynocrawl: a self-hosted browser service with a Firecrawl-compatible API.

It drives Camoufox, a Firefox build that presents one consistent fingerprint,
and serves two ports: the API on API_PORT and browser sessions on
SESSION_PORT. With neither set it exits, naming both. It runs until SIGTERM or
SIGINT. The API, the sessions and the health check share one event loop, and
a watchdog exits the process when that loop has not run for WATCHDOG_S, so a
restart policy starts it again.

The image's entrypoint loads egress rules into the container's network
namespace, then runs the service as uid 10001 with no capabilities. The rules
refuse what the Guard refuses, for a connection that never went through the
Guard. The service checks that they are loaded before it listens, unless
EGRESS_RULES=off (egress.py).

The API runs on API_PORT when it is set. It is a Firecrawl-compatible version
of the /v2 endpoints that agents use to read the web: scrape, search, map and
a small synchronous crawl. Field names and replies match Firecrawl's, so a
caller written for Firecrawl needs no changes.
  - The gate refuses what a web page sends and a program does not, before the
    body is read: a Host that is neither an IP literal nor a name in
    API_HOSTS, any Origin header, and a POST that is not application/json
    (gate.py). With API_KEYS set, it refuses first any request but GET / that
    brings no key in API_KEYS as Authorization: Bearer.
  - Every load passes through a Guard of its own, so only public pages load.
  - A PDF is read from the response's own bytes, in the same load, by a worker
    process that is killed past PDF_MAX_S. A crawl's includePaths and
    excludePaths run in a worker process too (worker.py).
  - A load becomes a document in a worker process as well, killed past
    CONVERT_MAX_S. A page nested deep enough to take that long is a 422. The
    PDF's read and the conversion, with the wait for a worker, end at the
    request's deadline too, and one cut short there is a 504.
  - Markdown is generated here from the rendered page. Text no reader can see
    is dropped. Hidden text a reader could open is kept, unless it trips an
    injection rule (visible.py, conversion.py).
  - Search goes to the SearXNG instance at SEARXNG_URL. A 429 from SearXNG's
    limiter is passed on to the caller. Without SEARXNG_URL, search answers
    501 SEARCH_NOT_CONFIGURED after the body's checks, and GET / says
    "search": false. Scrape, map, crawl and sessions never use SearXNG.
  - A scrape's json and summary formats go to the OpenAI-compatible model at
    EXTRACT_URL. Without it, either is a 400 that names it. The model is
    given the page's markdown as an unattended caller gets it, in a block
    whose marker is drawn per call. It has no tools. Its reply must match the
    schema. Its strings and keys are scanned as a page's are. The calls are
    counted before the page loads (extract.py, replies.py).

How a load behaves:
  - A User-Agent in the request headers is ignored, because overriding it would
    contradict the fingerprint.
  - metadata.statusCode is the status of the last main-frame document. Bot walls
    such as DataDome answer 403 with a challenge, solve it in JavaScript and
    then navigate to the real page, so the first status would report a block
    for a page that loaded.
  - While the page still looks like a challenge, the service waits up to
    CHALLENGE_WAIT_MS for it to clear.
  - A site the browser cannot reach at all (a timeout, a reset or a refused
    connection) is a 504 or 502 in the document's metadata.
  - A scrape's timeout is the deadline of the whole request: the wait for a
    turn and a page slot, the load, waitFor, a screenshot, a PDF's read and
    the conversion all come out of it. The work stops reply_margin() short of
    it, so the answer is with the caller within its timeout. A load is stopped
    at the deadline whatever its page does (loading.hard_limit), and a stopped
    load is a 504. A caller that disconnects stops its load too.
  - One connection may bring LOAD_MAX_BYTES from a site, a page PAGE_MAX_BYTES
    of HTML, and a file FILE_MAX_BYTES. Past those the load is a 422.
  - Rate limits apply, because every page load leaves from one address and a
    ban there affects everyone behind it:
      - A site is its registrable domain by the public suffix list (psl.py),
        and each site loads one page at a time.
      - Loads of the same site are separated by a random wait between
        SITE_GAP_MIN_MS and SITE_GAP_MAX_MS, drawn fresh each time, since a
        fixed interval is a machine's signature.
      - Across all sites, at most GLOBAL_PER_MINUTE loads a minute and
        GLOBAL_PER_HOUR an hour are allowed. 0 turns either limit off.
      - A site whose page still reads as blocked after the challenge wait is
        left alone for BLOCK_COOLDOWN_S. A blocked robots.txt or sitemap
        starts no cooldown.
      - A load during a cooldown, or one whose turn is further off than
        MAX_QUEUE_MS or its request's deadline, is refused without loading
        anything. A scrape reports
        it as a 429 in its metadata. Map and a crawl answer 429 when their
        first load is refused.
  - Each page load by the API or a session writes an outcome line, so a log
    store can count what the walls and the limits do by site:
      outcome site=<registrable domain> result=<word> wall=<vendor[+vendor]|->
              status=<n|-> via=<api|session> caller=<name> ms=<n>
    result is passed, cleared (a challenge that cleared within the wait),
    walled (one that did not), timeout or error for a load, cancelled for one
    whose caller disconnected, and gap, minute, hour, busy or cooling for a
    load the Pacer refused. wall is a guess based
    on the headers, cookie names and frames the page carries (WALL_SIGNS). The
    line contains no path, query or page text.

It behaves like one returning visitor:
  - One identity. CAMOUFOX_IDENTITY "preset:<os>" selects a fingerprint
    captured from a real device and keeps it in DATA_DIR, so every launch and
    restart presents the same machine. "synthetic:<os>" generates a new one at
    each launch. Unset, it is preset:linux, which matches the image's own
    network stack, or preset:macos on a Mac's Docker VM, whose connections
    leave from macOS (browser.chosen_identity).
  - Per-site cookies, kept in DATA_DIR, so a site sees a returning visitor
    along with any trust its bot wall granted last time. A request that brings
    its own Cookie header gets no jar. A site that blocks the service has its
    jar discarded. At start, a jar named for a public suffix, which held
    several sites' cookies, is deleted. A jar keeps up to JAR_STORAGE_MAX of
    the site's localStorage, its largest items dropped first.
  - Input. After a page loads, the mouse moves, the page scrolls and the
    visitor lingers, each by a random amount. A page that sees no input at all
    is one of the clearest signs of automation.

Sessions run on SESSION_PORT when it is set. They serve agents that click,
type and scroll: a caller opens a session, acts on it step by step and closes
it.
  - SESSION_CALLERS lists each caller's token by its sha256, with a mode. An
    act caller may submit forms, while a browse caller only reads.
  - A token may hold SESSION_MAX_PER_CALLER sessions, each driven by its own
    id. An id another token holds answers as an unknown one.
  - A browse session refuses every request other than GET, HEAD and OPTIONS,
    including requests from the page's own scripts. The one exception is a bot
    wall's challenge answer (CHALLENGE_POSTS). A WebSocket's frames are not
    requests, and the rule does not reach them.
  - Each session is its own context in the same browser. It shares the
    identity but never uses a scrape page.
  - A session starts from the site's cookie jar and never writes back to it.
  - Every main-frame navigation, including a click that navigates, waits its
    turn in the Pacer, for at most SESSION_QUEUE_MS.
  - No action and no open takes longer than SESSION_ACTION_MAX_S from request
    to answer. An action stopped at its bound answers 504, and the session is
    closed if its page has stopped answering.
  - Each reply's snapshot, title, URL and notes are scanned for prompt
    injection, and cut for a caller in UNATTENDED_CALLERS (session_scan.py).
  - All session traffic passes through the Guard, a SOCKS5 proxy in this
    process that refuses private and denied addresses.

The session port uses TLS 1.3 with a self-signed key, created on first start
and kept on the volume. Clients pin the key, and --tls-pin prints the pin, so
no certificate authority or host name is involved.

An act caller can type a secret read from its vault (type_secret). The value
goes only into an https page and frame on one of the item's hosts, typed at a
person's pace and never pasted. A password, or any field the vault conceals,
goes only into a password field, and a one-time code only into a text, number
or password field, so a comment box on the item's own site gets neither. Every
reply after that masks the value in each spelling session_mask.secret_forms
makes of it: as typed, URL and form encoded, and JSON and YAML escaped. It also
masks the field it was typed into, whatever the page makes of its value.
Screenshots are refused while it is visible on the page, and while such a
field holds anything without showing dots. A closed shadow root cannot be
read, so the check does not see a secret shown only inside one.
"""

# The release this tree is: tagged v<version> on the commit that sets it, and
# reported on GET / and in the start line. The MCP client's VERSION is the same
# number, and its tests fail when the two differ.
__version__ = "0.3.0"
