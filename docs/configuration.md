# Configuration

rynocrawl is configured with environment variables. The
[README](../README.md#quick-start) shows a complete `docker run` command.

Each numeric setting has the range its table gives. A value outside it, or one
that is not a whole number, stops the service at start with a line that names
the setting and what it takes. An empty setting is the same as an unset one,
which is how Compose writes an unset `${VAR}`.

`DATA_DIR` and `API_KEYS` are the exceptions. An empty `DATA_DIR` is the
process's working directory, which is `/` in the image. The service cannot
write there, and exits at start naming `DATA_DIR`. Leave it unset for `/data`.
An empty `API_KEYS` stops the service at start. A missing `${API_KEYS}` in a
Compose file therefore never leaves the API open. Leave `API_KEYS` out of the
environment for an API that takes no key.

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
- Set `API_KEYS` when anything but your own agents can reach the API's port.
  Without it, the API takes every caller. [API keys](#api-keys) says how.
- Search needs `SEARXNG_URL`. Without it, search answers 501
  `SEARCH_NOT_CONFIGURED` and the start line says that search is off. Scrape,
  map, crawl and browser sessions never use SearXNG.
- The `json` and `summary` formats need `EXTRACT_URL` and `EXTRACT_MODEL`.
  Without them, both formats answer 400 and a start line says they are off.
  [The json and summary formats](#the-json-and-summary-formats) says what the
  model is sent.
- Run the container with a restart policy. The service exits when its event
  loop stalls (`WATCHDOG_S`), and the policy starts it again.
- Run the container with an init: `docker run --init`, or `init: true` in
  Compose. A browser killed for not launching or closing leaves its processes
  to PID 1 to reap. Without an init, PID 1 is the service, which does not reap
  them. They stay as zombie entries until the container restarts.
- Run the container with a read-only root: `--read-only` and the tmpfs mounts
  of the README's command, or `read_only: true` and the same `tmpfs` list in
  Compose. The service's user, uid 10001, owns the browser's files. Without a
  read-only root, code running as that user could replace the browser the next
  launch starts.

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
container in Compose, from a release's image pinned by the digest its notes
give:

```yaml
services:
  rynocrawl:
    image: ghcr.io/packetpalantir/rynocrawl:0.3.1@sha256:<digest from the release notes>
    init: true
    restart: unless-stopped
    shm_size: 1g
    cap_drop: [ALL]
    cap_add: [NET_ADMIN, SETUID, SETGID, SETPCAP]
    security_opt: ["no-new-privileges:true"]
    read_only: true
    tmpfs:
      - /tmp:nosuid,size=512m
      - /home/camoufox/.cache/fontconfig:uid=10001,gid=10001,mode=0700,size=64m
      - /home/camoufox/.cache/camoufox/fontconfig:uid=10001,gid=10001,mode=0700,size=16m
    volumes: ["rynocrawl-data:/data"]
    environment:
      API_PORT: "3002"
      SEARXNG_URL: http://searxng.example:8080
      CAMOUFOX_TIMEZONE: Europe/London
    ports: ["127.0.0.1:3002:3002"]

volumes:
  rynocrawl-data:
```

To build the image from a checkout, replace the `image:` line with
`build: ./service`. The published image is for amd64 and arm64, and Docker
pulls the one for its host.

The image declares no `EXPOSE`, because `API_PORT` and `SESSION_PORT` have no
default. Publish the ports you set.

Every port, `HANDOFF_PORT` included, listens on IPv4 alone. A client that
reaches the container over IPv6 gets no answer. IPv6 in the container is for
its loads, which [the egress rules](#the-egress-rules) cover.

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
| TCP to `EXTRACT_URL`'s address and port | Allowed |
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

- `SEARXNG_URL` and `EXTRACT_URL` are resolved once, when the container
  starts. If either address changes, restart the container. If a host does
  not resolve at start, the container stops at the `rules` step. A setting
  that is unset has no exception.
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

When `SEARXNG_URL` or `EXTRACT_URL` is set, its host must resolve. `nft -c -f`
checks the printed rules, but `nft` needs `NET_ADMIN` even to check.

`EGRESS_RULES=off` runs the container without the rules. The entrypoint loads
none and the service does not check for them. Started as root, the entrypoint
still drops to uid 10001, so it still needs `SETUID`, `SETGID` and `SETPCAP`.
Started with `--user 10001`, it needs no capabilities.

### The browser's own requests

Firefox fetches its media plugins by itself, 20 to 50 seconds after a browser
starts on a new profile. Camoufox leaves this on, and so does rynocrawl. The
requests go straight from the browser to public hosts. Only the egress rules
see them, so `SESSION_DENY_DOMAINS` does not stop them. In a VNC handoff's
browser they go through the Guard:

| Host | For |
|---|---|
| `aus5.mozilla.org` | Firefox's list of plugin versions |
| `ciscobinary.openh264.org` | Cisco's OpenH264, about 590 kB |
| `update.googleapis.com` | A lookup of Google's Widevine. The plugin is not downloaded, because encrypted media is off |

With OpenH264 there, the headless browser lists H264 among its video codecs, as
a stock Firefox does. H264 calls carry no video. The plugin lands in the
profile under `/tmp`. Docker mounts a tmpfs with `noexec` unless told
otherwise, which keeps Firefox from loading it. A network that blocks these
hosts costs only the entry in the codec list.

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
| `API_KEYS` | none | | Keys the API requires, as space-separated `name:hash` entries. Unset, it requires none |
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

### API keys

With `API_KEYS` set, every request to the API needs a key, except `GET /` and
`HEAD /`. Unset, the API takes no key. Anyone who can reach its port can use
it.

To make a key and its hash:

```bash
key="$(openssl rand -hex 32)"
printf %s "$key" | sha256sum | cut -c1-64
```

On macOS, `shasum -a 256` takes the place of `sha256sum`. Give the key to the
caller. rynocrawl needs only the hash. Add it to `API_KEYS` as
`name:hash`, with a space between entries:

```bash
-e API_KEYS="hermes:<hash> openwebui:<hash>"
```

- The name is 1 to 32 lowercase letters, digits and hyphens, and starts with a
  letter or a digit. The hash is 64 hex digits.
- The environment holds the hashes alone. A copy of it gives away no key.
- A caller sends its key as `Authorization: Bearer <key>`, as Firecrawl's
  clients do. The scheme's case does not matter.
- `GET /` and `HEAD /` take no key, for the image's health check and outside
  monitors. They still need an allowed `Host` and no `Origin`. Without a key,
  `GET /` reports the service's health, version, limits and search alone.
  [API](api.md#get-) lists the fields a key adds.
- The gate checks the key first, before it reads the body. A request without
  a key in `API_KEYS` is a 401 `UNAUTHORIZED`.
  [API](api.md#refusals) lists what it says.
- A malformed entry stops the service at start. So do a name given twice, one
  key under two names, and an empty `API_KEYS`. The error names `API_KEYS`
  and the entry's place. It never quotes a hash.
- The start line says whether the API requires a key. It names the keys. No
  log line holds a key or a hash.
- `API_KEYS` is read at start. To revoke a key, remove its entry and restart
  the service. To rotate one, add the new key under a new name, move the
  caller to it, then remove the old entry.
- The keys cover the API alone. Browser sessions have tokens of their own, in
  `SESSION_CALLERS`.

The API speaks plain HTTP, so a key crosses the network in the clear. For a
caller on another network, put a TLS proxy in front of the API. A proxy that
passes its own name in `Host` needs that name in `API_HOSTS`. The MCP client
reads its key from a file, as [MCP client](../mcp/README.md#the-api-key)
describes.

## The json and summary formats

A scrape's `json` and `summary` formats are made by a model you run or rent,
through its OpenAI-compatible API. They are off until `EXTRACT_URL` is set.
[API](api.md#json-and-summary) describes the request and what the model is
given.

| Setting | Default | Range | Description |
|---|---|---|---|
| `EXTRACT_URL` | none | | The API's base URL, up to `/v1`, such as `http://192.0.2.10:8080/v1`. Unset, both formats are off |
| `EXTRACT_MODEL` | none | | The model name each call sends. Required with `EXTRACT_URL` |
| `EXTRACT_KEY_FILE` | none | | A file that holds the API's bearer key, for a provider that wants one |
| `EXTRACT_MAX_CHARS` | `100000` | 1000 to 10000000 | Most characters of the page the model is given. The rest is cut, at the end of a line |
| `EXTRACT_TIMEOUT_S` | `60` | 1 to 3600 | Seconds one call may take, and the longest wait for its turn |
| `EXTRACT_PER_MINUTE` | `6` | 0 or more | Calls a minute across the service. `0` disables this limit |
| `EXTRACT_PER_HOUR` | `60` | 0 or more | Calls an hour across the service. `0` disables this limit |

The service stops at start, naming the setting, when:

- `EXTRACT_URL` is not an `http` or `https` URL with a host
- `EXTRACT_URL` holds a user name or password
- `EXTRACT_URL` is set and `EXTRACT_MODEL` is not
- `EXTRACT_KEY_FILE` cannot be read by uid 10001, or holds anything but one
  line with the key

Each call is a `POST` to `EXTRACT_URL/chat/completions`. No redirect is
followed, so the key goes to that host alone. One call runs at a time. A
scrape that asks for both formats makes two calls. Both are counted before its
page loads. A slow scrape holds its place in both limits until its call is
made.

The key comes from a file. The browser runs with the service's environment,
so a key in an environment variable would be in every browser process. The
browser also runs as the same user as the service. A browser that a page took
over could still read the file. Use a key made for rynocrawl alone, with a
spend limit set at the provider.

The page's text goes to whichever model `EXTRACT_URL` names. A scrape that
sends a `Cookie` may load a signed-in page. That page's text goes to the model
too. With a cloud provider, the provider reads every page a caller asks
`json` or `summary` of.

A model on a private address, such as llama-server or Ollama on your own
network, is reached through the egress rules' exception for `EXTRACT_URL`. A
model on a public address needs no exception. From a container, a model on
the Docker host is at `host.docker.internal`, with
`--add-host host.docker.internal:host-gateway`.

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
| `cooling` | The site blocked rynocrawl within the last `BLOCK_COOLDOWN_S` seconds, or is held for the session it walled |

[API](api.md#refusals) shows how each endpoint answers a refusal.
`GET /` reports the Pacer under `pacer`: `minute` and `hour` are the pages
counted against each limit, `perMinute` and `perHour` the limits, with `0` for
no limit, and `cooling` maps each cooling site to its seconds left.

### Outcome lines

Each page load writes one log line, and so does each load the Pacer refuses:

```
outcome site=<site> result=<word> wall=<vendor|-> status=<n|-> via=<api|session|handoff> caller=<name> ms=<n>
```

| `result` | Meaning |
|---|---|
| `passed` | The page loaded |
| `cleared` | The page was a challenge that cleared within `CHALLENGE_WAIT_MS` |
| `walled` | The page was still a challenge after the wait |
| `timeout`, `error` | The load failed, ran out of its request's `timeout`, or a crawl or map reached its seconds and stopped it |
| `cancelled` | The caller disconnected, and the load was stopped |
| `gap`, `minute`, `hour`, `busy`, `cooling` | The Pacer refused the load |
| `handed` | A handoff ended with the page clear of the wall |
| `unsolved` | A handoff ended with the page still walled |
| `unanswered` | Nobody opened the handoff's link |

A refused load has `status=-` and `ms=0`. `wall` is a guess at the bot wall's
vendor from the page's headers, cookies and frames. The line carries no path,
query or page text.

A handoff writes one outcome line when it ends, with `via=handoff` and one of
the last three results. Its `ms` is the handoff's length. The VNC view's one
load of the page on its way in is logged with `via=handoff` too. Beside the
outcome line goes one handoff line, which the outcome line's pattern never
matches:

```
handoff site=<site> view=<live|vnc> end=<end> result=<word> caller=<name> wait_ms=<n> loads=<n> ms=<n>
```

`end` is the handoff's last state, such as `completed` or `expired`.
`wait_ms` is how long the link waited to be opened, or the whole handoff when
nobody opened it. `loads` counts the session's page loads during it.

A refusal names the site to the caller only when its name reads as no
instruction. Otherwise it says "the site".

## Browser

| Setting | Default | Range | Description |
|---|---|---|---|
| `CAMOUFOX_IDENTITY` | `preset:linux`, or `preset:macos` on a Mac | `preset:` or `synthetic:` and `linux`, `macos` or `windows` | Fingerprint source |
| `CAMOUFOX_LOCALE` | `en-US` | | Browser language |
| `CAMOUFOX_TIMEZONE` | `America/New_York` | | Browser time zone |
| `CHALLENGE_WAIT_MS` | `15000` | 0 to 3600000 | How long a "checking your browser" page may take to clear |
| `SETTLE_MS` | `3000` | 0 to 3600000 | Longest wait for the network to go quiet after a page loads. `0` skips it |
| `MAX_CONCURRENT_PAGES` | `3` | 1 to 100 | API pages open at once |
| `RECYCLE_AFTER` | `200` | 0 or more | Pages loaded before the browser restarts. `0` never restarts it for age |
| `RELAUNCH_STUCK` | `false` | `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off` | `true` restarts a browser that runs and loads nothing |
| `LAUNCH_S` | `60` | 5 to 3600 | Seconds the browser has to launch |
| `BLOCK_IMAGES` | `false` | `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off` | `true` skips downloading images |

`preset:<os>` selects a fingerprint captured from a real computer and keeps it
in `/data`, so the browser presents the same machine after every restart.
`synthetic:<os>` generates a new fingerprint each time the browser starts. A
VNC handoff's browser presents the same one. The service draws it before the
launch, so Camoufox logs a `LeakWarning` for a fingerprint passed in at each
start.

Unset, the identity follows the machine whose TCP handshake a site sees. On a
Linux host, the container's own network stack makes the handshake. The
identity is `preset:linux`. On a Mac, the Docker VM opens each of the
container's connections again from macOS. A site sees the Mac's own
handshake, so the identity is `preset:macos`.

The service knows a Mac's VM by two signs:

- OrbStack's kernel, by its name, on an Intel Mac or Apple Silicon.
- An Apple CPU in a VM. In an arm64 container, `/proc/cpuinfo` names Apple
  as the CPU's implementer. In an amd64 container under Rosetta, it names
  `VirtualApple`. This covers Docker Desktop and Colima on Apple Silicon.
  Both signs are checked under OrbStack only.

Asahi Linux runs on Apple hardware with no VM, so its kernel gets
`preset:linux`. Docker Desktop on an Intel Mac shows neither sign, so it is
not detected. Its VM still opens connections from macOS. Set
`CAMOUFOX_IDENTITY=preset:macos` there. A Linux VM on Apple Silicon whose
network forwards packets, such as UTM's shared network, makes a Linux
handshake and is still detected as a Mac. Set
`CAMOUFOX_IDENTITY=preset:linux` there. When the service starts, its log
names the identity and why. A `CAMOUFOX_IDENTITY` you set always wins.

A preset's screen, less its taskbar, holds the browser's window of 1280 by
806. A page reads both, and no desktop has a window larger than its screen.

A macOS preset also names a GPU that fits the container's CPU. Firefox on a Mac
offers WebGPU on Apple Silicon alone. A page can also read the CPU from the
NaN a float holds.

- On arm64, the service draws from the presets of Macs with Apple Silicon,
  whose GPU is Apple's. A page in a secure context finds `navigator.gpu`.
- On x86_64, it draws from the presets of Intel Macs, whose GPU is Intel's or
  AMD's. A page finds no `navigator.gpu`. An amd64 container under Rosetta on
  Apple Silicon is x86_64 too.

A preset kept in `/data` that does not fit is drawn again when the browser
starts, and written back. The log says why: its screen and the window, or its
GPU and the CPU.

A macOS identity's canvas reads back random pixels in the container, so two
reads of one canvas differ. This is not measured against real sites. Its
text is set in a Mac's fonts. Camoufox's browser carries font files for each
system. A macOS identity renders with the macOS ones. The container's own
fonts are out of its reach.

On an arm64 host, a Linux identity reports `Linux x86_64` in its user agent,
`navigator.platform` and `navigator.oscpu`. Firefox on Linux reports the same
on any CPU. A page that tests the CPU's floating point finds ARM, as it would
in Firefox on that machine. A macOS identity reports `MacIntel`, as Firefox
does on Apple Silicon.

With a Linux identity, a canvas reads back the pixels the browser drew, the
same on every read, as in Firefox. A `macos` or `windows` identity reads back
random pixels, because its drawing would show the Linux machine under it. A
page can tell that from Firefox, where two reads of one canvas agree.

A page gets no WebGL, whichever identity is set. The browser is launched with
WebGL off and loads no graphics driver. A page that asks is told "WebGL is
currently disabled." Camoufox logs a `LeakWarning` about it each time the
browser starts, because most desktop browsers have WebGL.

`CAMOUFOX_TIMEZONE` is the time zone a page reads. Set it to the zone of the
address your page loads leave from. The service looks nothing up to find it.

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

A browser can keep running and stop loading pages, so that every load times
out until it is restarted. With `RELAUNCH_STUCK` on, the service checks the
browser when API loads of three different sites have timed out with no other
result between them. A load counts once it has had 10 seconds. The check has
the browser load a page the service answers itself, so nothing leaves the
container. If that page does not load within 10 seconds, the browser is
relaunched once no load and no session is using it. If it loads, the browser
stays, and the log says `the sites are slow, or the exit is down`. One site
that never answers starts no check, however often it is loaded.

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
whichever ends first. A crawl's patterns, and the wait for their worker, end
at `CRAWL_MAX_S` too. A map's loads end at `MAP_MAX_S`. `GET /` reports the
longest wait for a turn as `limits.queueS`. [GET /](api.md#get-) describes
`limits.loadS`.

A page over `PAGE_MAX_BYTES` is refused before its HTML leaves the browser.
A PDF, JSON or text response is refused unread when its `Content-Length`, or
the bytes it sent on the network, are over `FILE_MAX_BYTES`. Both count a
compressed response as it was sent. The browser's automation keeps a
response's body up to 10 MB as it crossed the network. A larger PDF, and one
sent compressed, is read from the browser's PDF viewer, which holds the same
load's bytes. The viewer says the PDF's unpacked length first, and a PDF over
`FILE_MAX_BYTES` is refused before any of it leaves the browser.

A plain-text or JSON response over those 10 MB, or sent compressed, is read
from the document the browser made of it, in the same load. The text is the
response's own, with a CR LF or a lone CR read as an LF and a byte order mark
dropped. Its length unpacked is measured in the browser, and one over
`FILE_MAX_BYTES` is refused there. The browser holds no exact copy of an XML
response, or of text in an encoding other than UTF-8 and windows-1252. One of
those over 10 MB as sent is a 422 `FILE_UNREADABLE` that says so. One sent
compressed is measured unpacked by the browser's own count before it is
read. One over `FILE_MAX_BYTES`, or one the browser cannot count, is refused
unread.

A download is cancelled as soon as its file passes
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

`SESSION_ACTION_MAX_S` sets how much one `type_secret` may type: 333
characters at 140, and 66 at its floor of 100, since typing goes at a
person's pace beside the action's other steps. `type` types up to 200
characters and pastes longer text, up to 2000. With a lower
`SESSION_ACTION_MAX_S`, `type` also refuses text of up to 200 characters that
it cannot type in time. Every session reply carries the limits in force under
`limits`, and the MCP client waits by them.

An entry in `SESSION_CALLERS` that cannot be parsed is logged and skipped.
Connections from outside `SESSION_SOURCES` are refused.
[Browser sessions](browser-sessions.md) explains how to issue tokens and how
the limits apply.

## The handoff

A handoff gives a person a session's page to finish in their own browser.
[Browser sessions](browser-sessions.md#handing-a-session-to-a-person) says how
an agent asks for one and who may open it.

| Setting | Default | Range | Description |
|---|---|---|---|
| `HANDOFF_PORT` | off | 1 to 65535 | Port a person's browser opens a handoff on |
| `HANDOFF_URL` | none | | The https address the link points at, such as `https://192.0.2.10:3011` |
| `HANDOFF_SOURCES` | none | | Space-separated addresses and networks people's devices connect from |
| `HANDOFF_CALLERS` | none | | Space-separated names of the `SESSION_CALLERS` tokens that may ask for a handoff |
| `HANDOFF_TLS` | `on` | | Whether the port speaks TLS |
| `HANDOFF_TLS_CERT` | none | | A PEM certificate for the port to serve |
| `HANDOFF_TLS_KEY` | none | | The PEM private key of `HANDOFF_TLS_CERT` |
| `HANDOFF_OPEN_S` | `600` | 10 to 86400 | Seconds a link waits to be opened |
| `HANDOFF_IDLE_S` | `180` | 10 to 86400 | Seconds an open handoff lasts with no click, key or move |
| `HANDOFF_TTL_S` | `900` | 30 to 86400 | Longest a handoff lasts, from the request to its end |
| `HANDOFF_GRACE_S` | `90` | 0 to 600 | Seconds a walled site waits for its session's handoff. 0 turns the wait off |
| `HANDOFF_VNC` | `off` | | Offer the VNC view. The `-vnc` image only |
| `HANDOFF_VNC_MAX` | `1` | 1 to 4 | VNC handoffs open at once |
| `HANDOFF_BROWSE_POSTS` | `off` | | Let a person's own form posts through in a browse session's handoff |

`HANDOFF_PORT` turns the handoff on. It needs `HANDOFF_URL`, `HANDOFF_SOURCES`
and `HANDOFF_CALLERS`, and the service exits at start naming the one that is
missing. A name in `HANDOFF_CALLERS` that `SESSION_CALLERS` does not give is
logged as a warning. The service listens on the port only while a handoff is
live, and closes it after the last one ends. Publish it as you publish
`SESSION_PORT`.

`HANDOFF_URL` is the address a person's browser opens, and it takes https.
The handoff's cookie is `Secure`, and a browser sends one over https alone.
Every request to the port must name `HANDOFF_URL`'s host and port in its
`Host` header. Every POST and WebSocket must carry `HANDOFF_URL` as its
`Origin`.

`HANDOFF_SOURCES` names the devices people open links on. Leave every agent's
address out of it. The service exits at start when it overlaps
`UNATTENDED_CALLERS`.

### The port's certificate

With `HANDOFF_TLS_CERT` and `HANDOFF_TLS_KEY` unset, the service makes a
certificate for `HANDOFF_URL`'s host. It signs it with a certificate authority
it makes at the same time, which can sign for that host alone. Both
certificates are kept in `/data/handoff-tls`, and the authority's private key
is never written to a file. Each device a person opens links on trusts the
authority once:

1. Copy the authority's certificate out of the container:

   ```bash
   docker cp rynocrawl:/data/handoff-tls/ca.pem handoff-ca.pem
   ```

2. Print its fingerprint:

   ```bash
   docker exec -u 10001 rynocrawl python -I /app/service.py --handoff-cert
   ```

3. Add `handoff-ca.pem` to the device's trusted authorities, and check its
   fingerprint against the one printed. Each handoff request's reply carries
   the same fingerprint.

On a Mac, adding the certificate to a keychain does not trust it. Trust it
for every use, then restart the browser, which keeps a refused certificate
until it restarts. Safari and Chrome both read the Mac's trust settings:

```bash
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain handoff-ca.pem
```

In Keychain Access the same setting is the certificate's Trust section, with
When using this certificate set to Always Trust.

The service makes a new authority when `HANDOFF_URL`'s host changes, or when
under 30 days are left on either certificate. Each device then trusts the new
one.

`HANDOFF_TLS_CERT` and `HANDOFF_TLS_KEY` take a certificate and key of your
own, both or neither. The service exits at start when it cannot read one. Each
device must already trust the authority that signed it. The handoff's reply
then carries no fingerprint.

`HANDOFF_TLS=off` is for a TLS proxy on the same host. The port then speaks
plain HTTP, `HANDOFF_URL` is the proxy's https address, and `HANDOFF_SOURCES`
names the proxy. It is refused with `HANDOFF_TLS_CERT`, and with
`HANDOFF_BROWSE_POSTS=on`.

### The grace on a walled site

When a site walls a session whose token is in `HANDOFF_CALLERS`, on a service
with `HANDOFF_PORT` set, the Pacer holds the site for that session alone for
`HANDOFF_GRACE_S`. Every other load
of the site is refused as cooling meanwhile. A handoff asked for in that time
holds the site until it ends. One asked for later, with the wall still on the
page, holds the site too, unless it is held for another session by then. A
handoff that leaves the page clear of the wall
frees the site with no cooldown. Any other end starts the site's
`BLOCK_COOLDOWN_S`. After a grace, the site gets no other until the
cooldown that was to follow it has passed, served or not. A wall in that time
starts the cooldown at once. So does a 429 or a 503 that does not say it is a
challenge, since a person cannot get past a rate limit or a site that is down.

Such a session can also take the grace late, on a site that is cooling after
another load's wall, such as a scrape's. The site must not have had its grace
in that time.

1. The session gets one load of the site, from any action. A load a person
   makes during a handoff does not count, and is refused.
2. When that load meets the wall, the Pacer holds the site for the session for
   `HANDOFF_GRACE_S` from then. The session loads nothing more of the site
   until it asks for a handoff. With no handoff, a full `BLOCK_COOLDOWN_S`
   starts at the end of the grace.
3. When that load fails, the site is held for no one, and the cooldown it was
   in goes on.
4. When that load meets no wall, the site is freed with no cooldown. A load the
   site sends on to another site counts as one.

`HANDOFF_GRACE_S=0` turns this off too.

### The -vnc image

The VNC view gives a person their own pointer, for a challenge that scores
movement or wants something dragged. It runs in a variant of the image built
with a build argument. Releases publish the default image alone, so build the
variant from a checkout:

```bash
docker build --build-arg VNC=on -t rynocrawl:vnc service/
```

The variant adds TigerVNC's X server, noVNC and the browser policies a person
at the VNC view works under. It is about 224 MB larger. Set `HANDOFF_VNC=on`
in it to offer the view. In the default image, `HANDOFF_VNC=on` stops the
service at start, naming what the image lacks.

Each open VNC handoff runs an X server and a second browser, about half a
gigabyte, so `HANDOFF_VNC_MAX` caps them. One starts only while the container
has 900 MB of memory free. The
[README](../README.md#licence-and-credits) lists the variant's licences.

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

A site's jar holds its cookies and up to 256 KB of its pages' localStorage,
where a site may keep a consent choice or its bot wall's mark. Past 256 KB the
largest items are dropped first. Those are a page's caches, such as a wiki's
copy of its own scripts. The service logs a jar's first cut. An account's jar
keeps its localStorage whole.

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
