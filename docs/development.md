# Developing rynocrawl

To run the service, see the [README](../README.md).

## Layout

| Path | Contents |
|---|---|
| `service/` | `service.py` (the entry point), `worker_main.py` (the worker process), `entrypoint.sh` (the image's entrypoint), `Dockerfile`, `install.sh`, `requirements.txt` and `browser.lock` |
| `service/rynocrawl/` | The service code, one module per job |
| `tests/` | The service tests, `harness.py`, which they share, and `run.sh`, which runs one in the image |
| `mcp/` | The MCP client `server.py`, its tests and its [README](../mcp/README.md) |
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
```

| File | Tests |
|---|---|
| `tests/api_test.py` | The `/v2` API, with a stub SearXNG |
| `tests/content_test.py` | Hidden text, the scan of links and attributes, the service's own words in errors, and a slow PDF |
| `tests/gate_test.py` | The API's gate, `GET /`, `--health`, the entry point and the watchdog |
| `tests/guard_test.py` | The Guard's deny file, its resolver threads and its byte budget |
| `tests/load_test.py` | The hard stop on a load, the size limits, the Pacer and the browser's relaunch |
| `tests/map_test.py` | Map, crawl, the worker process and the public suffix list |
| `tests/session_test.py` | Browser sessions |
| `tests/session_many_test.py` | Several sessions per token, and what a session's replies may carry |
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
| `MAX_RUNNING` | How many `rc-test-*` containers may run at once, 3 by default |
| `EGRESS_IMAGE` | An image for `egress_test.py` to test. Unset, it builds one from the checkout |

`ONLY` and `LOG` are passed to `run.sh` as arguments. `IMAGE` and
`MAX_RUNNING` are read from `run.sh`'s own environment. `egress_test.py` reads
`ONLY`, `MAX_RUNNING` and `EGRESS_IMAGE` from its environment.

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

## CI

Each forge runs its own copy of the workflows.

| Forge | Workflows | Runner |
|---|---|---|
| Forgejo | `.forgejo/workflows` | Any runner with the default `docker` label |
| GitHub | `.github/workflows` | GitHub-hosted Ubuntu, with a read-only token |

- Forgejo ignores `.github/workflows` when `.forgejo/workflows` exists, so a
  change to one copy must be made to the other in the same commit. The gate's
  copies check enforces this.
- No job needs the Docker socket.
- Every job pins its image by digest. The gate and the audit use
  `ghcr.io/astral-sh/uv:<version>-python3.13-trixie`, and the `service` job
  uses the Dockerfile's base image.
- On GitHub, the `service` job passes its token to `install.sh`.
  `camoufox fetch` calls GitHub's API, and shared runners often hit its
  anonymous rate limit.

| Workflow | Runs |
|---|---|
| `quality.yml`, jobs `gate` and `service` | On every push to `main` and every pull request into it |
| `audit.yml` | Mondays at 11:17 UTC, or on demand |

The `gate` job fails on any of the following:

- a secret in a new commit (gitleaks)
- a ruff finding, or a file that `ruff format` would change
- a Semgrep finding
- a mypy error
- a hadolint warning
- a known vulnerability that the change adds to `service/requirements.txt`
  or `uv.lock` (osv-scanner)
- a `service` job, in either copy of `quality.yml`, whose image does not match
  the Dockerfile's base
- two copies of a workflow that differ other than as
  `.github/workflow-diffs/<name>.diff` records
- a failing MCP test

The `service` job fails on any of the following:

- `install.sh` fails on the base image
- the smoke check fails
- a test file fails, other than one that `NOT_IN_CI` names
- `entrypoint.sh --print-rules` fails or prints nothing, or `nft` reports an
  error in the rules it prints

The audit fails on any known vulnerability in `service/requirements.txt` or
`uv.lock` on `main`.

### The workflow copies

`.github/workflow-diffs/<name>.diff` records the lines in which the two copies
of a workflow differ: the runner label, the token's permissions and git
username, git's `safe.directory`, the `service` job's source download, and the
token `install.sh` gets on GitHub. After a deliberate change to one copy,
record it and commit the `.diff` files with the change:

```bash
python3 .github/workflow-diffs/check.py --write
```

`python3 .github/workflow-diffs/check.py` alone checks the copies. It uses
Python's difflib, so it gives the same answer on a Mac and in CI.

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
| The `service` job | `service/` or `tests/` |

A change to either copy of `quality.yml` runs every check, as does a failure
in `changes`.

### How the checks run

- ruff, ruff format, Semgrep and mypy check the whole tree. Each tool receives
  the tracked files by name, so an exclude in a config cannot drop a file.
- gitleaks and osv-scanner check only what the change adds, compared with the
  commit before the push or with the pull request's merge base.
- osv-scanner reads `osv-scanner.toml` from that base commit. An advisory
  accepted there counts from the next change on. A new pin with an advisory
  to accept therefore takes two pull requests: the acceptance first, with
  its reason and `effectiveUntil`, then the pin.
- The gate scans copies of the lock files in a directory of their own, so an
  `osv-scanner.toml` that a change adds beside a lock file is never read.
- Inline suppressions are disabled: ruff runs with `--ignore-noqa` and Semgrep
  with `--disable-nosem`. To accept a ruff finding, add a per-file ignore to
  `pyproject.toml` with the reason. To turn off a Semgrep rule, name it in
  `quality.yml` with the reason.
- mypy checks against the service's real dependencies. The gate installs
  `service/requirements.txt` into its own venv and runs
  `uv run mypy --python-executable <venv python>`. Those wheels are for x86_64
  Linux only, so on another platform, install the same versions without the
  hashes.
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

The job's limit is 40 minutes. The smoke check and each test file get 10
minutes. A file that runs out reads as one that did not run to the end, and
the rest still run.

## GitHub repository settings

| Setting | Value |
|---|---|
| Secret scanning | On, with push protection |
| Secret scanning's non-provider patterns and validity checks | Off |
| Dependabot alerts | On |
| Dependabot security update pull requests | Off |
| Code scanning (CodeQL) | Not set up |
| Private vulnerability reporting | On (see [SECURITY.md](../SECURITY.md)) |
| Actions allowed | This repository's workflows only |
| Default workflow token | Read-only, and cannot approve pull requests |
| Workflows from outside contributors | Run only after a maintainer approves them |
| `main` | No deletion or force push; changes need a pull request with `gate` and `service` passing; admins can bypass |

The Actions, token and outside-contributor settings prevent a pull request
from turning the CI against the repository.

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
- the weekly `uv.lock` refresh of the CI tools

uv itself is bumped by hand in both workflows. The image's uv must be at least
as new as the uv that last wrote `uv.lock`, or `uv sync --locked` may refuse
the lock file.

`requirements.txt` is also re-locked by hand. Renovate's `pip_requirements`
manager cannot read the one-line `--hash` form, and its hash rewrite would list
wheels for every platform. Updates to new CPython minor versions are disabled
for the same reason, because the lock holds cp313 wheels.

## Re-locking requirements.txt

Each package is pinned by sha256 to the one wheel pip installs on Python 3.13
slim-bookworm. To re-lock:

1. Resolve `camoufox==<version>` and `aiohttp` with `uv pip compile` for
   Python 3.13.
2. Download those versions with
   `pip download --only-binary=:all: --python-version 3.13` for the manylinux
   x86_64 platforms.
3. Hash the wheels it selects, and write each line as
   `name==version --hash=sha256:...`.

Run the session tests after any Camoufox or Playwright upgrade. They depend on
the undocumented `aria-ref=` selector and on `aria_snapshot(mode="ai")`.

## The browser build

`service/browser.lock` pins the Camoufox browser build that `camoufox fetch`
installs: its version, its build, and the sha256 that camoufox recorded for
its archive. camoufox checks the download against the sha256 its GitHub
release lists. `browser.lock` makes each new build a reviewed change.

After `camoufox fetch`, `install.sh` reads the `version.json` that camoufox
writes beside the build, and fails on any difference from `browser.lock`. The
failure names both builds. A missing `browser.lock`, or one without a field,
fails the install too.

To move to a new build, usually with a camoufox upgrade in
`requirements.txt`:

1. Build the image. `install.sh` fails and names the version, build and
   sha256 it installed.
2. Review the new Camoufox release.
3. Write those three values into `service/browser.lock`, and commit it with
   the upgrade.
4. Rebuild the test image and run every test file.

The service's log names the running build when the browser launches:
`browser launched (identity=... version=... sha256=...)`, with the first 8 hex
digits of the recorded sha256.

`tests/session_many_test.py` also prints whether Playwright's
`route_web_socket` takes effect under the browser. If a new build makes it
work, the test prints a line that says so.

## Releases

Versions follow semantic versioning within 0.x. A release that adds a feature,
or changes what a caller sees, raises the minor version. A release of fixes
alone raises the patch version.

The version is set in two files:

| File | Name | Reported |
|---|---|---|
| `service/rynocrawl/__init__.py` | `__version__` | On `GET /` and in the service's start line |
| `mcp/server.py` | `VERSION` | To the client's MCP host, in `serverInfo` |

The client is often copied on its own onto other hosts, so it carries the
number itself. Its tests fail when the two files differ, and when the newest
heading in `CHANGELOG.md` names another version. The version in
`pyproject.toml` is `0` and never changes, so a release leaves `uv.lock` alone.

To cut a release:

1. Open a pull request that sets the new version in both files and adds the
   release's notes to the top of `CHANGELOG.md`, under `## <version> - <date>`.
   The date is the day the pull request merges.
2. Merge it once CI passes.
3. Tag the merge commit, signed, and push the tag:

   ```bash
   git fetch origin
   git tag -s v<version> -m "rynocrawl <version>" <merge commit>
   git push origin v<version>
   ```

4. On GitHub, publish a release from the tag, with the version's
   `CHANGELOG.md` section as its notes.

A deployment names a release by its tag. Between releases, `main` reports the
version of the last release.
