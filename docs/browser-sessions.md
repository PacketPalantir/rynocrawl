# Browser sessions

A browser session gives an agent its own tab on the server, where it can
click, type and scroll. Sessions handle what a single page load cannot, such
as cookie banners, logins and forms.

Sessions run on a separate port over TLS. The service generates a self-signed
certificate on first start and keeps it in `/data`. Clients verify the
certificate by its pin, and each agent authenticates with its own token.

## Enabling sessions

1. Generate a token and its SHA-256 hash for each agent:

   ```bash
   token="$(openssl rand -hex 32)"
   printf %s "$token" | sha256sum | cut -c1-64
   ```

   The agent keeps the token. rynocrawl needs only the hash.
2. Add each agent to `SESSION_CALLERS` as `name:mode:hash`. An agent in `act`
   mode can submit forms and type passwords. An agent in `browse` mode can
   only read pages.
3. Set `SESSION_SOURCES` to the networks your agents connect from, as the
   container sees them. An agent on the Docker host that connects through a
   published port arrives from the bridge's gateway, such as `172.17.0.1`.
   [Configuration](configuration.md#api) says more, and a refused connection's
   403 names the address the service saw.
4. Set `SESSION_PORT` (3010 in these examples) and publish that port.
5. Read the certificate's pin from inside the container and give it to each
   agent:

   ```bash
   docker exec -u 10001 rynocrawl python -I /app/service.py --tls-pin
   ```

   Do not fetch the pin over the network, because that would trust whatever
   answered.

The other session settings are listed in
[Configuration](configuration.md#browser-sessions).

## The session API

Every request carries `Authorization: Bearer <token>` and comes from an
address in `SESSION_SOURCES`. A request from another address answers 403, and
a missing or unknown token answers 401.

Each 401 and 403 writes a warning line to the service's log, such as
`session API refused POST /session/open from 192.0.2.10: 401: unknown token`.
The line never carries the token. Its path stays percent-encoded, as the
request sent it. An address that repeats a refusal writes one line a minute,
and the next line counts the repeats.

| Request | Body | Answer |
|---|---|---|
| `POST /session/open` | `url` and `account`, both optional | The new session's state, with its `id` |
| `POST /session/<action>` | `id`, and the action's own fields | The session's state after the action |
| `POST /session/close` | `id` | `closed`, the id, and `saved`, whether the account's cookies were kept |
| `GET /session` | none | The token's one open session, with `id`, `age` and `idle` |
| `GET /sessions` | none | `sessions`, a list of `age` and `idle` for each, and `max` |
| `POST /session/handoff` | `id`, `view` and `reason`, or `id` and `cancel` | The handoff's `link` and state |
| `GET /session/handoff` | none; `id` and `wait` in the query | The handoff's state |

The actions are `navigate`, `back`, `snapshot`, `click`, `type`, `press`,
`select`, `scroll`, `wait`, `tabs`, `screenshot` and `type_secret`. Ages and
idle times are in seconds.

The two handoff requests are for a token named in `HANDOFF_CALLERS`.
[Handing a session to a person](#handing-a-session-to-a-person) describes
them.

The open reply, `GET /session`, `GET /sessions`, and the 409s from
`POST /session/open` and `GET /session` carry `limits`. These are the session
limits this service runs with, so a client can quote them:

| Field | Setting |
|---|---|
| `idleS` | `SESSION_IDLE_S`, seconds idle before a session closes |
| `maxS` | `SESSION_MAX_S`, the longest a session lasts |
| `perToken` | `SESSION_MAX_PER_CALLER`, sessions one token may have open |
| `actionS` | `SESSION_ACTION_MAX_S`, the longest any action or open takes |
| `maxTabs` | `SESSION_MAX_TABS`, the most tabs in one session |

`open` and `navigate` refuse with 400 a URL the API would refuse, such as a
single-label host like `localhost` or a host with a percent escape. One site
has one cookie jar, turn and cooldown however its host is written: percent
escapes, Unicode and punycode name the same site. A URL whose host the browser
and Python read differently, such as `http://a.example\@b.example/`, is
refused with a `refused:` note, and nothing loads.

A reply's snapshot is at most 2,000,000 characters. A longer one is cut at a
line end, with a note that gives both lengths. A reply carries at most 40
notes, then one that counts the rest. A request a page makes to a refused
address is noted, and the action still waits for its own navigation.

With `REFUSE_RESULTS_PAGES` on, a session loads no search engine's results
page in a tab. The navigate action, an open's URL, and a link, form or script
on the page are all refused. The tab stays where it was, and the reply carries
a `refused:` note that names the rule the URL matched. A site's own redirect
to a results page loads.
[Configuration](configuration.md#search-engines-results-pages) lists the
pages.

## Several sessions per token

A token may have `SESSION_MAX_PER_CALLER` sessions open at once, 3 by default.
Each session is driven by its own id, and each client keeps the id of the
session it opened. A client that loses its id waits for the session to idle
out after `SESSION_IDLE_S`.

- An action on an id that the token does not hold answers 404, in the same
  words as an id that never existed.
- An action on a session whose browser died answers 410: "the browser
  restarted and the session went with it; open another". The session is
  closed, and its id answers 404 from then on.
- `POST /session/open` answers 409 when the token is at its limit. The answer
  carries `sessions`, the age and idle time of each open session, and no ids.
- `POST /session/open` also answers 409 when the same `account` is already
  open in one of the token's sessions, since two would overwrite each other's
  cookies.
- `GET /session` answers 404 when the token has no session open. With several
  open, it answers 409, "N sessions are open; each client closes its own".
- `GET /sessions` lists the token's sessions without their ids.

Log lines name a session as `<caller>/<id>`.

## Time limits

No action and no open takes longer than `SESSION_ACTION_MAX_S`, 140 seconds by
default, from request to answer. A client should wait a little longer than
that for each call.

- Each action is stopped at a bound summed from its own steps.
- An action stopped at its bound answers 504. The session stays open if its
  page still answers, and is closed if not. Its tabs stop loading before the
  session takes another action, so a navigation the action started is given
  up. The page stays where it was. A navigation still waiting for its turn at
  the Pacer is never sent, and spends nothing: no place in the minute or the
  hour, and no gap for its site.
- An open that does not finish in time answers 504, and the session is closed.
- An open whose session is closed before its browser context is ready, as one
  is at `SESSION_MAX_S`, answers 410: "the session was closed while it
  opened; open another".
- A client that disconnects does not stop its action, which runs to its own
  bound.
- A session runs one action at a time. An action sent while another call on
  the same session is running answers 409 `SESSION_BUSY` at once, and does
  nothing. A client that retries after a dropped connection gets it until the
  first action ends. `POST /session/handoff` waits for the action in hand to
  end.
- Each main-frame navigation waits its turn at the Pacer for up to
  `SESSION_QUEUE_MS`. A navigation the Pacer refuses is stopped, with a
  `refused:` note in the reply and an outcome line in the log.

`type_secret` types at a person's pace and never pastes. It refuses a value
longer than can be typed within `SESSION_ACTION_MAX_S`, which is 333
characters at the default. The refusal is a 400 that names the limit, and
nothing is typed. `type` types up to 200 characters at a person's pace, and
pastes longer text, up to 2000 characters. With a lower
`SESSION_ACTION_MAX_S`, `type` also refuses text under 200 characters that it
cannot type in time.

## How a click and a key reach the page

A click lands near the middle of its target, at a point of its own each time.
The point is one the target shows: where something is laid over part of the
target, such as a badge or a banner, the click goes to a part left clear. A
link that wraps is clicked on its first line. The browser draws the cursor's
way to the point. A target inside a frame gets Playwright's click at its
centre, since a frame may be scaled in its page. So does a target that shows
nothing of its own yet, and that click waits for it and fails in its own words.

`type` and `type_secret` press one key at a time:

- Each key is held for a time of its own, mostly 35 to 75 ms.
- The next key follows after a gap of its own, longer after a space or a mark,
  with a pause now and then. A key takes about 95 ms on average.
- A capital or a shifted mark comes with its Shift.
- A character with no key on the keyboard, such as é, goes in as text.

## Copy and paste

Each session has a clipboard of its own, kept by the service in memory. Every
session is a context in one browser process, and the browser's clipboard
belongs to the process. A copy in one token's session would otherwise be there
for another token's paste.

`press` does these itself, and the browser never sees the keys:

| Keys | What the service does |
|---|---|
| `Control+c`, `Control+Insert` | Keeps the text selected where the focus is |
| `Control+x`, `Shift+Delete` | Keeps it, then deletes it from a field that can be edited |
| `Control+v`, `Control+Shift+v`, `Shift+Insert` | Types the session's own text where the focus is |

`Meta` works as `Control` does. `Control+a` and `Control+z` are still the
browser's own keys. A person at a handoff copies and pastes as
[their view](#the-keys-and-the-clipboard-in-each-view) says.

- Plain text only, up to 2000 characters. A longer selection is not copied.
- An empty clipboard pastes nothing. A copy with nothing selected leaves the
  clipboard as it was.
- The text goes when the session closes. It is never written to disk and never
  sent in a reply. The reply's note gives a count of characters.
- A handoff empties the clipboard when it starts and when it ends, however it
  ends. The agent and the person pass no text to each other through it.
- The page sees no `copy`, `cut` or `paste` event. A page that handles those
  itself, such as an editor that fills the clipboard in its own `copy`
  handler, does nothing.
- Nothing is copied from a password field. Nothing is copied from a page that
  shows a secret typed in the session. A screenshot is refused by the same
  rule. A paste of text that holds such a secret is refused and the clipboard
  is emptied.
- A page's own copy button still writes the browser's clipboard. No session's
  paste reads it, the session's own included. A page's own paste button
  (`navigator.clipboard.readText()`) does not see what `press` copied.

## Secrets

An `act` caller can type a secret from its vault with `type_secret`. The
caller sends the value, its `kind`, and the hosts of the vault item's
websites. The service types the value only into an https page and frame on one
of those hosts, or that host with `www.` added or taken away, and only into a
field its kind fits:

| `kind` | Vault field | Typed into |
|---|---|---|
| `password` | a password, or any concealed field | an `input type=password` |
| `code` | a one-time code, 4 to 10 digits | a text, tel, number or password input |
| `text` | anything else, a username included | a text-like input |

A textarea takes only a value sent with `"concealed": false`. A concealed
value with no `kind` is taken as a `password`. A field that does not fit is a
400 that names the rule, and nothing is typed.

A page on a subdomain of an item's host is refused with a 403 that names the
host, and nothing is typed. A subdomain can be another login, or someone
else's pages. When it is the same login, add that host to the item's websites.

- Every reply for the rest of the session shows the value as `[secret]`,
  unless the caller sent it with `"concealed": false`. That covers the URL,
  the title, the notes, the snapshot, the tab list and errors.
- The value is masked in each of these spellings: as typed, in each URL and
  form encoding Firefox uses and the ones a page's script is likely to write,
  percent-encoded in upper or lower case, and with the snapshot's JSON and
  YAML escapes. A page that writes it any other way, such as base64, shows it.
- A dialog's text and an action's error are masked before they are shortened,
  so a cut never leaves part of a secret.
- The field a concealed value was typed into shows as `[secret]` in every
  snapshot while its page is open, whatever the page did to the value: spaces
  added, case changed, or cut short by a length limit.

A screenshot is refused with 409 while a typed secret can be seen on the
page, and while a field a concealed value went into holds anything and is not
a password field. The service looks at the text of every frame, at the value of every
field but a password field, inside open shadow roots, and at the aria
snapshot. A secret in the aria snapshot anywhere but as a password field's
value counts as shown. A closed shadow root cannot be read from the page, so a
secret shown only inside one is not seen.

## Prompt injection

Each reply's snapshot, title, URL and notes are scanned with the rules that
screen a scraped page, and so are the titles and addresses in a tab list. A
phrase split across snapshot lines is found too. A reply that trips a rule
carries `injection`, which names the rules under `snapshot`, `title`, `url`
and `notes`, and a note that says so.

A snapshot of 2,000,000 characters is scanned in about 2 seconds, and one
built to be slow in about 20. A scan stops with its action when the action is
stopped at its bound.

For a caller in `UNATTENDED_CALLERS`, the text that tripped is cut, and
`injection.cut` counts the cuts. A snapshot line keeps its indent, role and
ref, and loses its text. A title, URL or note becomes a marker.

Such a caller's `screenshot` action answers 403 `SCREENSHOT_REFUSED`, since an
image cannot be screened. The session stays open, and the snapshot carries the
page's text.

## Browse mode

A `browse` session refuses every request but GET, HEAD and OPTIONS, including
requests from the page's own scripts. The one exception is a bot wall's
challenge answer: a request to a host that serves challenges, or to a
challenge's path on the registrable domain of the page that sends it.
`CHALLENGE_POSTS` in `service/rynocrawl/session.py` lists both.

The rule reads each request as the page sent it. A site that answers its own
challenge POST with a 307 or 308 sends the browser on, with the same POST, to
the address it names, on any site, and the session does not see it.

A WebSocket's frames are not requests, and this rule does not reach them. A
browse session's page can open a WebSocket and send frames to any host the
Guard allows. Playwright's `route_web_socket` would close that gap, but it has
no effect under Camoufox.

Every connection a session's page makes goes through the Guard, which refuses
private and denied addresses. WebRTC sends no UDP around the Guard, and the
container's egress rules refuse it as well.

## Handing a session to a person

An agent whose token is named in `HANDOFF_CALLERS` can ask for a handoff. The
service answers with a link. A person opens it and finishes, in their own
browser, a page the agent cannot, such as a bot wall's challenge. Three
settings decide who that person can be.

- `HANDOFF_SOURCES` names the devices people open a link on, and nothing
  else. Leave every agent's address out of it. The agent holds the link, so
  an agent inside `HANDOFF_SOURCES` can open it. The service stops at start
  when `HANDOFF_SOURCES` and `UNATTENDED_CALLERS` overlap.
- An agent on the same machine as its person shares that machine's address.
  Its claim is accepted only when it is attended and its token acts. A
  browse token's link, and an unattended caller's, must be opened from
  another address.
- A view opened from the address that asked for it shows no more of what a
  person typed in the session's earlier handoffs than the agent's own
  screenshot would. When the page shows it, the handoff ends as `failed`,
  the same user name typed again included. [SECURITY.md](../SECURITY.md)
  gives the rule.
- With `HANDOFF_TLS=off` a TLS proxy stands in front of the port, and
  `HANDOFF_SOURCES` names the proxy. The proxy must admit only people's
  devices, since the service sees its address on every request.
  `HANDOFF_BROWSE_POSTS=on` is refused with it.

### Asking for a handoff

`POST /session/handoff` with the session's `id` makes a link. The person opens
it, finishes the page, and hands the session back. The body's other fields:

| Field | Value |
|---|---|
| `view` | `live`, the default, or `vnc` |
| `reason` | One line of up to 500 characters, shown to the person above the page |
| `cancel` | `true` ends the session's handoff, and takes nothing else |

The reply carries the `link`, which no other reply repeats, and the
handoff's state. It carries a `fingerprint` too: when the service made the
port's certificate, the fingerprint of the certificate authority each device
trusts. With `HANDOFF_TLS_CERT` or `HANDOFF_TLS=off` it is `null`.
[Configuration](configuration.md#the-ports-certificate) says how a
device trusts the authority. `GET /session/handoff?id=<id>&wait=<seconds>` reads the
state. With `wait`, from 0 to 50, it answers as soon as the state changes, or
when the time is up.

| State | Meaning |
|---|---|
| `pending` | The link has not been opened |
| `open` | A person holds the session |
| `completed` | The person handed the session back |
| `abandoned` | The person sent nothing for `HANDOFF_IDLE_S`, or left the page while the view opened |
| `expired` | Nobody opened the link in `HANDOFF_OPEN_S`, or `HANDOFF_TTL_S` passed |
| `cancelled` | The agent cancelled it, or asked for a new link |
| `failed` | The session, the view or the closing check of the page's fields failed |

A `failed` state carries `error`, which says why. A live handoff's state carries `expiresS`, the seconds until the limit that
ends it next, and `endsS`, the seconds until `HANDOFF_TTL_S` ends it. An ended
one carries `heldS`, how long the person held it, and the session's state. A
`completed` one carries the page's snapshot too. Every state carries `left`,
the handoffs the session has left. A session has three.

While a handoff is live, every action on the session answers 409
`HANDOFF_LIVE`. A new request while the link is still `pending` replaces it.
The other refusals:

| Status | Code | When |
|---|---|---|
| 501 | `HANDOFF_OFF` | The service has no `HANDOFF_PORT` |
| 403 | `HANDOFF_REFUSED` | The token is not in `HANDOFF_CALLERS` |
| 409 | `HANDOFF_LIVE` | A person has the session's handoff open |
| 429 | `HANDOFF_LIMIT` | The session has had its three handoffs |
| 409 | `SECRET_SHOWN` | A secret typed in the session shows on the page, or for `vnc` in a tab's address or title |
| 409 | `VIEW_OFF` | `view` is `vnc`, and `HANDOFF_VNC` is off |
| 409 | `VIEW_REFUSED` | The VNC view is full, or the container is short of memory |

The live view streams the tab to the person's browser and relays their
clicks, keys and scrolling. The VNC view moves the session into a browser on
an X server of its own for the length of the handoff, and the person drives
it with their own pointer. It loads the page once on the way in. It is in
the `-vnc` image alone.
[Configuration](configuration.md#the--vnc-image) says how to build it.

### What the person sees

The link opens on the agent's reason and the site's name. While the view
starts, its steps show how long it has taken. The live view usually takes a
few seconds, and the VNC view about 25.

Once the page shows, the header holds:

- the page's scheme and host, read from the tab's own address, in red when
  it is not https
- a clock to the limit that ends the handoff next: `HANDOFF_IDLE_S` from the
  person's last input, or `HANDOFF_TTL_S` from the link
- Hand back

Under 30 seconds the clock turns amber, and a line asks whether the person
is still there. When the handoff ends, the page says how it ended. Once the
view shows, a reload brings it back. The page follows the device's light or
dark setting.

### The keys and the clipboard in each view

On a Mac, Command works as Control in both views.

| | Live view | VNC view |
|---|---|---|
| `Control+c`, `Control+x` | To the person's own clipboard | To the session's own clipboard |
| `Control+v` | From the person's own clipboard | From the session's own clipboard |
| Text cursor | Drawn by the person's page | The browser's own |

The live view's copy and cut are refused as the agent's are: nothing from a
password field, and nothing while a secret the agent typed, or a value read
from a password or code field, shows on the page. What the person typed
is no bar. In a view opened from the address that asked for it, what a
person typed bars the copy too, as it bars the agent's. The note that says
what happened carries none of the text.

In the VNC view, the person's own clipboard and the session's are kept
apart both ways. A copy in the page pastes in the page.

Headless Firefox draws no text cursor in the live view's frames. The service
reads where the focused field's cursor is after each input and twice a second,
and the person's page draws it over the frame. A field the page focuses on its
own shows the cursor too. In a field with its own alignment or letter spacing
it can sit a little off.

### What the person types

What the person types comes back to the agent as `[secret]`. That covers
passwords and one-time codes by their fields, and every run of typing or
paste of four characters or more in either view. A handoff whose closing
check of the page's fields fails ends as `failed`, and each action on the
session answers 409 `UNSWEPT` until a check succeeds. While a handoff is
live, `GET /session` returns the session's id, its ages and the handoff's
state.

The same check runs before each click, Enter and space a person sends. When
it cannot read a frame of the page, that input is dropped. A page that asks
the browser to isolate it (`Cross-Origin-Opener-Policy: same-origin` with
`Cross-Origin-Embedder-Policy`) puts another site's frame where the service
cannot read it. Some bot walls' challenges are such pages. The VNC view's browser
turns that isolation off, so a person can click and type there. The live view
shows the session's own browser, which keeps it on: use `view: vnc` for such a
page. A page that asks for isolation can tell that the VNC view's browser did
not give it, and one that needs `SharedArrayBuffer` does not work there. A
live-view handoff that ends on such a page, with another site's frame still on
it, ends as `failed`.

After a session's first handoff, the check also runs before each reply to the
agent. A navigation to such a page then answers 409 `UNSWEPT`. When the page is
a wall the service holds for the session, the error says so, and a handoff with
`view: vnc` can still be asked for. `navigate` runs on a page that cannot be
checked, so the session can leave it.

The field a person types into stays masked as a whole, whatever the agent
later does to its value. The person can still copy and paste what they typed
in either view, and what they paste is masked too.

Typed text is masked everywhere in what the agent reads. A screenshot, and
the agent's own copy, are refused only while that text sits in clear in a
form field. A results page that repeats a search in its own text can be
photographed. A password or a one-time code blocks a screenshot wherever it
shows.

## Clients

The [MCP client](../mcp/README.md) offers a `browser_*` tool for each action
and can run as a browser-only client for another agent.
