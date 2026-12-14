# Developing rynocrawl

To run the service, see the [README](../README.md).

## Layout

| Path | What it is |
|---|---|
| `service/` | `service.py` (the entry point), `Dockerfile`, `install.sh`, `requirements.txt` |
| `service/rynocrawl/` | The service code, one module per job |
| `tests/session_test.py` | Tests for browser sessions |
| `tests/api_test.py` | Tests for the `/v2` API, with a stub SearXNG |
| `mcp/` | The MCP client `server.py`, its tests and its [README](../mcp/README.md) |

The docstring in `service/rynocrawl/__init__.py` describes the whole service.

## Tests

The service tests run inside the image with networking off. Every page they
load comes from a test server on 127.0.0.1. Search goes to a stub.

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
| `SERVICE_FILE=<path>` | Tests the package next to that `service.py`. The default is the image's `/app/service.py` |

## CI

Each forge runs its own copy of the workflows.

| Forge | Workflows | Runner |
|---|---|---|
| Forgejo | `.forgejo/workflows` | Any runner with the `docker` label (the default) |
| GitHub | `.github/workflows` | GitHub-hosted Ubuntu, with a read-only token |

- Forgejo ignores `.github/workflows` when `.forgejo/workflows` exists. Change
  both copies in the same commit.
- No job needs the Docker socket.
- Every job pins its image by digest. The gate and the audit use
  `ghcr.io/astral-sh/uv:<version>-python3.13-trixie`. The `service` job uses
  the Dockerfile's base image.
- On GitHub, the `service` job passes its token to `install.sh`. This is
  because `camoufox fetch` calls GitHub's API. Shared runners often hit the
  anonymous rate limit.

| Workflow | Runs |
|---|---|
| `quality.yml`, jobs `gate` and `service` | On every push to `main` and every PR into it |
| `audit.yml` | Mondays at 11:17 UTC, or by hand |

The `gate` job fails on any of these:

- a secret in a new commit (gitleaks)
- a ruff finding, or a file `ruff format` would change
- a Semgrep finding
- a mypy error
- a hadolint warning
- a known vulnerability the change adds to `requirements.txt` (osv-scanner)
- a `service` job, in either copy of `quality.yml`, whose image doesn't match
  the Dockerfile's base
- a failing MCP test

The `service` job fails if `install.sh` fails on the base image. It also fails
if the smoke, session or API tests fail.

The audit fails on any known vulnerability in `requirements.txt` on `main`.

### What a change runs

The first job, `changes`, lists the files a change touches. Each check runs
only if its files changed. A skipped check counts as passed. The gate's report
lists it.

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

Changing either `quality.yml` runs every check. So does a failure in
`changes`.

### How the checks run

- ruff, ruff format, Semgrep and mypy check the whole tree. They get the
  tracked files by name. A config exclude can't drop a file.
- gitleaks and osv-scanner check only what the change adds. They compare
  against the commit before the push or the PR's merge base.
- Inline suppressions don't work. ruff runs with `--ignore-noqa`. Semgrep runs
  with `--disable-nosem`.
- To accept a ruff finding, add a per-file ignore to `pyproject.toml` with the
  reason. To turn off a Semgrep rule, name it in `quality.yml` with the reason.
- mypy checks against the service's real dependencies. The gate installs
  `service/requirements.txt` into its own venv. Then it runs
  `uv run mypy --python-executable <venv python>`.
- Those wheels are x86_64 Linux only. On another platform, install the same
  versions without the hashes.
- If a tool doesn't finish, its check fails. A crash, a failed download or an
  unreadable config all count. The report lists these apart from findings.

Run `uv run ruff format` before you commit.

`uv.lock` pins the Python tools. Install them with `uv sync --group dev`.
gitleaks, hadolint, osv-scanner and the Semgrep rules are downloaded by
version and checked by sha256.

| File | Settings for |
|---|---|
| `pyproject.toml` | ruff and mypy |
| `.hadolint.yaml` | hadolint |
| `osv-scanner.toml` | osv-scanner. Each accepted advisory has an `effectiveUntil` date |

### The service job

Jobs have no Docker socket. The `service` job can't build the image. It sets
up the same runtime by hand:

1. Start from the Dockerfile's base image, at the same digest.
2. Install with `service/install.sh`, as the Dockerfile does.
3. Run the tests as the `camoufox` user, with `SERVICE_FILE` pointing at the
   checkout.

A job can't turn off its network either. After the installs:

1. `/etc/hosts` maps the four fixture names to 127.0.0.1.
2. The resolver is pointed at nothing.
3. The job checks that no other name resolves.

Every page load goes through the service's guard. The tests fail if a load
reaches an address the real guard would allow. No test can reach a real site.

## GitHub repository settings

| Setting | Value |
|---|---|
| Secret scanning | On, with push protection |
| Secret scanning's non-provider patterns and validity checks | Off |
| Dependabot alerts | On |
| Dependabot security update pull requests | Off |
| Code scanning (CodeQL) | Not set up |
| Private vulnerability reporting | On. See [SECURITY.md](../SECURITY.md) |
| Actions allowed | This repository's workflows only |
| Default workflow token | Read-only. Can't approve pull requests |
| Workflows from outside contributors | Run only after a maintainer approves |
| `main` | No deletion or force push. Needs a PR with `gate` and `service` passing. Admins can bypass |

The Actions, token and outside-contributor settings stop a pull request from
turning the CI against the repository.

Some of GitHub's checks are off because the gate already covers them:

- Secret scanning's non-provider patterns. gitleaks finds generic secrets in
  every new commit.
- CodeQL. Semgrep scans the whole tree.
- Dependabot pull requests. Renovate and the hand re-lock below handle
  updates. Dependabot alerts stay on.

## Dependency updates

Renovate opens PRs. CI checks them like any other PR. `renovate.json` limits
Renovate to:

- digest updates of the `python:3.13-slim-bookworm` base image, in the
  Dockerfile and the `service` job
- digest updates of the uv image the gate and the audit use
- the weekly `uv.lock` refresh of the CI tools

Bump uv by hand in both workflows. The image's uv must be at least as new as
the uv that last wrote `uv.lock`. Otherwise `uv sync --locked` may refuse it.

Re-lock `requirements.txt` by hand. Renovate's `pip_requirements` manager
can't read the one-line `--hash` form. Its hash rewrite would also list wheels
for every platform. New CPython minor versions are off too, because the lock
holds cp313 wheels.

## Re-locking requirements.txt

Each package is pinned by sha256 to the one wheel pip installs on Python 3.13
slim-bookworm. To re-lock:

1. Resolve `camoufox==<version>` and `aiohttp` with `uv pip compile` for
   Python 3.13.
2. Download those versions with
   `pip download --only-binary=:all: --python-version 3.13` for the manylinux
   x86_64 platforms.
3. Hash the wheels it picks. Write each line as
   `name==version --hash=sha256:...`.

Run the session tests after any Camoufox or Playwright bump. They depend on
the undocumented `aria-ref=` selector and `aria_snapshot(mode="ai")`.
