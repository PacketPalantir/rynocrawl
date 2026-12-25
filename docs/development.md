# Developing rynocrawl

To run the service, see the [README](../README.md).

## Layout

| Path | Contents |
|---|---|
| `service/` | `service.py` (the entry point), `worker_main.py` (the worker process), `entrypoint.sh` (the image's entrypoint), `Dockerfile`, `install.sh`, `requirements.txt` and `browser.lock` |
| `service/rynocrawl/` | The service code, one module per job, and `trafilatura-LICENSE.txt`, the licence of what `boilerplate.py` takes from Trafilatura |
| `tests/` | The service tests, `harness.py`, which they share, `run.sh`, which runs one in the image, and `image-check.sh`, which checks a built image as CI's image job does |
| `mcp/` | The MCP client: `server.py` (the entry point), the `rynocrawl_mcp/` package it loads, its tests and its [README](../mcp/README.md) |
| `docs/` | Configuration, API and browser session guides, and this page |
| `CHANGELOG.md` | Each release's notes, newest first |
| `.github/workflow-diffs/` | How the two copies of each workflow differ, and `check.py`, which checks it |

The docstring in `service/rynocrawl/__init__.py` describes the whole service.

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
| `tests/clipboard_test.py` | A session's own clipboard: copy, cut and paste by the service, and the copies it refuses |
| `tests/content_test.py` | Hidden text, text too faint or too small to read, a phrase split across lines, the scan of links and attributes, the service's own words in errors, the pick of the main content and the furniture dropped from it, and a slow PDF |
| `tests/engines_test.py` | The refusal of search engines' results pages, in the API and in sessions |
| `tests/extract_test.py` | The `json` and `summary` formats against a fake model API: the settings, the body's rules, what each call sends, the page's block, the output's scan, failures, the trim, the budget and a `$ref` that fetches nothing |
| `tests/fingerprint_test.py` | The browser's fingerprint agrees with itself |
| `tests/gate_test.py` | The API's gate and its keys, `GET /`, `--health`, the entry point and the watchdog |
| `tests/grace_test.py` | The Pacer's holds for a handoff, and the handoff's log lines |
| `tests/guard_test.py` | The Guard's deny file, its resolver threads and its byte budget |
| `tests/handoff_test.py` | The handoff's settings and its view interface |
| `tests/handoff_door_test.py` | A handoff's life, its port, its certificate and the session API's two handoff calls |
| `tests/headers_test.py` | A scrape's `headers`: the three it takes, the 400 for any other, and where `Cookie` and `Accept-Language` go |
| `tests/limits_test.py` | Settings at their edge values, a crawl's and a map's deadlines, a load that gets no page slot, and what a site writes, kept from the log and from an unattended caller |
| `tests/live_test.py` | The handoff's live view |
| `tests/load_test.py` | The request's deadline, the conversion queue, a caller that disconnects, the size limits and file bounds, the Pacer and its refund, a browser that will not launch or close, the browser's relaunch, and the load path's log lines |
| `tests/logs_test.py` | No log line carries a URL's user name or password |
| `tests/map_test.py` | Map, crawl, the worker process and the public suffix list |
| `tests/pdf_test.py` | A PDF over the 10 MB the browser's automation keeps, or compressed: read from the viewer with no second request, refused over `FILE_MAX_BYTES` unpacked, and behind the Guard |
| `tests/session_test.py` | Browser sessions |
| `tests/session_many_test.py` | Several sessions per token, and what a session's replies may carry |
| `tests/text_test.py` | A text or JSON response over the 10 MB the browser's automation keeps, or compressed: read from the browser's document with no second request, refused over `FILE_MAX_BYTES` unpacked, compressed XML measured by the browser's count, a 422 where the browser holds no exact copy, and the charset a response names |
| `tests/urls_test.py` | A URL whose host the browser and Python read differently, in the API and in sessions |
| `tests/vnc_test.py` | The handoff's VNC view, its headed browser and the session's move into it and back. In the default image, the parts that need no X server |
| `tests/egress_test.py` | The entrypoint, its egress rules and the drop to uid 10001 |

`tests/run.sh <checkout> <test file> [NAME=value ...]` runs one test file in
the image:

- It mounts the checkout read-only at `/src` and runs the test file there, as
  `python -I /src/tests/<name>_test.py`.
- The container has no network, the `NET_ADMIN` capability, and the four
  fixture names on 127.0.0.1.
- It runs at most `MAX_RUNNING` `rc-test-*` containers at once, 3 by default,
  from any checkout, and waits for a free slot.
- Each `NAME=value` is set in the test's environment. The exit status is the
  test's.

| Variable | Effect |
|---|---|
| `ONLY=<text>` | Runs only the tests whose names contain the text |
| `LOG=<level>` | Sets the service's log level, `WARNING` by default |
| `IMAGE` | The image `run.sh` uses, `rynocrawl-test:base` by default |
| `PLATFORM` | The platform each script runs the image as and builds it for: `linux/amd64` by default, or `linux/arm64` |
| `MEMORY` | The memory `run.sh` gives the container, `2g` by default |
| `MAX_RUNNING` | How many `rc-test-*` containers may run at once, 3 by default |
| `EGRESS_IMAGE` | An image for `egress_test.py` to test. Unset, it builds one from the checkout |
| `STEPS` | The steps `image-check.sh` runs: any of `proofs`, `tests`, `egress` and `scan`, all four by default |

`ONLY` and `LOG` are passed to `run.sh` as arguments. `IMAGE`, `MEMORY`,
`MAX_RUNNING` and `PLATFORM` are read from `run.sh`'s own environment.
`egress_test.py` reads `ONLY`, `MAX_RUNNING`, `EGRESS_IMAGE` and `PLATFORM`
from its environment. `image-check.sh` reads `STEPS`, `MAX_RUNNING` and
`PLATFORM` from its own, and passes `PLATFORM` to `egress_test.py`. Given an
image, it takes an unset `PLATFORM` from the image, and refuses a `PLATFORM`
that does not match it.

`run.sh` sets `SERVICE_FILE`, so the test runs the checkout's code. The image
needs a rebuild only for a change to what it holds itself: `install.sh`,
`requirements.txt`, `browser.lock`, the `Dockerfile`, `entrypoint.sh`, and the
rules in `egress.py`, which the image's entrypoint loads.

`egress_test.py` runs on the Docker host, because it starts containers. It
builds an image from the checkout's `service/`, unless `EGRESS_IMAGE` names
one. The containers run on a Docker network created with `--internal`, which
has no way out.

A new test file is named `tests/<name>_test.py` and imports
`tests/harness.py`: `load_service(settings)`, `Fixture`, `Outcomes`, `expect`
and `run(tests, app, fx)`. CI runs every `tests/*_test.py` but those its
`NOT_IN_CI` names, so a new file needs no workflow change.

## Bench

`tests/bench.py` is a latency and soak bench. It is a manual script: its name does not end in `_test.py`, so CI does not run it. It loads no real site. It serves fixture pages on 127.0.0.1 and runs in the test image through `run.sh`, like a suite.

It measures:

- p50, p95 and p99 latency for a scrape as markdown and as HTML, a map from a sitemap, and a session's open, click, type and close.
- Cold start, from loading the service to the first answered scrape, and a warm scrape.
- The resident memory of the service and of the browser's processes, and their CPU, under `C` concurrent scrapes.
- Recovery: the time until a scrape answers after the browser's processes are killed, and again after the driver is killed too.
- With `MINUTES` set, a soak: scrapes at `RATE` a minute, memory sampled every 30 s, and the growth from the first tenth of the run to the last.

The bench raises the Pacer's limits (`SITE_GAP_MIN_MS`, `SITE_GAP_MAX_MS`, `GLOBAL_PER_MINUTE`, `GLOBAL_PER_HOUR`), as the suites do, and says so in its output. Its figures leave out the pause the Pacer puts between loads. The service runs in the bench's own process, so the service's memory includes the bench's client and its fixture server.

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

Run outside `run.sh`, the script takes the same options as `--n`, `--c`, `--minutes`, `--rate` and `--json`.

The test image is amd64. On an arm64 Mac it runs under emulation, and its figures show that the bench works and nothing more. Real figures come from an amd64 host.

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
- No job needs the Docker socket but the two image jobs and the release's
  `build` and `push` jobs, all on GitHub.
- Every job but the image and release jobs pins its image by digest. The gate
  and the audit use `ghcr.io/astral-sh/uv:<version>-python3.13-trixie`, and
  the `service-part`, `service`, `service-arm64` and `vnc` jobs use the
  Dockerfile's base image.
- On GitHub, every job's token can only read the repository, except two of
  `release.yml`'s. Its `push` job's token can write packages. Its `sign`
  job's can write packages and attestations, and request an OIDC token.
- On GitHub, the `service-part`, `service-arm64` and `vnc` jobs pass their
  token to `install.sh`, and the image jobs and the release's `build` job pass
  theirs to `docker build` as a secret, which the Dockerfile mounts for
  `install.sh`.
  `camoufox fetch` calls GitHub's API, and shared runners often hit its
  anonymous rate limit.

| Workflow | Runs |
|---|---|
| `quality.yml`, jobs `gate`, `service-part`, `service` and `vnc`, and `service-arm64` on GitHub | On every push to `main` and every pull request into it |
| `audit.yml` | Mondays at 11:17 UTC, or on demand |
| `image.yml`, jobs `image` and `image-vnc`, GitHub only | On pushes to `main` and pull requests into it that touch `service/`, `tests/`, `osv-scanner.toml` or `image.yml`, Mondays at 11:47 UTC, or on demand |
| `release.yml`, jobs `build`, `push` and `sign`, GitHub only | On each `v*` tag pushed |

The `gate` job fails on any of the following:

- a secret in a new commit (gitleaks)
- a ruff finding, or a file that `ruff format` would change
- a Semgrep finding
- a mypy error
- a hadolint warning
- a known vulnerability that the change adds to `service/requirements.txt`
  or `uv.lock` (osv-scanner)
- a `service-part` or `vnc` job, in either copy of `quality.yml`, whose image
  does not match the Dockerfile's base
- two copies of a workflow that differ other than as
  `.github/workflow-diffs/<name>.diff` records
- a failing MCP test

The test files run in four `service-part` jobs at once. The `service` job
passes when all four pass, or when the change touches nothing they test, and
it is the check `main` requires. A part fails on any of the following:

- `install.sh` fails on the base image
- the smoke check fails, in part 1
- a test file of the part fails, other than one that `NOT_IN_CI` names
- `entrypoint.sh --print-rules` fails or prints nothing, or `nft` reports an
  error in the rules it prints, in part 1

On GitHub, the `service-arm64` job runs the parts' container, environment and
steps, in the same four parts, on an arm64 runner, `ubuntu-24.04-arm`. The
workflow names them once and the job takes them by YAML alias. A change that
breaks the arm64 image fails there, on its pull request, before a release tag
builds it. It is not one of the checks `main` requires.

Each part has 3 GB of memory, where `tests/run.sh` gives its container 2 GB.
The install runs in the part's own container, and its file cache counts
against the limit.

The `vnc` job has 3 GB too, since the VNC view starts a second browser.
On Forgejo it runs after the `service` job, because a self-hosted runner's job
slots share its memory. On GitHub each job has a runner of its own, and it
runs beside the parts. It fails when `install.sh --vnc on` fails on the base
image, or `vnc_test.py` fails in that install.

The audit fails on any known vulnerability in `service/requirements.txt` or
`uv.lock` on `main`.

The image job fails on any of the following:

- the image does not build
- under host networking, the entrypoint gets past its network step
- the command the entrypoint starts runs as a user other than 10001, or holds
  a capability
- the egress rules do not load, or `egress.require()` does not pass
- a test file fails, `egress_test.py` included
- osv-scanner finds a known vulnerability with a fix in the image's Debian or
  Python packages

The `image-vnc` job builds the `-vnc` image beside it and checks it with
`VNC=on tests/image-check.sh`: the same proofs and scan, and `vnc_test.py`
alone in place of the test files.

### The workflow copies

`.github/workflow-diffs/<name>.diff` records the lines in which the two copies
of a workflow differ: the runner label, the token's permissions and git
username, git's `safe.directory`, the service parts' source download, the
token `install.sh` gets on GitHub, and GitHub's `service-arm64` job. After a
deliberate change to one copy, record it and commit the `.diff` files with
the change:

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
| gitleaks, the image check, the copies check | Always |
| ruff lint | Python files, `pyproject.toml` or `uv.lock` |
| Semgrep | The same, or `service/Dockerfile` |
| mypy | The same, or `service/requirements.txt` |
| ruff format | The same, or any Markdown file |
| hadolint | `service/Dockerfile` or `.hadolint.yaml` |
| The MCP tests | `mcp/` |
| osv-scanner | `service/requirements.txt` or `uv.lock` |
| The `service-part`, `service` and `service-arm64` jobs, and the `vnc` job, after `service` on Forgejo | `service/` or `tests/` |

A change to the host's own copy of `quality.yml` runs every check there, as
does a failure in `changes`. A change to the other host's copy runs only what
its other files call for, and the gate's copies check holds the two together.

### How the checks run

- ruff, ruff format, Semgrep and mypy check the whole tree. Each tool receives
  the tracked files by name after `--`, so an exclude in a config cannot drop
  a file and a file named like an option is read as a file. ruff runs with
  `--config 'force-exclude = false'`, so a config that sets `force-exclude`
  cannot drop one either.
- gitleaks and osv-scanner check only what the change adds, compared with the
  commit before the push or with the pull request's merge base.
- osv-scanner reads `osv-scanner.toml` from that base commit. An advisory
  accepted there counts from the next change on. A new pin with an advisory
  to accept therefore takes two pull requests: the acceptance first, with
  its reason and `effectiveUntil`, then the pin.
- The gate scans copies of the lock files in a directory of their own, so an
  `osv-scanner.toml` that a change adds beside a lock file is never read.
- Inline suppressions are disabled: ruff runs with `--ignore-noqa`, Semgrep
  with `--disable-nosem` and hadolint with `--disable-ignore-pragma`. To
  accept a ruff finding, add a per-file ignore to `pyproject.toml` with the
  reason. To turn off a Semgrep rule, name it in `quality.yml` with the
  reason. To accept a hadolint finding, add it to `.hadolint.yaml` with the
  reason.
- The report names each file the change edits that a check reads its
  settings from: the files in the table below, `uv.lock`, `uv.toml`,
  `.python-version`, any `ruff.toml`, and the workflows. The list changes no
  result. It shows a reviewer where a change could turn a check off.
- mypy checks against the service's real dependencies. The gate installs
  `service/requirements.txt` into its own venv and runs
  `uv run mypy --python-executable <venv python>`. Those wheels are for Linux
  on x86_64 and aarch64. Elsewhere, as on macOS, install the same versions
  without the hashes.
- A check fails if its tool does not finish, whether from a crash, a failed
  download or an unreadable config. The report lists these failures
  separately from findings.

Run `uv run ruff format` before committing.

`uv.lock` pins the Python tools, which `uv sync --group dev` installs.
gitleaks, hadolint, osv-scanner and the Semgrep rules are downloaded by version
and verified by sha256.

| File | Settings for |
|---|---|
| `pyproject.toml` | ruff and mypy |
| `.hadolint.yaml` | hadolint |
| `osv-scanner.toml` | osv-scanner, including accepted advisories, each with an `effectiveUntil` date |

### The service job

Jobs have no Docker socket, so the `service` job cannot build the image. It
reproduces the image's runtime in three steps:

1. Start from the Dockerfile's base image, at the same digest.
2. Install with `service/install.sh`, as the Dockerfile does.
3. Run the tests as the `camoufox` user, with `SERVICE_FILE` pointing at the
   checkout.

The job runs the service without the image's entrypoint, and it has no
`NET_ADMIN` to load the egress rules. It sets `EGRESS_RULES=off`, so the
service starts without them.

A job also cannot disable its own network. Once the installs finish, the job
isolates itself:

1. `/etc/hosts` maps the four fixture names to 127.0.0.1.
2. `/etc/resolv.conf` points at 127.0.0.1, where no DNS server listens.
3. The job confirms that no other name resolves.

Every page load goes through the service's guard, and the tests fail if a load
reaches an address that the real guard would allow. This keeps every test off
real sites.

The Egress rules step runs `service/entrypoint.sh --print-rules` as
`camoufox`, once with `SESSION_DENY_ADDRS` empty and once with an IPv4 and an
IPv6 entry. It checks each output with `nft -c -f`. Without `NET_ADMIN`, `nft`
parses the rules and then stops at cache initialization. So the step catches
syntax errors, and passes a value only the kernel would refuse, such as a /33
prefix. `tests/egress_test.py` loads the rules for real, and `NOT_IN_CI` names
it, since a job has neither `NET_ADMIN` nor Docker. The job's report lists the
files it skipped.

`tests/parts.py` splits the test files into the four parts by their time,
longest first, each to the part with the least time so far, so the parts end
close together. A file it has no time for counts as the median, and part 1
also counts the smoke check and the rules. Each part takes about 9 minutes,
and its limit is 45. The smoke check and each test file get 10 minutes. A
file that runs out reads as one that did not run to the end, and the rest
still run. A file can land in any part, so it must pass beside any other
part's files on the same runner.

The suites run without a person's pace. The harness sets `base.PACE_SCALE`
to 0, which takes out a session's pause after an action and between its keys,
and puts a stand-in for the scrape's visitor. `load_test.py` and
`input_test.py` each run the real pace once and time it.

### The image job

The `service` job runs the tests on the image's base, without the image's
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
5. Scan the image with osv-scanner, the gate's version and sha256, in a
   container of the image itself with `python3` as its entrypoint. It fails on
   any known vulnerability in the image's Debian or Python packages whose
   advisory names a fixed version. Advisories that `osv-scanner.toml` accepts,
   and those Debian rates unimportant, are left out. The scanner is
   osv-scanner's build for the image's architecture, checked against that
   build's sha256. `image-check.sh` pins both, and the arm64 one moves with
   the gate's version.

The proof of host networking runs first without `NET_ADMIN`. An image whose
entrypoint had lost the check would then fail to load its rules, and never put
their drop policy on the host's own network.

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
changed. The scan reads the change's own `osv-scanner.toml`.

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
arm64. The version tag names a multi-arch image index, and Docker pulls the
image for its own platform. The images are the default one. The `-vnc`
variant is not published. The three jobs run in turn, each only once the jobs
before it have passed, so a tag that fails a check on either architecture
publishes nothing.

1. `build` runs once for each architecture, each on a GitHub-hosted runner
   of that architecture: amd64 on `ubuntu-24.04` and arm64 on
   `ubuntu-24.04-arm`. Nothing runs under emulation, and the job fails if the
   runner's Docker is another architecture. Each checks the tag. It must be
   `v<major>.<minor>.<patch>`, on `main`, at a commit whose
   `service/rynocrawl/__init__.py` sets that version. These checks run from
   the tag's own copy of `release.yml`. A tag on a commit whose copy drops
   them is published all the same. The boundary is who may create a `v*`
   tag. The tag rulesets under
   [GitHub repository settings](#github-repository-settings) set that. The
   job builds its image from `service/` with buildx, named locally
   `ghcr.io/packetpalantir/rynocrawl:<version>-<arch>`, and runs
   `PLATFORM=linux/<arch> tests/image-check.sh` against it: the image job's
   proofs, test files, egress test and scan. It writes the image's SBOM,
   SPDX JSON by Syft, and saves the image, its config digest and the SBOM as
   workflow artifacts for 7 days. The config digest names the image's content
   the same way in either of Docker's image stores and in the registry, and
   the save is checked against the image the build made.
2. `push` loads both saved images and reads what the version tag names.
   The push goes ahead when the tag does not exist yet, or names one image
   as a push job that stopped part way leaves it. It goes ahead over an
   index of two images, a finished release's, only when they have the
   config digests of the images tested. Anything else, an error from the
   registry included, fails the job before its first push. It then pushes
   each image in turn under the version tag. A push to GHCR can end
   part way with `unknown blob`, so a failed push is tried again on the same
   runner, five times in all. The tag is read again before each try. The job
   then reads back the image's
   manifest for its platform, and checks that the manifest's config digest
   is the tested image's. It then points the version tag at an image index
   of the two manifests with `docker buildx imagetools create`, and checks
   that the index holds those two and nothing else, each for its platform.
   Until then the tag names one image, for the minutes the job takes. From
   here on the workflow names the index and each image by digest.
3. `sign` signs the index with cosign, keyless, with `--recursive`, so each
   image in it is signed too. It then runs the README's `cosign verify` on
   the tag, the index and each image, before any attestation exists.
   `cosign verify` passes on any Sigstore bundle attached to a digest, an
   attestation among them. At this point only the signatures can pass it.
   It writes the index's reference, digest included, and each image's
   digest to the run's summary. The job then attests SLSA build provenance
   to the index and to each image, and each image's SBOM to that image.
   Each is signed through the job's OIDC token on Sigstore's public instance
   and pushed to the registry beside the images. GitHub's attestations API
   keeps the five attestations too.

| Job | Token permissions | Runs the repository's code |
|---|---|---|
| `build` | `contents: read` | Yes, the tag's |
| `push` | `packages: write` | No |
| `sign` | `packages: write`, `id-token: write`, `attestations: write` | No |

The workflow grants nothing itself, so each job has only the permissions it
names. The `build` job hands its token to `docker build` as the image job
does. It scrubs every token from `tests/image-check.sh` and from Syft.

| Action | Release | Commit | Job | Does |
|---|---|---|---|---|
| `actions/upload-artifact` | v7.0.2 | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` | `build` | Saves each image, its config digest and its SBOM to the run |
| `actions/download-artifact` | v8.0.2 | `9000827ccba6bdab643e8b6fd33ac0654aef8333` | `push`, `sign` | Fetches them, checking each digest |
| `sigstore/cosign-installer` | v4.1.4 | `881c63bd87e38389154debd8331404ce7ca8a3ab` | `sign` | Installs cosign 3.1.5 |
| `actions/attest` | v4.2.2 | `1e69f48acb82d1966a394da916b4c1698aa569d6` | `sign` | Signs and stores the five attestations |

- The `build` job runs Syft 1.57.2 in a step of its own. It downloads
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
the run's page, within 7 days, while the saved images and SBOMs last. Never
re-run all jobs on a run that passed. That builds both images again, with that day's Debian packages. The
push job then fails on the finished release's tag. A re-run uses the
workflow file at the tag, and a `v*` tag cannot be moved, so a fix to the
workflow itself ships with a new version.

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
the tag's own copy of `release.yml`. A tag on another commit can drop them.
Who may create a `v*` tag is therefore the boundary. The two tag rulesets set
it. Only a repository admin can create one. No one can move or delete
one. Creation has a ruleset of its own, on `refs/tags/v*`, because a bypass
applies to every rule in its ruleset. `release tags` allows no bypass.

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
paths, and a required check that never reports holds a pull request open.

Some of GitHub's own checks are off because the gate already covers them:

- secret scanning's non-provider patterns, since gitleaks finds generic
  secrets in every new commit
- CodeQL, since Semgrep scans the whole tree
- Dependabot pull requests, since Renovate and the manual re-lock below handle
  updates (Dependabot alerts remain on)

## Dependency updates

Renovate opens pull requests, which CI checks like any other. `renovate.json`
limits Renovate to:

- digest updates of the `python:3.13-slim-bookworm` base image, in the
  Dockerfile and the `service` job
- digest updates of the uv image used by the gate and the audit
- updates of the actions `release.yml` uses, each pinned to a commit with its
  release in a comment
- the weekly `uv.lock` refresh of the CI tools
- new Camoufox browser builds, in `service/browser.lock`

Renovate rebases a pull request only when it conflicts with `main`. One that
is merely behind `main` merges as it is, since `main` does not require a pull
request to be up to date, and `main`'s own run checks the merge. Rebasing on
every move of `main` ran the service job on each open Renovate pull request
after every merge.

A browser build pull request names the build in its title. It moves
`version` and `build` in `browser.lock` and leaves both sha256 lines. It fails
`install.sh`'s check by design, since the camoufox package still installs the
build it pins. That red pull request is the signal that a new build is out.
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

uv itself is bumped by hand in both workflows. The image's uv must be at least
as new as the uv that last wrote `uv.lock`, or `uv sync --locked` may refuse
the lock file.

`requirements.txt` is also re-locked by hand. Renovate's `pip_requirements`
manager cannot read the one-line `--hash` form, and its hash rewrite would list
wheels for every platform. Updates to new CPython minor versions are disabled
for the same reason, because the lock holds cp313 wheels.

## Re-locking requirements.txt

Each package is pinned to one version, and by sha256 to the wheels pip
installs on Python 3.13 slim-bookworm: the amd64 wheel and the arm64 wheel. A
pure-Python wheel installs on both and has one hash. To re-lock:

1. Resolve the service's direct requirements with `uv pip compile` for
   Python 3.13 on manylinux x86_64: `camoufox==<version>`, `aiohttp`, `idna`,
   `pypdf`, `cryptography`, `beautifulsoup4`, `markdownify`, `soupsieve` and
   `jsonschema`. `urls.py` imports `idna`, which aiohttp also brings in.
   pypdf reads an AES-encrypted PDF with `cryptography`. To add a package and
   move nothing else, pass the current pins as constraints with `-c`. Write
   the result as `name==version` lines, without hashes, to `versions.txt`.
2. Download those versions inside the Dockerfile's base image, by its digest,
   once for each architecture. Run there, `pip download --only-binary=:all:
   --no-deps` picks the wheel pip installs:

   ```bash
   base="$(sed -n 's/^FROM //p' service/Dockerfile)"
   for arch in amd64 arm64; do
     mkdir -p "wheels-$arch"
     docker run --rm --platform "linux/$arch" -v "$PWD/versions.txt:/versions.txt:ro" \
       -v "$PWD/wheels-$arch:/wheels" "$base" \
       pip download --only-binary=:all: --no-deps -q -d /wheels -r /versions.txt
   done
   ```

   Docker runs the other architecture's container under emulation. OrbStack
   and Docker Desktop provide it. A Linux host needs QEMU's binfmt handlers.
3. Hash the wheels in each directory. `pip download` fails on a version with
   no wheel for its architecture. Hold that package at a version with wheels
   for both, by a constraint in step 1.
4. Write each line as
   `name==version --hash=sha256:<amd64 wheel> --hash=sha256:<arm64 wheel>`.
   When both runs picked the same file, the line has its one hash.

Run the session tests after any Camoufox or Playwright upgrade. They depend on
the undocumented `aria-ref=` selector and on `aria_snapshot(mode="ai")`.
Run `tests/load_test.py` too. Killing a stuck browser and watching a download
grow read private attributes of Playwright, and its stuck-browser and file
tests fail if one has moved.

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

To move to a new build, usually with a camoufox upgrade in
`requirements.txt`:

1. Move camoufox in `requirements.txt` to the release that pins the build,
   as [Re-locking requirements.txt](#re-locking-requirementstxt) describes.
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
`route_web_socket` takes effect under the browser. If a new build makes it
work, the test prints a line that says so.

## Releases

Versions follow semantic versioning within 0.x. A release that adds a large
feature, or breaks what a caller relies on, raises the minor version. Any other
release raises the patch version. It can hold fixes, settings that are off by
default, and small changes to what a caller sees, each named in the changelog.

The version is set in two files:

| File | Name | Reported |
|---|---|---|
| `service/rynocrawl/__init__.py` | `__version__` | On `GET /` and in the service's start line |
| `mcp/rynocrawl_mcp/settings.py` | `VERSION` | To the client's MCP host, in `serverInfo` |

The client is often copied on its own onto other hosts, so it carries the
number itself. Its tests fail when the two files differ, and when the newest
heading in `CHANGELOG.md` names another version. The version in
`pyproject.toml` is `0` and never changes, so a release leaves `uv.lock` alone.

To cut a release:

1. Open a pull request that sets the new version in both files and adds the
   release's notes to the top of `CHANGELOG.md`, under `## <version> - <date>`.
   The date is the day the pull request merges. It also moves the version in
   the README's quick start and in the Compose example in
   `docs/configuration.md`.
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

cosign v3 reads every Sigstore bundle attached to a digest, the attestations
among them, and `cosign verify` passes on any one of them. Each is signed by
the release workflow at the tag.
