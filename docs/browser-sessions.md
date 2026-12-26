# Browser sessions

A browser session gives an agent its own tab on the server, where it can
click, type and scroll. Sessions handle what a single page load cannot, such
as cookie banners, logins and forms.

Sessions run on a separate port over TLS. The service generates a self-signed
certificate on first start and keeps it in `/data`. Clients verify the
certificate by its pin, and each agent authenticates with its own token.

## Enabling sessions

`python3 -I setup_server.py`, run from the checkout, enables sessions, the
handoff and the API on the session port for one token in `act` mode, on a service
that [`compose.yaml`](../compose.yaml) runs. The
[README](../README.md#connect-your-agent) describes it. To enable sessions by
hand:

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
| `POST /session/open` | `url`, `account` and `opening`, all optional | The new session's state, with its `id` |
| `POST /session/<action>` | `id`, and the action's own fields | The session's state after the action |
| `POST /session/close` | `id`, or the `opening` the session was opened with | `closed`, the id, and `saved`, whether the account's cookies were kept |
| `GET /session` | none | The token's one open session, with `id`, `age` and `idle` |
| `GET /sessions` | none | `sessions`, a list of `age` and `idle` for each, and `max` |
| `POST /session/handoff` | `id`, `view` and `reason`, or `id` and `cancel` | The handoff's `link` and state |
| `GET /session/handoff` | none; `id` and `wait` in the query | The handoff's state |
| `GET /session/handoff/authority` | none | `certificate`, the PEM certificate a device must trust to open a handoff link, and its `fingerprint`. Both are `null` when the deployment has its own |
| `POST /v2/...` and `GET /` | as the [API](api.md) takes it | The API's answer |

The actions are `navigate`, `back`, `snapshot`, `click`, `type`, `press`,
`select`, `scroll`, `wait`, `tabs`, `screenshot` and `type_secret`. Ages and
idle times are in seconds.

The handoff requests are for a token named in `HANDOFF_CALLERS`.
[Handing a session to a person](#handing-a-session-to-a-person) describes
them.

`/v2` and `GET /` are for a token named in `API_CALLERS`, in either mode. Any other
token gets a 403 with the code `API_REFUSED`. They answer as they do on the API's
own port, over this port's TLS, so a client on another machine needs no other
port. The API's `API_KEYS` and `API_HOSTS` do not apply here.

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

`open` and `navigate` answer 400 for a URL the API would refuse, such as one
with a single-label host like `localhost` or a host with a percent escape. A
URL whose host the browser and Python read differently, such as
`http://a.example\@b.example/`, is refused with a `refused:` note, and nothing
loads.

The rate limiter (the Pacer) spaces and counts every page load. When a page is
blocked, which means it answers 403, 429 or 503 or shows a bot wall's challenge,
the service refuses to load its site for `BLOCK_COOLDOWN_S`, the cooldown. All
spellings of a host are one site: percent escapes, Unicode and punycode share
one cookie jar, one gap between loads and one cooldown.
[Configuration](configuration.md#pacing) gives the settings. For a session that
can ask for a handoff, the service can first
[reserve the site](configuration.md#reserving-a-blocked-site-for-a-handoff), so
that only this session can load it.

A reply's snapshot is at most 2,000,000 characters. A longer one is cut at a
line end, with a note that gives both lengths. A reply carries at most 40
notes, then one that counts the rest. When a page requests a refused address,
the reply notes it, and the action still waits for its own navigation.

With `REFUSE_RESULTS_PAGES` on, a session loads no search engine's results
page in a tab. The navigate action, an open's URL, and a link, form or script
on the page are all refused. The tab stays where it was, and the reply carries
a `refused:` note that names the rule the URL matched. A site's own redirect
to a results page loads.
[Configuration](configuration.md#search-engines-results-pages) lists the
pages.

A session refuses a form on an https page that would send to an http address,
because the data would cross the network unencrypted. It refuses any other load
from an https page to http whose address contains a masked secret. The page
stays as it was, with what was typed in it, and the reply carries a `refused:`
note. A stock Firefox asks the user instead, and in a session nobody can answer.
A GET form that contains no masked secret is sent. During a handoff, the
person's page says that the form was not sent.

## Several sessions per token

A token may have `SESSION_MAX_PER_CALLER` sessions open at once, 3 by default.
Each session is driven by its own id, and each client keeps the id of the
session it opened. A client that loses its id waits for the session to idle
out after `SESSION_IDLE_S`.

- An action on an id that the token does not hold answers 404, in the same
  words as an id that never existed.
- `opening` is a random name the client generates for its
  `POST /session/open`: 16 to 64 letters, digits, hyphens and underscores. If
  that request gets no answer, the client has no `id`, and closes the session
  by this name. When the token has no open session with that name, `close`
  answers 404 `NO_SUCH_OPENING`.
- An action on a session whose browser died answers 410: "the browser
  restarted and the session went with it; open another". The session is
  closed, and its id answers 404 from then on.
- `POST /session/open` answers 409 when the token is at its limit. The answer
  carries `sessions`, the age and idle time of each open session, and no ids.
- `POST /session/open` also answers 409 when the same `account` is already
  open in one of the token's sessions, since two would overwrite each other's
  cookies. While a closing session is still saving the account, the 409 has the
  code `ACCOUNT_SAVING`, and the open works a few seconds later.
- An action that runs out of time answers 504, and the session stays open. When
  its page has stopped answering, the session is closed, and the 504 carries
  `closed`: `true`.
- `GET /session` answers 404 when the token has no session open. With several
  open, it answers 409, "N sessions are open; each client closes its own".
- `GET /sessions` lists the token's sessions without their ids.

Log lines name a session as `<caller>/<id>`.

## Time limits

No action and no open takes longer than `SESSION_ACTION_MAX_S`, 140 seconds by
default, from request to answer. A client should wait a little longer than
that for each call.

- Each action has a time limit of its own, the sum of its steps' timeouts.
- An action that reaches its limit answers 504. The session stays open if its
  page still answers, and is closed if not. The service stops the session's
  tabs from loading before it takes another action, so a navigation the action
  started is abandoned and the page stays where it was. A navigation still
  waiting for the Pacer is never sent. It does not count against
  `GLOBAL_PER_MINUTE` or `GLOBAL_PER_HOUR`, and starts no gap for its site.
- An open that does not finish in time answers 504, and the session is closed.
- If a session is closed before its browser context is ready, for example at
  `SESSION_MAX_S`, its open answers 410: "the session was closed while it
  opened; open another".
- When a client disconnects, its action keeps running, up to the action's own
  limit.
- A session runs one action at a time. An action sent while another call on
  the same session is running answers 409 `SESSION_BUSY` at once, and does
  nothing. A client that retries after a dropped connection gets it until the
  first action ends. `POST /session/handoff` waits for the running action to
  end.
- Each main-frame navigation waits for the Pacer for up to `SESSION_QUEUE_MS`.
  A navigation the Pacer refuses is stopped, with a `refused:` note in the
  reply and an outcome line in the log.
- Between two actions, a page may start three main-frame navigations by itself,
  such as a script redirect after a sign-in. The service aborts any more, keeps
  the current page, and reports the count in the next reply's `notes`. This
  keeps a page that reloads on a timer from using up `GLOBAL_PER_HOUR`. The
  limit does not apply while an action runs or a person has a handoff open.

`type_secret` types at a person's pace and never pastes. It refuses a value
longer than can be typed within `SESSION_ACTION_MAX_S`, which is 333
characters at the default. The refusal is a 400 that names the limit, and
nothing is typed. `type` types up to 200 characters at a person's pace, and
pastes longer text, up to 2000 characters. With a lower
`SESSION_ACTION_MAX_S`, `type` also refuses text under 200 characters that it
cannot type in time.

## How a click and a key reach the page

A click lands at a random point near the middle of its target. When something
covers part of the target, such as a badge or a banner, the service picks a
point that is not covered. When a link wraps, it clicks the first line. The
browser moves the cursor along a path to the point.

In two cases the service uses Playwright's own click, at the target's center:

- The target is inside a frame, which its page may have scaled.
- The target has no visible, uncovered point yet. Playwright waits for one, and
  the reply carries Playwright's error if the wait fails.

`type` and `type_secret` press one key at a time:

- Each key is held for a random time, mostly 35 to 75 ms.
- The gap before the next key is random too. It is longer after a space or
  punctuation, with an occasional pause. A key takes about 95 ms on average.
- A capital letter or a shifted symbol is typed with Shift held.
- A character with no key on the keyboard, such as é, is inserted as text.

## Copy and paste

Each session has a clipboard of its own, kept by the service in memory. All
sessions share one browser process, and so one browser clipboard. Through it,
text copied in one token's session could be pasted in another's.

The service handles these keys of the `press` action itself, and the browser
never receives them:

| Keys | What the service does |
|---|---|
| `Control+c`, `Control+Insert` | Copies the selected text, where the focus is, to the session's clipboard |
| `Control+x`, `Shift+Delete` | Copies it, then deletes it from a field that can be edited |
| `Control+v`, `Control+Shift+v`, `Shift+Insert` | Inserts the session's clipboard text where the focus is |

`Meta` works as `Control` does. `Control+a` and `Control+z` go to the browser.
During a handoff, copy and paste depend on
[the person's view](#the-keys-and-the-clipboard-in-each-view).

- Plain text only, up to 2000 characters. A longer selection is not copied.
- An empty clipboard pastes nothing. A copy with nothing selected leaves the
  clipboard as it was.
- The service discards the text when the session closes. It never writes the
  text to disk or sends it in a reply. The reply's note gives a count of
  characters.
- The service empties the clipboard when a handoff starts and when it ends,
  however it ends, so the agent and the person cannot pass text to each other
  through it.
- The page sees no `copy`, `cut` or `paste` event. A page that handles those
  itself, such as an editor that fills the clipboard in its own `copy`
  handler, does nothing.
- Nothing is copied from a password field, or from a page where a secret typed
  in the session is visible. The same rule refuses [a screenshot](#secrets). A
  paste of text that holds such a secret is refused, and the clipboard is
  emptied.
- A page's own copy button still writes to the browser's clipboard, which no
  session's `press` reads. A page's own paste button
  (`navigator.clipboard.readText()`) does not see what `press` copied.

## Secrets

An `act` caller can type a secret from its vault with `type_secret`. The
request carries the value in `text`, its `kind`, and in `sites` the hosts of the
vault item's websites. The service types the value only when the page and the
field's frame are both https on one of those hosts, with or without `www.`, and
only into a field that the `kind` allows:

| `kind` | Vault field | Typed into |
|---|---|---|
| `password` | a password, or any concealed field | an `input type=password` |
| `code` | a one-time code, 4 to 10 digits | a text, tel, number or password input |
| `text` | anything else, a username included | a text, password, email, tel, number, search or url input |

A value is concealed unless the request sets `"concealed": false`, which only
the `text` kind accepts. A concealed value with no `kind` is treated as a
`password`. A textarea takes only a value sent with `"concealed": false`. For a
field that does not fit, the service answers 400, names the rule, and types
nothing. It also answers 400 for a concealed value of fewer than 4 characters,
because masking one that short would mask ordinary text.

On any other page or frame the service answers 403 and types nothing. That
includes a subdomain of an item's host, because a subdomain can be another
login, or someone else's pages. The error names the subdomain. When it is the
same login, add that host to the item's websites.

The service masks a concealed value: every reply for the rest of the session
shows `[secret]` in its place. That covers the URL, the title, the notes, the
snapshot, the tab list and errors.

- It masks these spellings of the value: as typed, in each URL and form encoding
  Firefox uses and the ones a page's script is likely to write, percent-encoded
  in upper or lower case, and with the snapshot's JSON and YAML escapes. A page
  that writes the value any other way, such as base64, exposes it.
- It masks the whole value of the field the secret was typed into, in every
  snapshot while the page is open. This holds when the page adds spaces, changes
  the case or cuts the value at a length limit.
- It masks a dialog's text and an action's error before it shortens them, so
  truncation never leaves part of a secret.
- `wait` with a `text` matches the page's text after masking, so it does not
  find the value or part of it.

The service refuses a screenshot with 409 in these cases, and in those that
[What the person types](#what-the-person-types) lists after a handoff:

- A typed secret is visible on the page.
- A field that a concealed value was typed into holds anything, and is not a
  password field.

To find a visible secret, the service reads every frame: its text, the value of
every field except password fields, and open shadow roots. It also reads the
aria snapshot, where a secret counts as visible unless it is a password field's
value. It cannot read a closed shadow root, so it does not detect a secret shown
only inside one.

## Prompt injection

Each reply's snapshot, title, URL and notes are scanned with the rules that
screen a scraped page, and so are the titles and addresses in a tab list. A
phrase split across snapshot lines is found too. A reply that trips a rule
carries `injection`, which names the rules under `snapshot`, `title`, `url`
and `notes`, and a note that says so.

A snapshot of 2,000,000 characters is scanned in about 2 seconds, and one
written to slow the scan down in about 20. The scan stops when its action
reaches its time limit.

For a caller in `UNATTENDED_CALLERS`, the service removes the text that tripped
a rule, and `injection.cut` counts the removals. A snapshot line keeps its
indent, role and ref, and loses its text. A title, URL or note is replaced by a
marker.

Such a caller's `screenshot` action answers 403 `SCREENSHOT_REFUSED`, since an
image cannot be screened. The session stays open, and the snapshot carries the
page's text.

## Browse mode

A `browse` session refuses every request but GET, HEAD and OPTIONS, including
requests from the page's own scripts. The one exception is a bot wall's
challenge answer: a request to a host that serves challenges, or to a
challenge's path on the registrable domain of the page that sends it.
`CHALLENGE_POSTS` in `service/rynocrawl/session.py` lists both.

The rule covers neither a redirect of that challenge answer nor a page's
WebSocket frames. [SECURITY.md](../SECURITY.md#the-api-and-sessions) describes
both limits.

Every connection a session's page makes goes through the Guard, the service's
SOCKS5 proxy, which refuses private and denied addresses. WebRTC sends no UDP
around the Guard, and the container's egress rules refuse it as well.

## Handing a session to a person

An agent whose token is named in `HANDOFF_CALLERS` can ask for a handoff. The
service answers with a one-time link. A person opens the link, which claims the
handoff, and finishes a page the agent cannot, such as a bot wall's challenge,
in their own browser.

The service gives the link to the agent, which passes it to the person. It
judges who opened the link by the address the claim comes from, so
`HANDOFF_SOURCES` must list only the devices people open links on:

- Leave every agent's address out of `HANDOFF_SOURCES`, unless the agent runs on
  the person's own machine. An agent that connects from a listed address can
  open its own link.
- A link that a `browse` token or an unattended caller asked for must be opened
  from another address than the one that asked.
- When the link is opened from the address that asked, text a person typed in
  the session's earlier handoffs can end the handoff as `failed`. The live view
  answers 409 `UNSWEPT` when the page cannot be checked for that text.

[SECURITY.md](../SECURITY.md#who-can-open-the-link) gives the full rules, and
those for a port behind a TLS proxy.

### Asking for a handoff

`POST /session/handoff` with the session's `id` makes a link. The person opens
it, finishes the page, and hands the session back. The body's other fields:

| Field | Value |
|---|---|
| `view` | `live`, the default, or `vnc` |
| `reason` | One line of up to 500 characters, shown to the person above the page |
| `cancel` | `true` ends the session's handoff. The service then reads no field but `id` |

The reply carries the `link`, which no other reply repeats, and the handoff's
state. It also carries `fingerprint`. When the service made the port's
certificate, this is the fingerprint of the certificate authority that each
device must trust. With `HANDOFF_TLS_CERT` or `HANDOFF_TLS=off` it is `null`.
[Configuration](configuration.md#the-ports-certificate) says how a device trusts
the authority.

`GET /session/handoff?id=<id>&wait=<seconds>` reads the state. With `wait`, from
0 to 50, it answers as soon as the state changes, or when the time is up.

| State | Meaning |
|---|---|
| `pending` | The link has not been opened |
| `open` | A person opened the link and has control of the session |
| `completed` | The person handed the session back |
| `abandoned` | The person sent no input for `HANDOFF_IDLE_S`, or left the page while the view opened |
| `expired` | Nobody opened the link in `HANDOFF_OPEN_S`, or `HANDOFF_TTL_S` passed |
| `cancelled` | The agent cancelled it, or asked for a new link |
| `failed` | The session or the view failed, a secret the view must not show became visible, or the last [field scan](#what-the-person-types) failed |

- A `failed` state carries `error`, which says why.
- A live handoff, one that is `pending` or `open`, carries `expiresS`, the
  seconds until the next limit that would end it, and `endsS`, the seconds until
  `HANDOFF_TTL_S` ends it.
- An ended handoff carries `heldS`, the seconds the person had the session, and
  the session's state. A `completed` one carries the page's snapshot too.
- Every state carries `left`, the number of handoffs the session has left. A
  session has three.

While a handoff is live, every action on the session answers 409
`HANDOFF_LIVE`. `GET /session` returns the session's id, its ages, `limits` and
the handoff's state, and nothing of the page. `POST /session/close` still closes
the session, which cancels the handoff.

A new handoff request while the link is still `pending` replaces the link. A
`GET /session/handoff` that was waiting on the old link answers with the new
one's state. The other refusals:

| Status | Code | When |
|---|---|---|
| 501 | `HANDOFF_OFF` | The service has no `HANDOFF_PORT` |
| 403 | `HANDOFF_REFUSED` | The token is not in `HANDOFF_CALLERS` |
| 409 | `HANDOFF_LIVE` | A person has the session's handoff open |
| 429 | `HANDOFF_LIMIT` | The session has had its three handoffs |
| 409 | `SECRET_SHOWN` | A secret the agent typed is visible on the page, or for `vnc` in a tab's address or title |
| 409 | `VIEW_OFF` | `view` is `vnc`, and `HANDOFF_VNC` is off |
| 409 | `VIEW_REFUSED` | `HANDOFF_VNC_MAX` VNC handoffs are already live, or the container is short of memory |

The live view streams the tab to the person's browser and relays their
clicks, keys and scrolling.

The VNC view moves the session into a second browser, on an X server of its own,
until the handoff ends. The page receives the person's own pointer movement.
Opening the view loads the page once more. When the handoff ends, the session is
back in the headless browser on a blank tab, with its cookies, localStorage and
IndexedDB. Only the `-vnc` image has this view.
[Configuration](configuration.md#the--vnc-image) says how to build it.

### What the person sees

The link's page first shows the agent's reason and the site's name. While the
view starts, it shows the current step and the time elapsed. The live view
usually takes a few seconds, and the VNC view about 25.

Once the view is ready, the header shows:

- the scheme and host of the session's page, read from the tab's own address, in
  red when it is not https
- a countdown to the next limit that would end the handoff: `HANDOFF_IDLE_S`
  after the person's last input, or `HANDOFF_TTL_S` after the agent's request
- the Hand back button

In the last 30 seconds the countdown turns amber. A line then asks whether the
person is still there or, when `HANDOFF_TTL_S` is the limit, tells them to hand
back.

When the handoff ends, the page says how it ended, which is the state the agent
gets. After Hand back it says "Handing back…" while the service runs the last
field scan. If the connection drops before the result arrives, the page says so.
Once the view is ready, reloading the page brings it back. The page follows the
device's light or dark setting.

### The keys and the clipboard in each view

On a Mac, Command works as Control in both views.

| | Live view | VNC view |
|---|---|---|
| `Control+c`, `Control+x` | To the person's own clipboard | To the session's own clipboard |
| `Control+v` | From the person's own clipboard | From the session's own clipboard |
| Text cursor | Drawn by the person's page | The browser's own |

In the live view, the service refuses a copy or cut from a password field. It
also refuses one while a secret the agent typed, or a value read from a password
or code field, is visible on the page. Other text the person typed does not
block their copy, except in a view opened from the address that asked for the
handoff. There the agent's [copy rule](#what-the-person-types) applies. A note
tells the person what happened, and quotes none of the text.

In the VNC view, nothing passes between the person's own clipboard and the
session's, in either direction. Text copied in the page can be pasted in the
page.

Headless Firefox draws no text cursor in the live view's frames. The service
reads the cursor's position in the focused field after each input and twice a
second, and the person's page draws it over the frame. A field the page focuses
on its own shows the cursor too. In a field with its own alignment or letter
spacing, the drawn cursor can be slightly off.

### What the person types

Replies to the agent show `[secret]` in place of what the person typed, wherever
the page shows it. The service finds password and one-time-code fields with a
field scan, which reads the fields in every frame of the session's tabs. In
either view, it masks:

- the value of every password and one-time-code field the scan finds
- every run of typing, and every paste, of four characters or more
- the whole value of each field the person typed into, whatever the agent later
  does to that value

The person can still copy and paste what they typed, and what they paste is
masked too. [SECURITY.md](../SECURITY.md#known-limits) lists what masking
misses.

What the person typed also limits the agent's screenshot and
[copy](#copy-and-paste):

| What the page shows | Screenshot | The agent's copy |
|---|---|---|
| A password or a one-time code, readable anywhere | Refused | Refused |
| Other typed text, readable in a form field | Refused | Refused |
| Other typed text, only in the page's own text, such as a results page that repeats a search | Allowed | Refused when the selection contains any part of that text |

The field scan runs at these times, and fails when it cannot read a frame:

| When | If the scan fails |
|---|---|
| When a person opens the link | The handoff opens, and the next scan reads the frame again. The live view answers 409 `UNSWEPT` instead when the link is opened from the address that asked for it, after an earlier handoff in which a person typed |
| Before each click, Enter, space, copy, cut or paste of the session's clipboard that the person sends | The service drops that input, and the person's page says so |
| When the handoff ends | The handoff ends as `failed`, and each action answers 409 `UNSWEPT` until a scan succeeds |
| Once a person has opened a handoff on the session, before each action of the agent and before the action's reply. `GET /session` runs no scan | The action answers 409 `UNSWEPT` |

Each new action runs the scan again. `navigate` runs even when the current page
cannot be scanned, so that the session can leave the page.

The scan cannot read another site's frame on a page that asks the browser for
cross-origin isolation (`Cross-Origin-Opener-Policy: same-origin` with
`Cross-Origin-Embedder-Policy`). Some bot walls' challenges are such pages:

- Use `view: vnc` for such a page. The VNC view's browser turns the isolation
  off, so a person can click and type there. The page can detect that it is off,
  and a page that needs `SharedArrayBuffer` does not work there.
- The live view shows the session's own browser, which keeps the isolation on. A
  live-view handoff that ends while the other site's frame is still on the page
  ends as `failed`.
- Once a person has opened a handoff on the session, a navigation to such a page
  answers 409 `UNSWEPT`. When the page is a bot wall's challenge that a handoff
  can still finish, the error says so, and the agent can ask for one with
  `view: vnc`.

## Clients

The [MCP client](../mcp/README.md) offers a `browser_*` tool for each action
and can run as a browser-only client for another agent.
