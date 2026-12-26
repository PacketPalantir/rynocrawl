# Developing rynocrawl

To run the service, see the [README](../README.md).

## Layout

| Path | Contents |
|---|---|
| `service/` | `service.py` (the entry point), `worker_main.py` (the worker process), `entrypoint.sh` (the image's entrypoint), `Dockerfile`, `install.sh`, `requirements.in` and the `requirements.txt` made from it, and `browser.lock`. For the `-vnc` image, `novnc.lock` and `vnc-policies.json` |
| `service/rynocrawl/` | The service code, one module per job, and `trafilatura-LICENSE.txt`, the licence for the parts of `boilerplate.py` taken from Trafilatura |
| `tests/` | The service tests and `harness.py`, which they share. `run.sh` runs one test file in the image, `image-check.sh` checks a built image as CI's image job does, `parts.py` splits the test files between CI jobs, `doc_pages.py` holds the documentation pages `content_test.py` converts, and `bench.py` is the [bench](#bench) |
| `setup_server.py` | The command that lets agents on this machine or another one use the service `compose.yaml` runs. `compose.agent.yaml` publishes the ports they need |
| `mcp/` | The MCP client: `server.py` (the entry point in a checkout), `pyproject.toml` (which lets `uvx` install it), the `rynocrawl_mcp/` package, its tests and its [README](../mcp/README.md) |
| `docs/` | Configuration, API and browser session guides, and this page |
| `CHANGELOG.md` | Each release's notes, newest first |
| `ci/` | The checks that the workflows run, one script for each step, `tools.env`, which pins the tools they download, and `relock.py`, which writes `service/requirements.txt` |
| `.github/workflow-diffs/` | How the two copies of each workflow differ, and `check.py`, which checks it |

The docstring in `service/rynocrawl/__init__.py` names the two ports and the
constraints that span modules.

## Tests

The service tests run inside the image with networking disabled. Every page
they load comes from a test server on 127.0.0.1, and searches go to a stub.

Build the test image from the checkout:

```bash
docker build --platform linux/amd64 -t rynocrawl-test:base service/
```

Then run the tests:

```bash
# the MCP client, against a fake API on 127.0.0.1
python3 -I mcp/test_server.py

# one service test file, inside the image
tests/run.sh . tests/api_test.py
tests/run.sh . tests/session_test.py ONLY=browse LOG=INFO

# the image's egress rules, on the Docker host
python3 -I tests/egress_test.py

# a built image, as CI's image job checks it, on the Docker host
tests/image-check.sh rynocrawl-test:base

# the image's vulnerability scan alone
tests/image-check.sh --scan-only rynocrawl-test:base

# the VNC view, in the -vnc image
docker build --platform linux/amd64 --build-arg VNC=on -t rynocrawl-test:vnc service/
IMAGE=rynocrawl-test:vnc MEMORY=3g tests/run.sh . tests/vnc_test.py

# the arm64 image, natively on an arm64 host such as an Apple Silicon Mac
docker build --platform linux/arm64 -t rynocrawl-test:arm64 service/
PLATFORM=linux/arm64 IMAGE=rynocrawl-test:arm64 tests/run.sh . tests/api_test.py
```

| File | Tests |
|---|---|
| `tests/api_test.py` | The `/v2` API, with a stub SearXNG |
| `tests/clipboard_test.py` | A session's own clipboard: how the service copies, cuts and pastes, and the copies it refuses |
| `tests/content_test.py` | Hidden text, text too faint or too small to read, a phrase split across lines, the scan of links and attributes, the service's own wording in errors, how the main content is chosen and page furniture such as navigation is removed, open shadow roots, how code, tables, superscripts and addresses are written as Markdown, and a slow PDF |
| `tests/engines_test.py` | The refusal of search engines' results pages, in the API and in sessions |
| `tests/extract_test.py` | The `json` and `summary` formats against a fake model API: the settings, the request body's validation, what each call sends, the delimited block that holds the page's text, the scan of the model's output, failures, the cut at `EXTRACT_MAX_CHARS`, the limits on model calls, and that a `$ref` fetches nothing |
| `tests/fingerprint_test.py` | The browser's fingerprint is internally consistent |
| `tests/gate_test.py` | The API's gate and its keys, `GET /`, `--health`, the entry point and the watchdog |
| `tests/grace_test.py` | The rate limiter (the Pacer): how it reserves a site after a block, giving one session exclusive access for `HANDOFF_GRACE_S` or a handoff. Also the handoff's log lines |
| `tests/guard_test.py` | The service's SOCKS5 proxy (the Guard), which checks every address: its deny file, its resolver threads and its byte budget |
| `tests/handoff_test.py` | The handoff's settings and its view interface |
| `tests/handoff_door_test.py` | A handoff from start to end, its port, its certificate and the session API's two handoff calls |
| `tests/headers_test.py` | A scrape's `headers`: the three it takes, the 400 for any other, and where `Cookie` and `Accept-Language` go |
| `tests/input_test.py` | Where in its target an agent's click lands, and the timing of typed keys |
| `tests/limits_test.py` | Settings at their edge values, a crawl's and a map's deadlines, a load that gets no page slot, and the checks on text a site wrote before it reaches the log or an unattended caller |
| `tests/live_test.py` | The handoff's live view |
| `tests/load_test.py` | The request's deadline, the conversion queue, a caller that disconnects, the size limits and file bounds, the Pacer and what it gives back for a load that never started, a browser that will not launch or close, the browser's relaunch, and the load path's log lines |
| `tests/logs_test.py` | No log line carries a URL's user name or password |
| `tests/map_test.py` | Map, crawl, the worker process and the public suffix list |
| `tests/pdf_test.py` | A PDF that is compressed, or over the 10 MB the browser's automation keeps: read from the viewer with no second request, refused when it is over `FILE_MAX_BYTES` unpacked, and still behind the Guard |
| `tests/recovery_test.py` | Recovery after the browser or Playwright's driver is killed, the 410 that a session open in it answers, and the check and relaunch of a browser that loads nothing |
| `tests/session_test.py` | Browser sessions |
| `tests/session_many_test.py` | Several sessions per token, and what a session's replies may carry |
| `tests/setup_server_test.py` | `setup_server.py` and the MCP client's `connect` against the real service. `tests/bin/docker` and `compose_stand_in.py` stand in for Docker, which the image does not have |
| `tests/text_test.py` | A text or JSON response that is compressed, or over the 10 MB the browser's automation keeps: read from the browser's document with no second request, and refused when it is over `FILE_MAX_BYTES` unpacked. Compressed XML, whose unpacked size the browser reports, a 422 where the browser holds no exact copy, the charset a response names, a byte order mark, and feeds and other text types that the browser downloads |
| `tests/urls_test.py` | A URL whose host the browser and Python read differently, in the API and in sessions |
| `tests/vnc_test.py` | The handoff's VNC view, its headed browser and the session's move into it and back. In the default image, only the tests that need no X server run |
| `tests/egress_test.py` | The entrypoint, its egress rules and the drop to uid 10001 |

`tests/run.sh <checkout> <test file> [NAME=value ...]` runs one test file in
the image:

- It mounts the checkout read-only at `/src` and runs the test file there, as
  `python -I /src/tests/<name>_test.py`.
- The container runs with `--network none` and `NET_ADMIN`. `site.test`,
  `other.test`, `inside.test` and `denied.test`, the four fixture names,
  resolve to 127.0.0.1.
- It runs at most `MAX_RUNNING` `rc-test-*` containers at once, 3 by default,
  from any checkout, and waits for a free slot.
- Each `NAME=value` is set in the test's environment. The exit status is the
  test's.

| Variable | Read by | Effect |
|---|---|---|
| `ONLY=<text>` | The test files | Runs only the tests whose names contain the text |
| `LOG=<level>` | The test files `run.sh` runs | Sets the service's log level, `WARNING` by default |
| `IMAGE` | `run.sh` | The image to use, `rynocrawl-test:base` by default |
| `PLATFORM` | `run.sh`, `egress_test.py`, `image-check.sh` | The platform to run the image as, and to build it for: `linux/amd64` by default, or `linux/arm64` |
| `MEMORY` | `run.sh` | The container's memory, `2g` by default |
| `MAX_RUNNING` | `run.sh`, `egress_test.py`, `image-check.sh` | How many `rc-test-*` containers may run at once, 3 by default |
| `EGRESS_IMAGE` | `egress_test.py` | The image to test. Unset, it builds one from the checkout |
| `STEPS` | `image-check.sh` | The steps to run: any of `proofs`, `tests`, `egress`, `compose` and `scan`. All five by default, or all but `egress` and `compose` with `VNC=on` |
| `VNC` | `image-check.sh` | `on` builds and checks the `-vnc` image. `off` by default |

Pass `ONLY` and `LOG` to `run.sh` as arguments. Set every other variable in the
script's own environment, and `ONLY` too for `egress_test.py`.
`image-check.sh` passes `PLATFORM` on to `egress_test.py`. Given an image, it
takes an unset `PLATFORM` from the image, and refuses a `PLATFORM` that does
not match it.

`run.sh` sets `SERVICE_FILE`, so the test runs the checkout's code. Rebuild the
image only after a change to a file that the image uses from its own copy:
`install.sh`, `requirements.txt`, `browser.lock`, the `Dockerfile`,
`entrypoint.sh`, or `egress.py`, from which the entrypoint loads the rules. The
`-vnc` image also uses its own copy of `novnc.lock` and `vnc-policies.json`.

`egress_test.py` runs on the Docker host, because it starts containers. It
builds an image from the checkout's `service/`, unless `EGRESS_IMAGE` names
one. The containers run on a Docker network created with `--internal`, which
has no way out.

A new test file is named `tests/<name>_test.py` and imports
`tests/harness.py`: `load_service(settings)`, `Fixture`, `Outcomes`, `expect`
and `run(tests, app, fx)`. CI runs every `tests/*_test.py` except those that
`NOT_IN_CI` in `quality.yml` names, so a new file needs no workflow change.

## Bench

`tests/bench.py` is a latency and soak bench, run by hand. Its name does not
end in `_test.py`, so CI does not run it. It loads no real site: it serves
fixture pages on 127.0.0.1 and runs in the test image through `run.sh`, as a
test file does.

It measures:

- p50, p95 and p99 latency for a scrape as markdown and as HTML, a map from a
  sitemap, and a session's open, click, type and close.
- Cold start, from loading the service to the first answered scrape, and a warm
  scrape.
- The resident memory of the service and of the browser's processes, and their
  CPU, under `C` concurrent scrapes.
- Recovery: the time until a scrape answers after the browser's processes are
  killed, and again after the driver is killed too.
- With `MINUTES` set, a soak: scrapes at `RATE` a minute, memory sampled every
  30 s, and the growth from the first tenth of the run to the last.

The bench relaxes the Pacer's limits (`SITE_GAP_MIN_MS`, `SITE_GAP_MAX_MS`,
`GLOBAL_PER_MINUTE`, `GLOBAL_PER_HOUR`), as the test files do, and says so in
its output. Its figures leave out the pause the Pacer puts between loads. The
service runs in the bench's own process, so the service's memory includes the
bench's client and its fixture server.

```bash
# a default run: N=20 requests per endpoint, C=3 concurrent scrapes
IMAGE=rynocrawl-test:base tests/run.sh . tests/bench.py

# a 10 minute soak at 12 scrapes a minute, with the raw numbers on stdout
IMAGE=rynocrawl-test:base tests/run.sh . tests/bench.py N=10 MINUTES=10 JSON=-
```

| Variable | Effect |
|---|---|
| `N` | Requests per endpoint, 20 by default |
| `C` | Concurrent scrapes for the memory and CPU run, 3 by default |
| `MINUTES` | The soak's length. 0, the default, skips the soak |
| `RATE` | Soak scrapes a minute, 12 by default |
| `JSON` | A path to write the raw numbers to, or `-` for a `BENCH JSON` line on stdout. The container is removed when the run ends, so a path helps only outside `run.sh` |

Run outside `run.sh`, the script takes the same options as `--n`, `--c`,
`--minutes`, `--rate` and `--json`.

The default test image is amd64. On an arm64 Mac it runs under emulation, and
its figures show only that the bench works. Take real figures on an amd64 host.

## CI

Each forge runs its own copy of the workflows.

| Forge | Workflows | Runner |
|---|---|---|
| Forgejo | `.forgejo/workflows` | Any runner with the default `docker` label |
| GitHub | `.github/workflows` | GitHub-hosted Ubuntu |

- Forgejo ignores `.github/workflows` when `.forgejo/workflows` exists, so a
  change to one copy must be made to the other in the same commit. The gate's
  copies check enforces this. `image.yml` and `release.yml` run on GitHub
  alone and have no Forgejo copy.
- No job needs the Docker socket except the two image jobs and the release's
  `build` and `push` jobs, all on GitHub.
- Every job except the image and release jobs runs in a container pinned by
  digest. The `changes` and `gate` jobs and the audit use
  `ghcr.io/astral-sh/uv:<version>-python3.13-trixie`, and the `service-part`,
  `service`, `service-arm64` and `vnc` jobs use the Dockerfile's base image.
- On GitHub, every job's token can only read the repository, except two of
  `release.yml`'s. Its `push` job's token can write packages. Its `sign`
  job's can write packages and attestations, and request an OIDC token.
- On GitHub, the `service-part`, `service-arm64` and `vnc` jobs pass their
  token to `install.sh`. The image jobs and the release's `build` job pass
  theirs to `docker build` as a secret, which the Dockerfile mounts for
  `install.sh`. `camoufox fetch` calls GitHub's API, and shared runners often
  hit its anonymous rate limit.

| Workflow | Runs |
|---|---|
| `quality.yml`, jobs `gate`, `service-part`, `service` and `vnc`, and `service-arm64` on GitHub | On every push to `main` and every pull request into it |
| `audit.yml` | Mondays at 11:17 UTC, or on demand |
| `image.yml`, jobs `image` and `image-vnc`, GitHub only | On pushes to `main` and pull requests into it that touch `service/`, `tests/`, `compose.yaml`, `compose.agent.yaml`, `ci/tools.env`, `osv-scanner.toml` or `image.yml`, Mondays at 11:47 UTC, or on demand |
| `release.yml`, jobs `build`, `push` and `sign`, GitHub only | On each `v*` tag pushed |

The `gate` job fails on any of the following:

- a secret in a new commit (gitleaks)
- a ruff finding, or a file that `ruff format` would change
- a Semgrep finding
- a mypy error
- a hadolint warning
- a shellcheck finding
- a version in `service/requirements.in` that `requirements.txt` does not hold
- a known vulnerability that the change adds to `service/requirements.txt`
  or `uv.lock` (osv-scanner)
- a `service-part` or `vnc` job, in either copy of `quality.yml`, whose
  container image is not the Dockerfile's base image
- a difference between the two copies of a workflow that
  `.github/workflow-diffs/<name>.diff` does not record
- a failing MCP test

The test files run in four `service-part` jobs at once. `main` requires the
`service` job, which passes when all four parts pass, or when the change
touches nothing they test. A part fails on any of the following:

- `install.sh` fails on the base image
- a name other than the four fixture names still resolves after the installs
- the smoke check fails, in part 1
- a test file of the part fails, other than one that `NOT_IN_CI` names
- `entrypoint.sh --print-rules` fails or prints nothing, or `nft` reports an
  error in the rules it prints, in part 1

On GitHub, the `service-arm64` job runs the same four parts on an arm64 runner,
`ubuntu-24.04-arm`. It reuses the `service-part` job's container, environment
and steps through YAML aliases. A change that breaks the arm64 image fails
there, on its pull request, before a release tag builds it. `main` does not
require this check.

Each part has 3 GB of memory, where `tests/run.sh` gives its container 2 GB,
because the install runs in the part's own container and its file cache counts
against the limit.

The `vnc` job has 3 GB too, since the VNC view starts a second browser.
On Forgejo it runs after the `service` job, because a self-hosted runner's job
slots share its memory. On GitHub each job has a runner of its own, and it
runs at the same time as the parts. It fails when `install.sh`, or
`install.sh --vnc on` after it, fails on the base image, when another name
still resolves after the installs, or when `vnc_test.py` fails.

The audit fails on any known vulnerability in `service/requirements.txt` or
`uv.lock` on `main` that `osv-scanner.toml` does not accept.

The image job fails on any of the following:

- the image does not build
- under host networking, the entrypoint continues past its network step
- the command the entrypoint starts runs as a user other than 10001, or holds
  a capability
- the egress rules do not load, or `egress.require()`, the service's own check
  of them, does not pass
- a test file fails, `egress_test.py` included
- osv-scanner finds a known vulnerability with a fix in the image's Debian or
  Python packages

The `image-vnc` job builds the `-vnc` image and checks it with
`VNC=on tests/image-check.sh`. It runs the same proofs and scan, and
`vnc_test.py` as its only test file.

### The workflow copies

`.github/workflow-diffs/<name>.diff` records the lines in which the two copies
of a workflow differ: the runner label, the token's permissions and git
username, git's `safe.directory`, the service parts' source download, the
token `install.sh` gets on GitHub, which copy's change runs every check,
GitHub's `service-arm64` job, and the job the `vnc` job waits for. After a
deliberate change to one copy, record it and commit the `.diff` files with the
change:

```bash
python3 .github/workflow-diffs/check.py --write
```

`python3 .github/workflow-diffs/check.py` alone checks the copies. It uses
Python's difflib, so it gives the same answer on a Mac and in CI.

A workflow that runs on GitHub alone has no record. `check.py` names it in
`GITHUB_ONLY`, with the reason, and fails if a Forgejo copy of it appears.
`image.yml` and `release.yml` are the two such workflows.

### What a change runs

The first job, `changes`, lists the files that a change touches, and each
check runs only if its files are among them. A skipped check counts as passed
and is listed in the gate's report.

| Check | Runs when the change touches |
|---|---|
| gitleaks, the check of the jobs' base images, the copies check, the lock check | Always |
| ruff lint | Python files, `pyproject.toml` or `uv.lock` |
| Semgrep | Python files, `pyproject.toml`, `uv.lock`, `service/Dockerfile` or `.hadolint.yaml` |
| mypy | Python files, `pyproject.toml`, `uv.lock` or `service/requirements.txt` |
| ruff format | Python files, `pyproject.toml`, `uv.lock` or any Markdown file |
| hadolint | `service/Dockerfile` or `.hadolint.yaml` |
| shellcheck | Shell scripts, `pyproject.toml` or `uv.lock` |
| The MCP tests | `mcp/`, `service/`, `compose.yaml` or any Markdown file |
| osv-scanner | `service/requirements.txt` or `uv.lock` |
| The `service-part`, `service` and `service-arm64` jobs, and the `vnc` job, after `service` on Forgejo | `service/`, `tests/`, `mcp/`, `setup_server.py`, `compose.yaml` or `compose.agent.yaml` |

A change to `ci/`, or to a forge's own copy of `quality.yml`, runs every check
but osv-scanner on that forge, as does a failure in `changes`. osv-scanner always needs
a changed lock file. A change to the other forge's copy starts no extra checks,
and the gate's copies check covers it.

### How the checks run

Each step runs one script from `ci/`, whose comments say how the check works and
what it guards against. `ci/lib.sh` says how a check leaves its result, and
`ci/verdict.sh` turns the results into the job's report. The checkout steps are
in the workflows, because the scripts come with the checkout.

- ruff, ruff format, Semgrep and mypy check the whole tree. Each tool receives
  the tracked files by name after `--`, so an exclude in a config cannot drop
  a file and a file named like an option is read as a file. ruff runs with
  `--config 'force-exclude = false'`, so a config that sets `force-exclude`
  cannot drop one either.
- gitleaks and osv-scanner check only what the change adds, compared with the
  commit before the push or with the pull request's merge base.
- osv-scanner reads `osv-scanner.toml` from that base commit, so an advisory
  that a change accepts there is accepted only from the next change on. A new
  pin with an advisory to accept therefore takes two pull requests: the
  acceptance first, with its reason and `effectiveUntil`, then the pin.
- The gate scans copies of the lock files in a separate directory, so an
  `osv-scanner.toml` that a change adds beside a lock file is never read.
- Inline suppressions are disabled: ruff runs with `--ignore-noqa`, Semgrep
  with `--disable-nosem` and hadolint with `--disable-ignore-pragma`. To
  accept a ruff finding, add a per-file ignore to `pyproject.toml` with the
  reason. To turn off a Semgrep rule, name it in `ci/static.sh` with the
  reason. To accept a hadolint finding, add it to `.hadolint.yaml` with the
  reason. shellcheck has no such option: a script accepts a finding with a
  `shellcheck disable` comment that says why.
- The report names each file the change edits that a check reads its settings
  from: `pyproject.toml`, `ruff.toml` and `.ruff.toml` in any directory,
  `mypy.ini`, `.mypy.ini`, `setup.cfg`, `.hadolint.yaml`, `.hadolint.yml`,
  `osv-scanner.toml`, `.gitleaks.toml`, `.gitleaksignore`, `uv.lock`,
  `uv.toml`, `.python-version`, and everything under `ci/`, `.github/` and
  `.forgejo/`. The list changes no result. It shows a reviewer where a change
  could turn a check off.
- mypy checks against the service's real dependencies. The gate installs
  `service/requirements.txt` into its own venv and runs
  `uv run mypy --python-executable <venv python>`. Those wheels are for Linux
  on x86_64 and aarch64. Elsewhere, as on macOS, install the same versions
  without the hashes.
- A check fails if its tool does not finish, whether from a crash, a failed
  download or an unreadable config. The report lists these failures
  separately from findings.

`uv.lock` pins the Python tools, which `uv sync --group dev` installs.
gitleaks, hadolint, osv-scanner and the Semgrep rules are downloaded by version
and verified by sha256. `ci/tools.env` pins all four.

| File | Settings for |
|---|---|
| `pyproject.toml` | ruff and mypy |
| `.hadolint.yaml` | hadolint |
| `osv-scanner.toml` | osv-scanner, including accepted advisories, each with an `effectiveUntil` date |

### The service job

The `service-part` jobs run the tests, and the `service` job reports their
combined result. Jobs have no Docker socket, so a part cannot build the image.
It reproduces the image's runtime in three steps:

1. Start from the Dockerfile's base image, at the same digest.
2. Install with `service/install.sh`, as the Dockerfile does.
3. Run the tests as the `camoufox` user, with `SERVICE_FILE` pointing at the
   checkout.

The part runs the service without the image's entrypoint, and it has no
`NET_ADMIN` to load the egress rules. It sets `EGRESS_RULES=off`, so the
service starts without them.

A job also cannot disable its own network. Once the installs finish, the part
isolates itself:

1. `/etc/hosts` maps the four fixture names to 127.0.0.1.
2. `/etc/resolv.conf` points at 127.0.0.1, where no DNS server listens.
3. The job confirms that no other name resolves.

Every page load goes through the Guard. The harness lets the Guard connect to
the fixture server on 127.0.0.1 alone. Any public address the service asks for
is refused, and the test run fails. Neither this nor the missing DNS covers a
connection made outside the Guard to a literal public address. The tests make
none.

In part 1, the Egress rules step runs `service/entrypoint.sh --print-rules` as
`camoufox`, once with `SESSION_DENY_ADDRS` empty and once with an IPv4 and an
IPv6 entry. It checks each output with `nft -c -f`. Without `NET_ADMIN`, `nft`
parses the rules and then stops at cache initialization. The step therefore
catches syntax errors, and misses a value that only the kernel refuses, such
as a /33 prefix. `tests/egress_test.py` loads the rules into a kernel.
`NOT_IN_CI` names it, since a job has neither `NET_ADMIN` nor Docker. The
job's report lists the files it skipped.

`tests/parts.py` splits the test files into the four parts by their recorded
time in CI. It takes the longest file first and gives each to the part with the
least time so far, so the parts end close together. A file with no recorded
time counts as the median, and part 1 also counts the smoke check and the
rules. Each part takes about 9 minutes, and its limit is 45. The smoke check
and each test file get 10 minutes. A file that runs out of time is reported as
one that did not run to the end, and the remaining files still run. A file can
move to any part, and parts can share a runner, so each file must pass in any
part and beside any other part's files.

The tests leave out the delays that imitate a person. The harness sets
`base.PACE_SCALE` to 0, which removes a session's pauses after an action and
between keys. It also replaces the pointer moves, scrolls and waits that a
scrape makes on a page (`loading.act_human`) with a function that does nothing.
`load_test.py` and `input_test.py` each run the real delays once and time them.

### The image job

The `service-part` jobs run the tests on the image's base, without the image's
entrypoint or its egress rules. The image job builds the image and runs it as
it is meant to run. Its steps are `tests/image-check.sh`, which runs the same
way on any Docker host:

1. Build the image from `service/`, for `PLATFORM`. The image job builds
   amd64, the default.
2. Prove three things. Under host networking, the entrypoint stops at its
   network step before it loads a rule. The command the entrypoint starts runs
   as uid 10001 with `CapEff` and every other capability set empty. The egress
   rules load, and `egress.require()` passes.
3. Run every `tests/*_test.py` but `egress_test.py` in the image, each in a
   container of its own: through the entrypoint, with `NET_ADMIN`, `SETUID`,
   `SETGID` and `SETPCAP`, `EGRESS_RULES` on, a read-only root and the tmpfs
   mounts the service writes to, on a network created with `--internal`. The
   tests run the image's own code and the checkout's test files.
4. Run `tests/egress_test.py` against the image.
5. Start the image with `compose.yaml` and wait for its health check. Then have
   Docker Compose read `compose.agent.yaml` with it, and compare the ports it
   would publish with the ones `setup_server.py` relies on. The agent's ports
   are not opened, because the machine may already run rynocrawl on them.
6. Scan the image with osv-scanner. The scanner runs in a container of the
   image itself, with `python3` as its entrypoint. The step fails on any known
   vulnerability in the image's Debian or Python packages whose advisory names
   a fixed version. Advisories that `osv-scanner.toml` accepts, and those
   Debian rates unimportant, are left out. The scanner is osv-scanner's build
   for the image's architecture, at the version and sha256 in `ci/tools.env`.

The host networking proof runs first without `NET_ADMIN`. If the entrypoint
ever lost its check, that run would fail to load the rules, so their drop
policy would never reach the host's own network. The run with `NET_ADMIN`
follows only when the first one stopped at the check.

The job runs on the GitHub-hosted runner's own Docker, with no job container,
since it builds an image and starts containers with capabilities. A pull
request's code runs on the runner itself, where Docker is root. The runner is
a fresh VM for each job, and the token can only read the repository.

The job hands the token to `docker build` as the secret `GITHUB_TOKEN`, and to
nothing else. The Dockerfile mounts it for the `install.sh` step alone, where
`camoufox fetch` reads it, and no layer keeps it. A build given no secret gets
an empty `GITHUB_TOKEN`, and the fetch goes unauthenticated.

It runs on GitHub alone. The self-hosted Forgejo runner gives a job no Docker
socket, and it runs pull requests no one has reviewed. A release deployed from
Forgejo is built where it runs, and the deployment runs the same test files
under the entrypoint before it goes live.

The weekly run finds an advisory published against an image that has not
changed. Unlike the gate, the image job's scan reads `osv-scanner.toml` as the
change leaves it.

`tests/image-check.sh --scan-only <image>` runs the scan alone against an image
that exists, with the same pin and sha256 check, so a deployment can scan the
image it runs. It scans the image as the platform `docker image inspect`
reports for it, with osv-scanner's build for that architecture. An arm64
image needs no `PLATFORM`, and a `PLATFORM` that names another platform is
refused. It needs bash and Docker. It reaches github.com, whose download
redirects to `release-assets.githubusercontent.com`, for osv-scanner, and
`api.osv.dev` for the advisories. osv-scanner's `baseimage` enricher, which
asks deps.dev where each layer came from, is turned off. The scan reads the
image from a `docker save` file under `TMPDIR`, which was 1.5 GB with Docker's
containerd image store.

| Exit | Meaning |
|---|---|
| 0 | No known vulnerability with a fix |
| 1 | At least one, each listed with its fixed version |
| 2 | A usage error, no such image, or a `PLATFORM` that does not match the image |
| 3 | The scan did not run to the end: no pin for the architecture, or `docker save`, the download, the sha256 or osv-scanner failed |

On a Mac under Rosetta, the checks after the build take about 27 minutes, 24
of them the test files, and the scan 2. The build adds a few more. The job's
limit is 60 minutes. A test file gets 10, as in the `service-part` jobs.

### The release workflow

`release.yml` publishes a release's image to
`ghcr.io/packetpalantir/rynocrawl` when a `v*` tag is pushed, for amd64 and
arm64. The version tag points to a multi-arch image index, and Docker pulls the
image for its own platform. Both images are the default variant. The `-vnc`
variant is not published. The three jobs run in turn, each only once the jobs
before it have passed, so a tag that fails a check on either architecture
publishes nothing.

1. `build` runs once for each architecture, each on a GitHub-hosted runner
   of that architecture: amd64 on `ubuntu-24.04` and arm64 on
   `ubuntu-24.04-arm`. Nothing runs under emulation, and the job fails if the
   runner's Docker is another architecture.
   - It checks the tag, which must be `v<major>.<minor>.<patch>`, on `main`, at
     a commit whose `service/rynocrawl/__init__.py` sets that version. A tag
     can bypass these checks, as
     [GitHub repository settings](#github-repository-settings) explains.
   - It builds the image from `service/` with buildx, named locally
     `ghcr.io/packetpalantir/rynocrawl:<version>-<arch>`, and runs
     `PLATFORM=linux/<arch> tests/image-check.sh` against it: the image job's
     proofs, test files, egress test and scan.
   - It writes the image's SBOM, SPDX JSON by Syft, and saves the image, its
     config digest and the SBOM as workflow artifacts for 7 days. The config
     digest names the image's content the same way in either of Docker's image
     stores and in the registry. The job checks the saved file against the
     image it built.
2. `push` loads both saved images and pushes each in turn under the version
   tag.
   - Before each push it reads what the version tag points to. It goes ahead
     when the tag does not exist yet, or points to one image, which a push job
     that stopped part way leaves. When the tag points to a finished release's
     index of two images, it goes ahead only if they have the config digests of
     the images tested. Anything else, an error from the registry included,
     fails the job before that push.
   - A push to GHCR can end part way with `unknown blob`. The job tries a
     failed push again on the same runner, up to five times in all for each
     image.
   - After each push it reads back the image's manifest for its platform, and
     checks that the manifest's config digest is the tested image's.
   - It then points the version tag at an image index of the two manifests
     with `docker buildx imagetools create`, and checks that the index holds
     those two and nothing else, each for its platform. Until then the tag
     points to one image, for the minutes the job takes. From here on the
     workflow refers to the index and each image by digest.
3. `sign` signs the images and attests to how they were built.
   - It signs the index with cosign, keyless, with `--recursive`, so each image
     in it is signed too.
   - It runs the README's `cosign verify` on the tag, the index and each image
     before it attests anything. `cosign verify` passes on any Sigstore bundle
     attached to a digest, attestations included, so on a first run only the
     signatures can pass it. A re-run of the job also finds the attestations
     an earlier attempt pushed.
   - It writes the index's reference, digest included, and each image's digest
     to the run's summary.
   - It attests SLSA build provenance to the index and to each image, and each
     image's SBOM to that image. Each of the five attestations is signed
     through the job's OIDC token on Sigstore's public instance and pushed to
     the registry beside the images. GitHub's attestations API keeps them too.

| Job | Token permissions | Runs the repository's code |
|---|---|---|
| `build` | `contents: read` | Yes, the tag's |
| `push` | `packages: write` | No |
| `sign` | `packages: write`, `id-token: write`, `attestations: write` | No |

The workflow grants nothing itself, so each job has only the permissions it
names. The `build` job hands its token to `docker build` as the image job
does. It removes every token from the environment of `tests/image-check.sh`
and of Syft.

`release.yml` pins each action it uses to a commit, with its release in a
comment:

| Action | Job | Does |
|---|---|---|
| `actions/upload-artifact` | `build` | Saves each image, its config digest and its SBOM to the run |
| `actions/download-artifact` | `push`, `sign` | Fetches them, checking each digest |
| `sigstore/cosign-installer` | `sign` | Installs cosign |
| `actions/attest` | `sign` | Signs and stores the five attestations |

- The `build` job runs Syft in a step of its own. It downloads
  Syft's release archive for the runner's architecture and checks it
  against that architecture's sha256, written in `release.yml`. It unpacks
  the `syft` binary alone. Syft's version and the two sha256 move together,
  by hand, as the gate's pinned tools do. Each sha256 comes from that
  release's checksums file.
- `sigstore/cosign-installer` checks the cosign it downloads against a
  sha256 written in the action.
- `actions/attest` signs on Sigstore's public instance for a public
  repository. With `push-to-registry`, it pushes each attestation as an OCI
  referrer of the digest. It refuses an SBOM over 16 MB. The amd64 image's
  SBOM is about 9 MB.

A failure after the push leaves the images in the registry without their
signatures or attestations. A failure inside the push job can leave the
version tag on one image alone. In either case, use "Re-run failed jobs" on
the run's page, within 7 days, while the saved images and SBOMs last.

Never re-run all jobs on a run that passed. That builds both images again,
with that day's Debian packages, and the push job then fails on the finished
release's tag.

A re-run uses the workflow file at the tag, and a `v*` tag cannot be moved, so
a fix to the workflow itself ships with a new version.

## GitHub repository settings

| Setting | Value |
|---|---|
| Secret scanning | On, with push protection |
| Secret scanning's non-provider patterns and validity checks | Off |
| Dependabot alerts | On |
| Dependabot security update pull requests | Off |
| Code scanning (CodeQL) | Not set up |
| Private vulnerability reporting | On (see [SECURITY.md](../SECURITY.md)) |
| Actions allowed | This repository's workflows, and the actions `release.yml` uses |
| Actions pinned to a full-length commit SHA | Required |
| Default workflow token | Read-only, and cannot approve pull requests |
| Workflows from outside contributors | Run only after a maintainer approves them |
| `main` | No deletion or force push; changes need a pull request with `gate` and `service` passing; admins can bypass |
| `v*` tags, ruleset `release tags` | No deletion, update or force push, with no bypass |
| `v*` tags, a second ruleset | No creation, with the Repository admin role as its only bypass |
| Package `rynocrawl`, in GitHub's container registry | Public, linked to this repository, with access inherited from it |

The Actions, token and outside-contributor settings prevent a pull request
from turning the CI against the repository.

The release's checks that a tag is on `main` and sets its version run from
the tag's own copy of `release.yml`, so a tag on a commit whose copy drops them
is published all the same. The control on what is published is therefore who
may create a `v*` tag, which the two tag rulesets set. Only a repository admin
can create one, and no one can move or delete one. Creation has a ruleset of
its own, on `refs/tags/v*`, because a bypass applies to every rule in its
ruleset, and `release tags` allows no bypass.

Actions allowed is "Allow PacketPalantir, and select non-PacketPalantir,
actions and reusable workflows", with "Allow actions created by GitHub" and
"Allow actions by Marketplace verified creators" off, and this list:

```text
actions/upload-artifact@*, actions/download-artifact@*, actions/attest@*, sigstore/cosign-installer@*
```

The pinning setting makes each of them name a full commit. The release's
`push` and `sign` jobs ask for their write permissions in `release.yml`,
which the read-only default token allows.

The image job is not a required check. It runs only for a change to its
paths, and a required check that never reports blocks a pull request from
merging.

Some of GitHub's own checks are off because the gate already covers them:

- secret scanning's non-provider patterns, since gitleaks finds generic
  secrets in every new commit
- CodeQL, since Semgrep scans the whole tree
- Dependabot pull requests, since Renovate and the manual re-lock below handle
  updates (Dependabot alerts remain on)

## Dependency updates

Renovate opens pull requests, which CI checks like any other. They are limited
to:

- digest updates of the `python:3.13-slim-bookworm` base image, in the
  Dockerfile and in the `quality.yml` jobs that run on it
- digest updates of the uv image used by the `changes` and `gate` jobs and the
  audit
- updates of the actions `release.yml` uses, each pinned to a commit with its
  release in a comment
- the weekly `uv.lock` refresh of the CI tools, which the Renovate instance's
  own configuration turns on. `renovate.json` does not
- new versions of the CI tools past the ceilings in `pyproject.toml`
- new Camoufox browser builds, in `service/browser.lock`
- new versions of the packages in `service/requirements.in`, except camoufox, in
  one weekly pull request. orjson has its own, at any time, because
  `osv-scanner.toml` accepts advisories that a new release may fix

Renovate rebases a pull request only when it conflicts with `main`. One that
is merely behind `main` merges as it is, since `main` does not require a pull
request to be up to date, and `main`'s own run checks the merge. Rebasing on
every move of `main` would run the service job on each open Renovate pull
request after every merge.

A browser build pull request names the build in its title. It moves
`version` and `build` in `browser.lock` and leaves both sha256 lines. It fails
`install.sh`'s check by design, since the camoufox package still installs the
build it pins. The failed check is the signal that a new build is out.
Renovate reads the releases of `daijro/camoucat`, where `camoufox fetch`
downloads the browser. The package's `browser-pin.json` names
`daijro/camoufox`, which GitHub redirects there. Renovate proposes every new
`v<version>-beta.<n>` tag, whether or not its GitHub release is marked a
prerelease, and leaves alpha builds out. To take the build, follow
[The browser build](#the-browser-build).

`install.sh` upgrades the base image's Debian packages and installs the rest
unpinned. A build without Docker's layer cache takes every Debian security fix
released by then. A cached build reuses that step while the base image,
`requirements.txt`, `install.sh` and `browser.lock` are unchanged. It keeps the
Debian packages of the build that made the layer. The image job and the
release workflow build on a fresh runner, with no cache. A deployment builds
each release with `--no-cache`, as in `docker build --no-cache` or
`docker compose build --no-cache`. The image job's scan finds a fix released
after an image was built.

Update uv itself by hand, in both copies of `quality.yml` and `audit.yml`. The
image's uv must be at least as new as the uv that last wrote `uv.lock`, or
`uv sync --locked` may refuse the lock file.

The pull request for `service/requirements.in` fails the gate's lock check by
design, because Renovate cannot write `requirements.txt`. To take it, re-lock on
its branch as the next section describes. camoufox has no pull request of its
own there: it moves with [the browser build](#the-browser-build). Updates to new
CPython minor versions are disabled, because the lock holds cp313 wheels.

## Re-locking requirements.txt

`service/requirements.in` names the packages the service imports, and orjson,
each at one version. `requirements.txt` holds those and everything they need, each pinned
by sha256 to the amd64 wheel and the arm64 wheel that pip installs on the
Dockerfile's base image. After a change to `requirements.in`, write it again:

```bash
python3 ci/relock.py
```

It keeps the version of every package that `requirements.in` does not name.
`--upgrade` moves those too, and `--upgrade <name>` moves one. It needs uv and
Docker, which runs the other architecture's container under emulation. OrbStack
and Docker Desktop provide that. A Linux host needs QEMU's binfmt handlers.

Run the session tests after any Camoufox or Playwright upgrade. They depend on
the undocumented `aria-ref=` selector and on `aria_snapshot(mode="ai")`.
Playwright's private attributes, which an upgrade can move without notice, are
used in `service/rynocrawl/playwright_private.py` alone. The image build's smoke
check fails, and names the function, when one of them is gone.

## The browser build

`service/browser.lock` pins the Camoufox browser build that `camoufox fetch`
installs. It holds one version and build, and the sha256 that camoufox records
for each architecture's archive:

| Key | Value |
|---|---|
| `version` | The Firefox version, such as `158.0.1` |
| `build` | Camoufox's build of it, such as `beta.41` |
| `sha256-amd64` | The sha256 of the release's `lin.x86_64` archive |
| `sha256-arm64` | The sha256 of the release's `lin.arm64` archive |

camoufox checks the download against the sha256 its GitHub release lists.
`browser.lock` makes each new build a reviewed change. Renovate's pattern
reads `version` and `build` as two lines in that order, so they stay
together.

After `camoufox fetch`, `install.sh` reads the `version.json` that camoufox
writes beside the build. It compares the version, the build and the sha256
with the lock's, taking the sha256 for the machine it runs on. Any difference
fails the install. The failure names both builds. A missing `browser.lock`, a
lock without one of the four keys, or a machine other than x86_64 or aarch64
fails it too.

To move to a new build, usually with a camoufox upgrade:

1. Move camoufox in `requirements.in` to the release that pins the build, and
   [re-lock](#re-locking-requirementstxt).
   Its `browser-pin.json` names the build.
2. Build the image twice, with `--platform linux/amd64` and with
   `--platform linux/arm64`. Each build's `install.sh` fails and names the
   version, build and sha256 it installed.
3. Review the new Camoufox release.
4. Write the version, the build and both sha256 values into
   `service/browser.lock`, and commit it with the upgrade. On Renovate's pull
   request, the version and build are already there.
5. Rebuild the test images and run every test file.

The service's log names the running build when the browser launches:
`browser launched (identity=... version=... sha256=...)`, with the first 8 hex
digits of the recorded sha256.

`tests/session_many_test.py` also prints whether Playwright's
`route_web_socket` works in the browser. Camoufox never calls its handler, so
the service cannot block the WebSocket frames of a page in a `browse` session
(see [SECURITY.md](../SECURITY.md)). If a new build makes it work, the test
prints a line that says so.

## Releases

Versions follow semantic versioning within 0.x. A release that adds a large
feature, or breaks what a caller relies on, raises the minor version. Any other
release raises the patch version. A patch release can hold fixes, settings that
are off by default, and small changes to what a caller sees, each named in the
changelog.

The version is set in three files:

| File | Name | Reported |
|---|---|---|
| `service/rynocrawl/__init__.py` | `__version__` | On `GET /` and in the service's start line |
| `mcp/rynocrawl_mcp/settings.py` | `VERSION` | To the client's MCP host, in `serverInfo` |
| `mcp/pyproject.toml` | `version` | To `uvx`, which installs the client from a tag |

The client is often copied on its own onto other hosts, so it carries the
number itself. Its tests fail when the three files differ, and when the newest
heading in `CHANGELOG.md`, `compose.yaml`, the README or
`docs/configuration.md` names another version. The version in
`pyproject.toml` is `0` and never changes, so a release leaves `uv.lock` alone.

To cut a release:

1. Open a pull request that sets the new version in the three files and adds the
   release's notes to the top of `CHANGELOG.md`, under `## <version> - <date>`.
   The date is the day the pull request merges. It also moves the version in
   `compose.yaml`, in the README's commands and in the `docker run` command
   in `docs/configuration.md`.
2. Merge it once CI passes.
3. Tag the merge commit, signed, and push the tag:

   ```bash
   git fetch origin
   git tag -s v<version> -m "rynocrawl <version>" <merge commit>
   git push origin v<version>
   ```

4. The tag starts `release.yml`, which builds, checks, pushes and signs the
   images for amd64 and arm64. Wait for it to pass. Its summary gives the
   image index's reference with its digest,
   `ghcr.io/packetpalantir/rynocrawl:<version>@sha256:<digest>`.
5. On GitHub, publish a release from the tag, with the version's
   `CHANGELOG.md` section and that reference as its notes.

After the first release, open the `rynocrawl` package's settings on GitHub.
Check that it is linked to this repository and inherits its access. Set its
visibility to public if it is not. A public package cannot be made private
again.

A deployment names a release by its tag, or by its image's digest. Between
releases, `main` reports the version of the last release.

### Checking a release's image

The release's notes give the digest of its image index. The index lists one
image for each platform, each with a digest of its own:

```bash
docker buildx imagetools inspect ghcr.io/packetpalantir/rynocrawl:<version>
```

The signature, with cosign 3 or later, on the index's digest or an image's:

```bash
cosign verify \
  --certificate-identity https://github.com/PacketPalantir/rynocrawl/.github/workflows/release.yml@refs/tags/v<version> \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/packetpalantir/rynocrawl@sha256:<digest>
```

The build provenance, on the same digests, and the SBOM, with the GitHub CLI:

```bash
gh attestation verify oci://ghcr.io/packetpalantir/rynocrawl@sha256:<digest> \
  --repo PacketPalantir/rynocrawl \
  --signer-workflow PacketPalantir/rynocrawl/.github/workflows/release.yml \
  --source-ref refs/tags/v<version>

gh attestation verify oci://ghcr.io/packetpalantir/rynocrawl@sha256:<image digest> \
  --repo PacketPalantir/rynocrawl \
  --signer-workflow PacketPalantir/rynocrawl/.github/workflows/release.yml \
  --source-ref refs/tags/v<version> \
  --predicate-type https://spdx.dev/Document/v2.3
```

Check an SBOM on an image's digest. Each SBOM describes one image, and the
index's digest has none.

cosign v3 reads every Sigstore bundle attached to a digest, attestations
included, and `cosign verify` passes if any one of them matches. A pass
therefore shows that the release workflow at that tag signed something for the
digest: the signature or an attestation. The release workflow signs both.
