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
The line never carries the token. An address that repeats a refusal writes one
line a minute, and the next line counts the repeats.

| Request | Body | Answer |
|---|---|---|
| `POST /session/open` | `url` and `account`, both optional | The new session's state, with its `id` |
| `POST /session/<action>` | `id`, and the action's own fields | The session's state after the action |
| `POST /session/close` | `id` | `closed`, the id, and `saved`, whether the account's cookies were kept |
| `GET /session` | none | The token's one open session, with `id`, `age` and `idle` |
| `GET /sessions` | none | `sessions`, a list of `age` and `idle` for each, and `max` |

The actions are `navigate`, `back`, `snapshot`, `click`, `type`, `press`,
`select`, `scroll`, `wait`, `tabs`, `screenshot` and `type_secret`. Ages and
idle times are in seconds.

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
challenge answer: a request to a challenge vendor's host, such as
`challenges.cloudflare.com`, or to `/cdn-cgi/challenge-platform/` on the
registrable domain of the page that sends it.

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

## Clients

The [MCP client](../mcp/README.md) offers a `browser_*` tool for each action
and can run as a browser-only client for another agent.
