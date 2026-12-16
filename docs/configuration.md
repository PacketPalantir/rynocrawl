# Configuration

rynocrawl is configured with environment variables. The
[README](../README.md#quick-start) shows a complete `docker run` command.

Each numeric setting has the range its table gives. A value outside it, or one
that is not a whole number, stops the service at start with a line that names
the setting and what it takes. An empty setting is the same as an unset one,
which is how Compose writes an unset `${VAR}`.

`DATA_DIR` is the exception. An empty `DATA_DIR` is the process's working
directory, which is `/` in the image. The service cannot write there, and
exits at start naming `DATA_DIR`. Leave it unset for `/data`.

## Deployment notes

- The build ends by launching the browser once, so a missing system library is
  caught at build time.
- Mount a volume at `/data`. It keeps the fingerprint, cookies and keys
  between restarts. Without it, every restart looks like a new computer to
  websites. A named volume takes the image's owner. A bind mount keeps its
  host directory's owner, so give it to uid 10001 first
  (`chown -R 10001:10001 <dir>`). The service exits naming the directory and
  the uid when it cannot write there.
- Run the container on a bridge network, Docker's default. Under host
  networking the container's network namespace is the host's, and the
  entrypoint stops at its `network` step. SearXNG on the Docker host is
  reachable from a bridge at `host.docker.internal`, with
  `--add-host host.docker.internal:host-gateway`.
- Set `CAMOUFOX_TIMEZONE`, and `CAMOUFOX_LOCALE` if needed, to match your
  connection's location. A browser whose clock disagrees with its IP address
  stands out. Unset, the service logs a warning at start.
- Add your own domains to `SESSION_DENY_DOMAINS` and your public IP address to
  `SESSION_DENY_ADDRS`, so rynocrawl cannot be pointed back at you. Private
  addresses are always refused. An address that changes while the service
  runs goes in `DENY_ADDRS_FILE`.
- If the container has IPv6 and your network has a global IPv6 prefix, add
  the prefix to `SESSION_DENY_ADDRS` as well.
  [The egress rules](#the-egress-rules) says why.
- The service needs `API_PORT`, `SESSION_PORT` or both. With neither set, it
  exits and names both.
- Search needs `SEARXNG_URL`. Without it, search answers 501
  `SEARCH_NOT_CONFIGURED` and the start line says that search is off. Scrape,
  map, crawl and browser sessions never use SearXNG.
- Run the container with a restart policy. The service exits when its event
  loop stalls (`WATCHDOG_S`), and the policy starts it again.
- Run the container with an init: `docker run --init`, or `init: true` in
  Compose. A browser killed for not launching or closing leaves its processes
  to PID 1 to reap. Without an init, PID 1 is the service, which does not reap
  them. They stay as zombie entries until the container restarts.

## The container

The image starts as root. Its entrypoint, `/app/entrypoint.sh`, does three
things before it runs the command:

1. It loads the egress rules into the container's network namespace. This
   needs the `NET_ADMIN` capability.
2. It drops to uid 10001 (`camoufox`) with every capability set empty and
   no-new-privs. This needs `SETUID`, `SETGID` and `SETPCAP`.
3. It checks the drop from inside the new process.

Run the container with `--cap-drop ALL` and those four capabilities added, and
with no user setting. A user setting stops the container at the entrypoint's
`user` step, because loading the rules needs root.

Every command the image runs goes through the entrypoint, including
`docker run <image> python -I -`. That command also runs under the rules as
uid 10001.

### Running it

The [README](../README.md#quick-start) shows the `docker run` form. The same
container in Compose:

```yaml
services:
  rynocrawl:
    image: rynocrawl
    build: ./service
    init: true
    restart: unless-stopped
    shm_size: 1g
    cap_drop: [ALL]
    cap_add: [NET_ADMIN, SETUID, SETGID, SETPCAP]
    security_opt: ["no-new-privileges:true"]
    tmpfs: ["/tmp:nosuid,size=512m"]
    volumes: ["rynocrawl-data:/data"]
    environment:
      API_PORT: "3002"
      SEARXNG_URL: http://searxng.example:8080
      CAMOUFOX_TIMEZONE: Europe/London
    ports: ["127.0.0.1:3002:3002"]

volumes:
  rynocrawl-data:
```

The image declares no `EXPOSE`, because `API_PORT` and `SESSION_PORT` have no
default. Publish the ports you set.

### The egress rules

The Guard, a proxy inside the service, checks every connection a load or a
session makes. The egress rules are a second check, held by the kernel, for a
connection that never went through the Guard, such as one from a browser
exploit or WebRTC. They are the nftables table `inet rynocrawl_guard`, with one
output chain whose policy is drop.

| Traffic | Rule |
|---|---|
| Loopback, and replies on connections already open | Allowed |
| DNS, TCP or UDP, to each nameserver in `/etc/resolv.conf` that is not loopback | Allowed |
| TCP to `SEARXNG_URL`'s address and port | Allowed |
| New TCP to a public address that is not on the deny list | Allowed |
| Any other TCP | Rejected with a reset, and counted |
| Everything else, all other UDP included | Rejected with ICMP administratively prohibited, and counted |

A public address is one outside the private, shared, loopback, link-local,
documentation, benchmarking, multicast and reserved ranges. For IPv6 it is an
address in `2000::/3` outside the protocol-assignment, documentation and 6to4
ranges. Since no UDP leaves but DNS, WebRTC has no path out.

The Guard and the egress rules judge an IPv6 address by its range. They refuse
what is not global, such as unique-local `fc00::/7` and link-local
`fe80::/10`. A host on your own network with a global IPv6 address, from your
provider's prefix, passes that test. Only the deny list refuses it.

To close your network to rynocrawl, list its IPv6 prefix in
`SESSION_DENY_ADDRS` or `DENY_ADDRS_FILE`, as a network such as
`2001:db8:1234::/48`. Both settings take IPv6 addresses and networks. The
Guard checks them, and the egress rules hold them in their IPv6 deny set.

Docker gives a network no IPv6 unless it is created with it:
`docker network create --ipv6`, or `"ipv6": true` in `daemon.json` for the
default bridge. A container on a network without IPv6 has no IPv6 route out.

- `SEARXNG_URL` is resolved once, when the container starts. If SearXNG's
  address changes, restart the container. If its host does not resolve at
  start, the container stops at the `rules` step. With `SEARXNG_URL` unset
  there is no exception for it.
- The kernel's deny list is `SESSION_DENY_ADDRS` and `DENY_ADDRS_FILE` as they
  were at start. The Guard follows the file while the service runs. The
  kernel's copy changes when the container restarts, or with this command,
  which replaces the table in one transaction:

  ```bash
  docker exec -u 0 rynocrawl sh -c '/app/entrypoint.sh --print-rules | nft -f -'
  ```

- Before it listens, the service checks that the rules are loaded, and exits
  if they are not. `GET /` on the API reports their state under `egress`:
  `"state"` is `on` or `off`, and `"rules"` is the number of rules the
  entrypoint read back from the kernel. The entrypoint passes that number to
  the service as `EGRESS_RULE_COUNT`, which is not a setting.

To read the counters of rejected traffic, as root:

```bash
docker exec -u 0 rynocrawl nft list chain inet rynocrawl_guard output
```

To print the rules that a set of settings gives, without loading them, pass
the settings and `--print-rules`. This example sets `SEARXNG_URL`:

```bash
docker run --rm -e SEARXNG_URL=http://192.0.2.10:8080 -e SESSION_DENY_ADDRS=198.51.100.7 \
  rynocrawl --print-rules
```

When `SEARXNG_URL` is set, its host must resolve. `nft -c -f` checks the
printed rules, but `nft` needs `NET_ADMIN` even to check.

`EGRESS_RULES=off` runs the container without the rules. The entrypoint loads
none and the service does not check for them. Started as root, the entrypoint
still drops to uid 10001, so it still needs `SETUID`, `SETGID` and `SETPCAP`.
Started with `--user 10001`, it needs no capabilities.

### When the entrypoint stops

The entrypoint exits with status 78 when a step fails, and names the step on
stderr:

| Step | Fails when |
|---|---|
| `settings` | `EGRESS_RULES` is neither `on` nor `off` |
| `command` | there is no command to run |
| `user` | the container did not start as root and the rules are on |
| `network` | the container shares the host's network: a bridge, a veth or a physical interface is in its namespace |
| `rules` | the rules cannot be built from the settings |
| `load` | `nft` refuses the rules: `NET_ADMIN` is missing, or the kernel has no nf_tables |
| `verify` | the table is not there after loading it |
| `drop` | the process is not uid 10001 with no capabilities and no-new-privs after the drop |

### Commands in a running container

`docker exec` starts its command as root, outside the entrypoint. Run a command
as the service's user instead, in either of these forms:

```bash
docker exec -u 10001 rynocrawl python -I /app/service.py --tls-pin
docker exec rynocrawl /app/entrypoint.sh --drop-only python -I /app/service.py --tls-pin
```

As root, `--tls-pin` reports that there is no session key. The key's
directory belongs to uid 10001, and root in the container holds no capability
that would let it read another user's files. The service's other commands
need uid 10001 too, since the browser is installed for it alone.
`--drop-only` drops to uid 10001 with no capabilities and loads no rules,
since the container's rules are already loaded.

### Health check

The image has a `HEALTHCHECK`. It runs
`python -I /app/service.py --health` as uid 10001, every 30 seconds after a
60-second start period. A Compose `healthcheck`, or `docker run`'s
`--health-*` options, are needed only to change that timing.

`--health` sends `GET /` to `127.0.0.1:API_PORT`. It exits 0 and prints nothing
when the answer is a 200 within 20 seconds. Otherwise it exits 1 and prints the
reason on stderr. `GET /` relaunches a browser that has died, and answers 503
when it cannot, so a browser that will not start reads as unhealthy.

Without `API_PORT`, `--health` checks that `SESSION_PORT` on 127.0.0.1 accepts
a connection within 20 seconds. That check does not reach the browser.

`--health` does not read `DENY_ADDRS_FILE`. A deny file that goes missing while
the service runs leaves the last good list in force, and the check healthy.

## The service process

| Setting | Default | Range | Description |
|---|---|---|---|
| `EGRESS_RULES` | `on` | `on`, `off` | `off` runs without the container's egress rules |
| `WATCHDOG_S` | `120` | 0 to 86400 | Seconds the event loop may go without running before the process exits. `0` turns the watchdog off |

The API, the sessions and the health check share one event loop. When it has
not run for `WATCHDOG_S` seconds, the service logs the file, line and function
it is stuck in, and exits with status 70. It stops cleanly on SIGTERM or
SIGINT.

## API

| Setting | Default | Range | Description |
|---|---|---|---|
| `API_PORT` | off | 1 to 65535 | Port for the API |
| `API_HOSTS` | none | | Space-separated host names the API answers to, besides an IP address |
| `SEARXNG_URL` | none | | Your SearXNG instance, for search. Unset, search is off |
| `UNATTENDED_CALLERS` | none | | Space-separated addresses and networks of callers that run with nobody watching |
| `CRAWL_MAX_PAGES` | `10` | 1 or more | Maximum pages in one crawl |
| `CRAWL_MAX_S` | `300` | 1 to 86400 | Maximum seconds for one crawl |
| `MAP_MAX_LOADS` | `6` | 1 or more | Maximum `robots.txt` and sitemap loads for one map |
| `MAP_MAX_S` | `100` | 1 to 86400 | Maximum seconds for one map |
| `MAP_MAX_URLS` | `5000` | 1 or more | Most URLs one map reads from sitemaps and returns |

A crawl or a map that reaches its seconds stops the load in progress and
answers with what it has, and a warning that says so. `GET /` reports these
limits under `limits`, and the MCP client waits by them.

The API refuses a request whose `Host` is not an IP address or a name in
`API_HOSTS`. A caller that names the API by a host name, such as `localhost`
or a reverse proxy's name passed through in `Host`, needs that name in
`API_HOSTS`. [API](api.md#refusals) lists the API's other refusals.

`UNATTENDED_CALLERS` applies to the API and to browser sessions. For a caller
on one of its networks, text that reads as a prompt injection is removed as
well as flagged. Such a caller is refused a screenshot, from a scrape or a
session, because an image cannot be screened. It gets `rawHtml` as `""`, with
a warning, because the raw page holds what the scan never reads.

`UNATTENDED_CALLERS` and `SESSION_SOURCES` match the address a connection
arrives from inside the container. A caller on the Docker host that connects
through a published port arrives from the bridge's gateway, such as
`172.17.0.1`. Under rootless Docker, Docker Desktop or a reverse proxy, every
caller arrives from one address, so these settings cannot tell callers apart
there. A refusal names the address the service saw.

rynocrawl sends the caller's address to SearXNG in `X-Forwarded-For`, so
SearXNG's rate limiter can tell callers apart. A 429 from SearXNG is passed
back to the caller with its reason.

With `SEARXNG_URL` unset, `POST /v2/search` checks the body as usual, then
answers 501 `SEARCH_NOT_CONFIGURED`. The error tells the caller not to search
by scraping a search engine's results pages through the service, since every
caller shares its browser identity and exit address. `GET /` reports
`"search": false`. The MCP client then offers no search tool.

## Pacing

| Setting | Default | Range | Description |
|---|---|---|---|
| `SITE_GAP_MIN_MS` | `3000` | 0 to 86400000 | Shortest wait between pages on one site |
| `SITE_GAP_MAX_MS` | `9000` | 0 to 86400000 | Longest wait between pages on one site |
| `GLOBAL_PER_MINUTE` | `20` | 0 or more | Pages per minute across all sites. `0` disables this limit |
| `GLOBAL_PER_HOUR` | `120` | 0 or more | Pages per hour across all sites. `0` disables this limit |
| `BLOCK_COOLDOWN_S` | `900` | 0 to 2592000 | Seconds to leave a site alone after it blocks rynocrawl. `0` disables the cooldown |
| `MAX_QUEUE_MS` | `60000` | 0 to 86400000 | Longest an API load may wait for its turn and a page slot |

Each wait is chosen at random between the two site settings.

A site is a registrable domain by the
[public suffix list](https://publicsuffix.org/): `bbc.co.uk` for
`news.bbc.co.uk`, and `alice.github.io` for `alice.github.io`. The host is the
one the browser loads, read from the URL as the browser reads it. An IP
address is a site of its own. Each site has its own turn, gap, cooldown and
cookie jar.
A load that a redirect takes to another site is that site's: its outcome line
names it, its gap runs from there, and a wall there cools that site.

An API load waits for its turn for up to `MAX_QUEUE_MS`, or what is left of
its request's `timeout` when that is less. A session's navigation waits for up
to `SESSION_QUEUE_MS`. The Pacer refuses a load whose turn is further off. It
refuses at once when the gap or a global limit is the cause, and at the end of
the wait when another load holds the site. A `busy` refusal names the wait the
caller had. An API load that has its turn then waits for one of the
`MAX_CONCURRENT_PAGES` page slots within the same wait, and is refused as
`busy` past it. A blocked `robots.txt` or sitemap starts no cooldown and
leaves the site's cookie jar alone.

A load takes its place in the minute and the hour, and sets its site's gap,
when it gets its turn. One then refused as `busy` for want of a page slot
gives all three back, since the site saw no request. A load whose caller
disconnects stays counted and keeps its gap, since the site may have seen its
request.

| Refusal | Why |
|---|---|
| `gap` | The site's next load is due later than the wait allows |
| `minute` | `GLOBAL_PER_MINUTE` pages loaded in the last minute |
| `hour` | `GLOBAL_PER_HOUR` pages loaded in the last hour |
| `busy` | Another load held the site, or every page slot, for the whole wait |
| `cooling` | The site blocked rynocrawl within the last `BLOCK_COOLDOWN_S` seconds |

[API](api.md#refusals) shows how each endpoint answers a refusal.
`GET /` reports the Pacer under `pacer`: `minute` and `hour` are the pages
counted against each limit, `perMinute` and `perHour` the limits, with `0` for
no limit, and `cooling` maps each cooling site to its seconds left.

### Outcome lines

Each page load writes one log line, and so does each load the Pacer refuses:

```
outcome site=<site> result=<word> wall=<vendor|-> status=<n|-> via=<api|session> caller=<name> ms=<n>
```

| `result` | Meaning |
|---|---|
| `passed` | The page loaded |
| `cleared` | The page was a challenge that cleared within `CHALLENGE_WAIT_MS` |
| `walled` | The page was still a challenge after the wait |
| `timeout`, `error` | The load failed, ran out of its request's `timeout`, or a crawl or map reached its seconds and stopped it |
| `cancelled` | The caller disconnected, and the load was stopped |
| `gap`, `minute`, `hour`, `busy`, `cooling` | The Pacer refused the load |

A refused load has `status=-` and `ms=0`. `wall` is a guess at the bot wall's
vendor from the page's headers, cookies and frames. The line carries no path,
query or page text.

A refusal names the site to the caller only when its name reads as no
instruction. Otherwise it says "the site".

## Browser

| Setting | Default | Range | Description |
|---|---|---|---|
| `CAMOUFOX_IDENTITY` | `preset:linux` | `preset:` or `synthetic:` and `linux`, `macos` or `windows` | Fingerprint source |
| `CAMOUFOX_LOCALE` | `en-US` | | Browser language |
| `CAMOUFOX_TIMEZONE` | `America/New_York` | | Browser time zone |
| `CHALLENGE_WAIT_MS` | `15000` | 0 to 3600000 | How long a "checking your browser" page may take to clear |
| `SETTLE_MS` | `3000` | 0 to 3600000 | Longest wait for the network to go quiet after a page loads. `0` skips it |
| `MAX_CONCURRENT_PAGES` | `3` | 1 to 100 | API pages open at once |
| `RECYCLE_AFTER` | `200` | 0 or more | Pages loaded before the browser restarts. `0` never restarts it for age |
| `LAUNCH_S` | `60` | 5 to 3600 | Seconds the browser has to launch |
| `BLOCK_IMAGES` | `false` | `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off` | `true` skips downloading images |

`preset:<os>` selects a fingerprint captured from a real computer and keeps it
in `/data`, so the browser presents the same machine after every restart.
`synthetic:<os>` generates a new fingerprint each time the browser starts. The
image runs on Linux, so `preset:linux` matches its network stack.

The browser starts no DNS prefetch, no predictor connection, and no
speculative connection from its address bar or history. `<link rel=prefetch>`
and `<link rel=preconnect>` work as in Firefox, since a page can tell when
they do not. Each goes through the Guard, as a page's image does.

Each page an API load reads counts toward `RECYCLE_AFTER`, and so does each
page a session navigates to. The browser restarts after that many, when a load
starts or ends, or a session closes, with no other page and no session open.

A launch that outlasts `LAUNCH_S` is killed, and the next load launches the
browser again. A load waiting for the launch answers when its own `timeout`
runs out, or with 500 `SCRAPE_FAILED` when the launch is killed first. A
browser that does not close within 10 seconds is killed too, and the log says
`the browser would not close within 10s, and N of its processes were killed`.
A page that does not close within 10 seconds is left open, and the browser is
relaunched once no load and no session is using it.

## Page size and time limits

| Setting | Default | Range | Description |
|---|---|---|---|
| `LOAD_MAX_BYTES` | `209715200` (200 MB) | 0 to 2^40 | Most bytes one connection may bring from a site. `0` disables the limit |
| `PAGE_MAX_BYTES` | `10485760` (10 MB) | 0 to 2^40 | Largest rendered page, as HTML |
| `FILE_MAX_BYTES` | `20971520` (20 MB) | 0 to 2^40 | Largest PDF, download, sitemap, or JSON, text, XML or feed response, unpacked |
| `PDF_MAX_S` | `20` | 0.1 to 3600 | Seconds a PDF may take to read |
| `CONVERT_MAX_S` | `30` | 0.1 to 3600 | Seconds a loaded page, text response or PDF's text may take to become the answer |
| `SCREENSHOT_MAX_HEIGHT` | `16000` | 1 to 32767 | Tallest full-page screenshot, in pixels |
| `SCREENSHOT_MAX_BYTES` | `10485760` (10 MB) | 1 to 2^40 | Largest screenshot a scrape returns, as JPEG |

`LOAD_MAX_BYTES` counts bytes on the wire, so it measures TLS and compressed
sizes, and it applies to each connection. A connection that goes over it is
closed, and the load fails at once.

A scrape's `timeout` is the deadline of the whole request, counted from its
arrival. The wait for a turn and a page slot, the load, `waitFor`, a
screenshot, a PDF's read and the conversion all come out of it. The work
stops 1 second before `timeout` runs out, or a quarter of `timeout` when that
is less, so the answer arrives within `timeout`. A loaded page's waits end 3
seconds before the work stops, or a quarter of `timeout` when that is less:
the settle, the visitor's input and `waitFor`, which is cut to the time left.
A page that loaded is then returned.

The challenge wait is not cut. A challenge still up at the deadline is a
`timeout`: it starts no cooldown and leaves the site's jar alone. At the
defaults, a `timeout` of 30 seconds and a `CHALLENGE_WAIT_MS` of 15 seconds, a
slow wall can end as a timeout.

A crawl's page has its own `timeout` or what is left of `CRAWL_MAX_S`,
whichever ends first. A map's loads end at `MAP_MAX_S`. `GET /` reports the
longest wait for a turn as `limits.queueS`. [GET /](api.md#get-) describes
`limits.loadS`.

A page over `PAGE_MAX_BYTES` is refused before its HTML leaves the browser.
A PDF, JSON or text response is refused unread when its `Content-Length`, or
the bytes it sent on the network, are over `FILE_MAX_BYTES`. A compressed
response with no `Content-Length` is measured unpacked only once it has been
read whole. A download is cancelled as soon as its file passes
`FILE_MAX_BYTES`, so it writes to `/tmp` at most `FILE_MAX_BYTES` and what
arrives in a fifth of a second.

A PDF is read in a separate worker process, `python -I /app/worker_main.py`,
which is killed when the read takes longer than `PDF_MAX_S`. The same kind of
worker runs a crawl's `includePaths` and `excludePaths`, and turns every
loaded page into its Markdown, HTML and links. That conversion is killed past
`CONVERT_MAX_S`. A page whose script builds a deeply nested document can take
minutes to convert, and this keeps it from holding the service.

A PDF's read and the conversion come out of the request's `timeout`, and so
does the wait for a free worker. One that the deadline cuts short is the
request's timeout, a 504 in the scrape's metadata. One past `PDF_MAX_S` or
`CONVERT_MAX_S` with time to spare is a 422.

Conversion has as many processes as there are page slots or CPUs, whichever is
fewer, and at least two. The CPUs counted are the host's, whatever `--cpus` or
`--cpuset-cpus` limits the container to. Each other kind of job has one
process. Every process starts on first use, and a killed one is replaced at
the next job.

## Browser sessions

| Setting | Default | Range | Description |
|---|---|---|---|
| `SESSION_PORT` | off | 1 to 65535 | Port for browser sessions |
| `SESSION_CALLERS` | none | | Allowed agents, as space-separated `name:mode:hash` entries |
| `SESSION_SOURCES` | none | | Space-separated addresses and networks agents may connect from |
| `SESSION_MAX_PER_CALLER` | `3` | 1 to 1000 | Sessions one token may have open at once |
| `SESSION_IDLE_S` | `300` | 30 to 2592000 | Idle seconds before a session closes |
| `SESSION_MAX_S` | `1800` | 60 to 2592000 | Maximum session length in seconds |
| `SESSION_MAX_TABS` | `4` | 1 to 100 | Maximum tabs in one session |
| `SESSION_NAV_TIMEOUT_MS` | `30000` | 1000 to 3600000 | How long a page may take to open |
| `SESSION_ACTION_MAX_S` | `140` | 100 to 3600 | Longest any action or open may take, from request to answer |
| `SESSION_QUEUE_MS` | `30000` | 0 to 86400000 | Longest a session's navigation may wait for its turn. Never more than `MAX_QUEUE_MS` |

`SESSION_ACTION_MAX_S` sets how much one `type` may type: 333 characters at
140, and 66 at its floor of 100, since typing goes at a person's pace beside
the action's other steps. Every session reply carries the limits in force
under `limits`, and the MCP client waits by them.

An entry in `SESSION_CALLERS` that cannot be parsed is logged and skipped.
Connections from outside `SESSION_SOURCES` are refused.
[Browser sessions](browser-sessions.md) explains how to issue tokens and how
the limits apply.

## Blocked destinations and storage

| Setting | Default | Description |
|---|---|---|
| `SESSION_DENY_DOMAINS` | none | Space-separated domain names rynocrawl never opens, including their subdomains |
| `SESSION_DENY_ADDRS` | none | Space-separated public IPv4 and IPv6 addresses and networks rynocrawl never opens |
| `DENY_ADDRS_FILE` | none | A file of more addresses and networks to deny, read again when it changes |
| `DATA_DIR` | `/data` | Location of the fingerprint, cookies and keys |
| `PUBLIC_SUFFIX_FILE` | the browser's copy | A public suffix list to use in place of the one in the Camoufox browser bundle |

The deny settings apply to the API and to browser sessions. They cover an
IPv4 address inside a mapped, 6to4 or NAT64 IPv6 address too. An entry that is
not a bare domain name, such as `*.example.com`, `https://example.com` or two
names joined by a comma, stops the service at start: an entry that never
matched would leave its domain open. A name with letters outside ASCII goes in
its `xn--` form.

`DENY_ADDRS_FILE` holds one address or network a line, with `#` comments. It
may be empty, and it may be at most 1 MB.

- The service reads the file again within about a second of a change. Replace
  it by writing a temporary file and renaming it over the old one.
- Mount the file's directory into the container. A bind mount of the file
  alone keeps the old file after a rename.
- If the file is set but missing, unreadable or holds a bad line at start, the
  service exits and names the setting, the path and the line number. With the
  egress rules on, the entrypoint reads the file first, and stops at its
  `rules` step.
- Trouble after start keeps the last good list in force and logs one warning.
  A change logs the new count of addresses and networks.

The egress rules read the file once, at start.
[The egress rules](#the-egress-rules) says how to load a changed file into
them.

The service exits at start, naming the path, when it cannot read the public
suffix list. At start it also deletes any cookie jar in `/data/sites` named for
a public suffix, such as `co.uk.json` or `github.io.json`, and logs how many it
deleted.

`/data` holds the fingerprint, the cookies and the session certificate's
private key. Treat it as a secret. The service writes the cookie jars, in
`sites/` and `accounts/<caller>/`, with mode 0600 in directories of mode 0700,
and the fingerprint, `identity-<os>.json`, with mode 0600. Each time it
starts, it sets those modes on the jars already there.

## Search engines' results pages

| Setting | Default | Range | Description |
|---|---|---|---|
| `REFUSE_RESULTS_PAGES` | `off` | `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off` | `on` refuses search engines' results pages |
| `RESULTS_PAGES_EXTRA` | none | | Space-separated hosts, and hosts with a path, to refuse beside the built-in list |

Every caller shares the service's browser identity and its exit address. A
search engine that takes the service for a scraper blocks that address for
every caller. With `REFUSE_RESULTS_PAGES` on, the service does not load an
engine's results pages.

The refusal applies to the API and to browser sessions:

- The API answers 403 `RESULTS_PAGE_REFUSED` to a scrape, a map or a crawl
  whose URL is a results page. A crawl leaves out a later page that is one,
  and its `warning` says so.
- A session refuses the navigate action, an open's URL, and a link, form or
  script that navigates a tab to one. The tab stays where it was, and the
  reply carries a `refused:` note.
- A page's images, scripts and other requests load.
- A site's redirect to a results page loads. The browser follows a redirect
  without asking the service.

The refusal names the rule the URL matched, such as `www.google.com/search`.
With `SEARXNG_URL` set, it names the search tool, `POST /v2/search`. With it
unset, it says the service has no search tool.

The built-in list:

| Engine | Hosts | Paths |
|---|---|---|
| Google | `google.<suffix>`, `www.google.<suffix>` | `/search` |
| Bing | `bing.com`, `www.bing.com` | all |
| DuckDuckGo | `html.duckduckgo.com`, `lite.duckduckgo.com` | all |
| DuckDuckGo | `duckduckgo.com`, `www.duckduckgo.com` | `/` with a `q` parameter, `/html`, `/lite` |
| Brave Search | `search.brave.com` | all |
| Startpage | `startpage.com`, `www.startpage.com` | all |
| Yahoo | `search.yahoo.com` | all |
| Yandex | `yandex.<suffix>`, `www.yandex.<suffix>` | `/search` |
| Ecosia | `ecosia.org`, `www.ecosia.org` | `/search` |
| Mojeek | `mojeek.com`, `www.mojeek.com` | `/search` |

`<suffix>` is any public suffix, such as `com`, `co.uk` or `de`. A path covers
itself and the paths below it: `/search` covers `/search/about` and leaves
`/searching` alone. Google's other subdomains load, and so does Google Maps.
`developers.google.com/search/` is Google's documentation.

`RESULTS_PAGES_EXTRA` takes two forms of entry:

- A host, such as `search.example.com`, covers every page on that host. It
  covers that host alone, so a `www.` form is an entry of its own.
- A host and a path, such as `example.com/search`, covers the path and the
  paths below it on that host.

An entry in any other form stops the service at start, and so does
`RESULTS_PAGES_EXTRA` with `REFUSE_RESULTS_PAGES` off. A name with letters
outside ASCII goes in its `xn--` form.

The service reads a URL as the browser does. The host is the one the browser
connects to, whatever port, user name or spelling the URL gives it. The path
is the one the browser asks for, with its dot segments removed. Hosts and
paths match in any case. Escapes in a path are not decoded.
