# rynocrawl

A self-hosted browser tier that answers Firecrawl's API. It loads pages in
Camoufox, a Firefox build that presents one consistent, real-looking
fingerprint, so it gets past most bot walls. It also lets an agent drive a
browser session: click, type, scroll. Every load leaves from one address with
one identity, so the service paces itself like one returning visitor rather
than a fleet of robots.

| Path | What it is |
|---|---|
| `service/` | The service: `service.py`, which starts it, its `Dockerfile` and `install.sh`, and `requirements.txt`, every wheel pinned by sha256 |
| `service/rynocrawl/` | The service's code, a module per job: `browser`, `pacing`, `loading`, `guard`, the session modules, the API's, and `main`. The package docstring describes the whole |
| `tests/session_test.py` | The session API's tests, run inside the image with no network |
| `tests/api_test.py` | The `/v2` API's tests, the same way, with a stub SearXNG |
| `mcp/` | An MCP client for it: search, scrape, map and crawl plus the `browser_*` tools, stdlib only. See `mcp/README.md` |

## What it serves

Each face is on its own port. The API and sessions are off until their port is
set; `PORT` is always on, 3000 by default.

| Port (setting) | What | Who calls it |
|---|---|---|
| `API_PORT` | Firecrawl's `/v2` scrape, search, map and a small synchronous crawl, in Firecrawl's field names and replies. Public pages only. Search goes to SearXNG | anything that speaks Firecrawl's API: its SDKs, agents, the MCP client here |
| `SESSION_PORT` | Browser sessions over TLS 1.3 with a self-signed key that clients pin, and a bearer token per caller | agents that have to interact with a page |
| `PORT` | The `POST /scrape` and `GET /health` of Firecrawl's playwright-service, for a self-hosted Firecrawl that wants this as its browser | a Firecrawl API, if you run one |

The `/v2` fields were checked against self-hosted Firecrawl 2.11.900 and
against what the `firecrawl-py` 4.17.0 SDK sends. Firecrawl's hosted-only
endpoints (extract, agent, research, monitor) and scrape's page `actions` are
not offered. Crawl answers synchronously with every page it loaded, at most
`CRAWL_MAX_PAGES`, rather than returning a job id to poll; `GET
/v2/crawl/<id>` says so with a 404.

The markdown is made here: BeautifulSoup cleans the rendered page and
markdownify converts it. With `onlyMainContent` (the default) the page's
`main`, else its only `article`, is kept and navigation, asides, small forms
and consent banners go. Hidden elements always go, because text a reader
cannot see is where instructions for a model hide. Phrases aimed at an AI
reader are flagged in the reply, and cut for callers in `UNATTENDED_CALLERS`.
PDFs are read with pypdf from the bytes of the same load.

## Run it

```bash
docker build -t rynocrawl service/
docker run -d --name rynocrawl --init --shm-size 1g \
  --security-opt no-new-privileges:true \
  -v rynocrawl-data:/data --tmpfs /tmp:nosuid,size=512m \
  -e API_PORT=3002 -e SEARXNG_URL=http://searxng.example:8080 \
  -e CAMOUFOX_TIMEZONE=Europe/London \
  -p 3002:3002 rynocrawl
```

The build downloads the browser and runs a smoke test, so a missing library
fails the build rather than the first request. `/data` holds the identity, the
cookie jars and the session port's key; keep it on a volume, or every restart
is a new machine to every site and a new key to every client.

To add sessions, set `SESSION_PORT`, `SESSION_CALLERS` and `SESSION_SOURCES`,
publish the port, and read the key's pin for the clients:

```bash
# a caller's token, and the sha256 SESSION_CALLERS holds for it
token="$(openssl rand -hex 32)"
printf %s "$token" | sha256sum | cut -c1-64

# the pin clients check, read inside the container, never off the network;
# the key is made the first time the service starts with SESSION_PORT set
docker exec rynocrawl python -I /app/service.py --tls-pin
```

## Settings

All from the environment. Only `SEARXNG_URL` has no default, and the service
refuses to start the API without it.

| Setting | Default | What |
|---|---|---|
| `API_PORT` | off | the `/v2` API |
| `SEARXNG_URL` | none, required with `API_PORT` | the SearXNG instance search asks, with `format=json` enabled. Each request carries the caller's address in `X-Forwarded-For`; point it at an address that keeps the header if a limiter there should see who asked. A limiter's 429 is passed back with its reason |
| `UNATTENDED_CALLERS` | none | networks whose callers no human watches; text that reads as a prompt injection is cut from their pages, not only flagged |
| `CRAWL_MAX_PAGES`, `CRAWL_MAX_S` | 10, 300 | a crawl's most pages and seconds |
| `MAP_MAX_LOADS`, `MAP_MAX_S` | 6, 100 | a map's most robots.txt and sitemap loads, and seconds |
| `SESSION_PORT` | off | the session API |
| `SESSION_CALLERS` | none | `name:mode:sha256` per caller, space separated. `act` may submit forms and type secrets; `browse` sends nothing but reads. A malformed entry is logged and left out |
| `SESSION_SOURCES` | none | networks a session caller may connect from; anything else is refused |
| `SESSION_DENY_DOMAINS` | none | names a session or API load may never reach, with their subdomains: your own domains |
| `SESSION_DENY_ADDRS` | none | public addresses it may never reach, such as your own exit |
| `SESSION_IDLE_S`, `SESSION_MAX_S`, `SESSION_MAX_TABS`, `SESSION_NAV_TIMEOUT_MS` | 300, 1800, 4, 30000 | a session's limits |
| `CAMOUFOX_IDENTITY` | `preset:windows` | `preset:<os>` keeps one fingerprint captured from a real device in `/data`; `synthetic:<os>` makes one per launch |
| `CAMOUFOX_LOCALE`, `CAMOUFOX_TIMEZONE` | `en-US`, `America/New_York` | set them to match where the exit address is; a mismatch is a tell |
| `SITE_GAP_MIN_MS`, `SITE_GAP_MAX_MS` | 3000, 9000 | a random gap between loads of one site, drawn fresh each time |
| `GLOBAL_PER_MINUTE` | 20 | loads a minute across every site |
| `GLOBAL_PER_HOUR` | 120 | loads an hour across every site, the ceiling on a long run; 0 turns it off |
| `BLOCK_COOLDOWN_S` | 900 | how long a site that still reads as blocked is left alone |
| `MAX_QUEUE_MS` | 60000 | a request that would wait longer is answered 429 at once |
| `CHALLENGE_WAIT_MS`, `SETTLE_MS` | 15000, 3000 | how long a bot wall's challenge may take to clear, and the settle after load |
| `MAX_CONCURRENT_PAGES`, `RECYCLE_AFTER` | 3, 200 | pages at once, and loads before the browser is restarted |
| `BLOCK_IMAGES` | `false` | skip images |
| `PORT`, `DATA_DIR` | 3000, `/data` | the playwright-service face, and where state is kept |

Private addresses are refused on the API and in sessions by the Guard, a
SOCKS5 proxy inside the process that resolves each name itself and connects to
the address it checked. `/scrape` on `PORT` has no guard: its caller decides
what to load.

## Tests

```bash
# the MCP client, against a fake API on 127.0.0.1
python3 -I mcp/test_server.py

# the service, inside its image, with no network and the fixture names on loopback
docker build -t rynocrawl-test service/
for t in tests/session_test.py tests/api_test.py; do
  docker run --rm -i --network none --shm-size 1g --memory 2g \
    --add-host site.test:127.0.0.1 --add-host other.test:127.0.0.1 \
    --add-host inside.test:127.0.0.1 --add-host denied.test:127.0.0.1 \
    rynocrawl-test python -I - < "$t" || break
done
```

No test loads a real site or searches for real. Every page the service tests
drive is a server on 127.0.0.1 inside the container, and search goes to a
stub. `ONLY=<part of a test's name>` runs only the tests whose names contain
it, and `SERVICE_FILE=<path>` tests the package beside that copy of
`service.py` rather than the image's `/app/service.py`.

## CI

Forgejo Actions, on any runner that offers the `docker` label, which is
Forgejo runner's default: Docker per job and the internet. No job needs the
Docker socket. Each job names its own image by digest, so the runner's image
is never used: the gate and the audit run on uv's
`ghcr.io/astral-sh/uv:<version>-python3.13-trixie`, the `service` job on the
Dockerfile's base.

| Workflow | When | What fails it |
|---|---|---|
| `.forgejo/workflows/quality.yml`, job `gate` | every push to `main`, every PR into it | a secret in a new commit (gitleaks); a ruff finding; a file that `ruff format` would change; a Semgrep finding; a mypy error; hadolint at warning level; a known vulnerability the change adds to `requirements.txt` (osv-scanner); the `service` job's image not being the Dockerfile's base; a failing MCP test |
| `.forgejo/workflows/quality.yml`, job `service` | the same | `service/install.sh` failing on the base image; the smoke, session or API tests failing |
| `.forgejo/workflows/audit.yml` | Mondays 11:17 UTC, or by hand | any known vulnerability in `requirements.txt` on `main` |

ruff, the format check, Semgrep and mypy judge the whole tree, and each is
handed the tracked files by name, so an exclude in a config cannot drop a
file. gitleaks and osv-scanner judge what the change adds, against the commit
before the push (or a PR's merge base). Run `uv run ruff format` before
committing. The commit that formatted the tree is in `.git-blame-ignore-revs`;
`git config blame.ignoreRevsFile .git-blame-ignore-revs` makes local blame
skip it too.

No finding is silenced on its line: ruff runs with `--ignore-noqa` and Semgrep
with `--disable-nosem`. An accepted ruff finding is a per-file-ignore in
`pyproject.toml` with its reason, and a Semgrep rule that is off is named in
`quality.yml` with its reason. mypy checks against the service's own
libraries: the gate installs `service/requirements.txt` into a venv of its own
and runs `uv run mypy --python-executable <that venv's python>`. Its wheels are
x86_64 Linux only, so elsewhere install the same versions without the hashes.

The Python tools are locked in `uv.lock` (`uv sync --group dev`);
gitleaks, hadolint, osv-scanner and a snapshot of the open Semgrep rules are
fetched by version and checked by sha256. Settings: ruff and mypy in
`pyproject.toml`, hadolint in `.hadolint.yaml`, accepted advisories in
`osv-scanner.toml` with an `effectiveUntil` date. A check whose tool did not run to the end (a crash,
a failed download, a config it cannot read) fails the run too, and the report
lists it apart from findings.

The `service` job tests the service in its own runtime without building the
image, since a job has no Docker socket. It runs on the Dockerfile's base image
by the same digest (the gate checks they match), installs with
`service/install.sh` as the Dockerfile does, and runs the tests as `camoufox`
with `SERVICE_FILE` pointing at the checkout. A job cannot drop its network
either, so in place of `--network none`, once the installs are done, `/etc/hosts`
puts the four fixture names on 127.0.0.1, the resolver points at nothing, and
the job proves no other name resolves before a test starts. Every page load
goes through the service's Guard, and the tests refuse, and fail on, any address
the service's own check would let through.

Renovate opens PRs here, and CI judges them like any other. `renovate.json`
limits it to digest refreshes of the `python:3.13-slim-bookworm` base image,
in the Dockerfile and the `service` job alike, digest refreshes of the uv
image the gate and the audit run on, and the weekly `uv.lock` refresh of the
CI tools. A new uv is a hand bump in both workflows, and the image's uv must
be no older than whichever uv last wrote `uv.lock`, or `uv sync --locked`
can refuse it. `requirements.txt` stays a
hand re-lock: Renovate's `pip_requirements` manager cannot read the one-line
`--hash` form, and its hash rewrite would list every platform's wheels. A new
CPython minor is off for the same reason: the lock is cp313 wheels.

## Re-locking requirements.txt

Every package is pinned to the one Linux wheel pip installs on Python 3.13
slim-bookworm, by sha256. To re-lock: resolve `camoufox==<v>` and `aiohttp`
with `uv pip compile` for Python 3.13, download those versions with
`pip download --only-binary=:all: --python-version 3.13` for the manylinux
x86_64 platforms, and hash the wheels it picks. Run the session tests after
any Camoufox or Playwright bump: they pin the undocumented `aria-ref=`
selector and `aria_snapshot(mode="ai")`.
