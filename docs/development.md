# Developing rynocrawl

To run the service, see the [README](../README.md).

## Layout

| Path | Contents |
|---|---|
| `service/` | `service.py` (the entry point), `Dockerfile`, `install.sh` and `requirements.txt` |
| `service/rynocrawl/` | The service code, one module per job |
| `tests/session_test.py` | Tests for browser sessions |
| `tests/api_test.py` | Tests for the `/v2` API, with a stub SearXNG |
| `mcp/` | The MCP client `server.py`, its tests and its [README](../mcp/README.md) |
| `docs/` | Configuration, API and browser session guides, and this page |

The docstring in `service/rynocrawl/__init__.py` describes the whole service.

## Tests

The service tests run inside the image with networking disabled. Every page
they load comes from a test server on 127.0.0.1, and searches go to a stub.

```bash
# the MCP client, against a fake API on 127.0.0.1
python3 -I mcp/test_server.py

# the service, inside its image
docker build -t rynocrawl-test service/
for t in tests/session_test.py tests/api_test.py; do
  docker run --rm -i --network none --shm-size 1g --memory 2g \
    --add-host site.test:127.0.0.1 --add-host other.test:127.0.0.1 \
    --add-host inside.test:127.0.0.1 --add-host denied.test:127.0.0.1 \
    rynocrawl-test python -I - < "$t" || break
done
```

| Variable | Effect |
|---|---|
| `ONLY=<text>` | Runs only the tests whose names contain the text |
| `SERVICE_FILE=<path>` | Tests the package next to that `service.py`, in place of the image's `/app/service.py` |

## CI

Each forge runs its own copy of the workflows.

| Forge | Workflows | Runner |
|---|---|---|
| Forgejo | `.forgejo/workflows` | Any runner with the default `docker` label |
| GitHub | `.github/workflows` | GitHub-hosted Ubuntu, with a read-only token |

- Forgejo ignores `.github/workflows` when `.forgejo/workflows` exists, so a
  change to one copy must be made to the other in the same commit.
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
- a known vulnerability that the change adds to `requirements.txt`
  (osv-scanner)
- a `service` job, in either copy of `quality.yml`, whose image does not match
  the Dockerfile's base
- a failing MCP test

The `service` job fails if `install.sh` fails on the base image, or if the
smoke, session or API tests fail.

The audit fails on any known vulnerability in `requirements.txt` on `main`.

### What a change runs

The first job, `changes`, lists the files that a change touches, and each
check runs only if its files are among them. A skipped check counts as passed
and is listed in the gate's report.

| Check | Runs when the change touches |
|---|---|
| gitleaks, the image check | Always |
| ruff lint | Python files, `pyproject.toml` or `uv.lock` |
| Semgrep | The same, or `service/Dockerfile` |
| mypy | The same, or `service/requirements.txt` |
| ruff format | The same, or any Markdown file |
| hadolint | `service/Dockerfile` or `.hadolint.yaml` |
| The MCP tests | `mcp/` |
| osv-scanner | `service/requirements.txt` |
| The `service` job | `service/` or `tests/` |

A change to either copy of `quality.yml` runs every check, as does a failure
in `changes`.

### How the checks run

- ruff, ruff format, Semgrep and mypy check the whole tree. Each tool receives
  the tracked files by name, so an exclude in a config cannot drop a file.
- gitleaks and osv-scanner check only what the change adds, compared with the
  commit before the push or with the pull request's merge base.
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

A job also cannot disable its own network. Once the installs finish, the job
isolates itself:

1. `/etc/hosts` maps the four fixture names to 127.0.0.1.
2. `/etc/resolv.conf` points at 127.0.0.1, where no DNS server listens.
3. The job confirms that no other name resolves.

Every page load goes through the service's guard, and the tests fail if a load
reaches an address that the real guard would allow. This keeps every test off
real sites.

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
