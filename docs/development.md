# Developing rynocrawl

How the code is laid out, how it is tested, what the CI gate checks, and how
the dependencies are kept current. Running the service is in the
[README](../README.md).

## Layout

| Path | What it is |
|---|---|
| `service/` | `service.py`, which starts the service, its `Dockerfile` and `install.sh`, and `requirements.txt` |
| `service/rynocrawl/` | The service's code, a module per job: `browser`, `pacing`, `loading`, `guard`, the session modules, the API's, and `main` |
| `tests/session_test.py` | The session API's tests |
| `tests/api_test.py` | The `/v2` API's tests, with a stub SearXNG |
| `mcp/` | The MCP client, `server.py`, its tests and its [README](../mcp/README.md) |

The package docstring in `service/rynocrawl/__init__.py` describes the whole
service.

## Tests

The README has the commands. Inside the container, every page the service
tests drive is a server on 127.0.0.1, and search goes to a stub, so no test
loads a real site or searches for real.

| Variable | Effect |
|---|---|
| `ONLY=<text>` | Runs only the tests whose names contain it |
| `SERVICE_FILE=<path>` | Tests the package beside that copy of `service.py` in place of the image's `/app/service.py` |

## CI

CI runs on Forgejo Actions from `.forgejo/workflows`, on any runner that
offers the `docker` label, which is the Forgejo runner's default: Docker per
job and the internet. No job needs the Docker socket. The same workflows run on
GitHub Actions from `.github/workflows`, on GitHub-hosted Ubuntu runners, with
a token that can only read the repository. The GitHub service job hands that
token to `install.sh`, because `camoufox fetch` reads GitHub's API and shared
runners often meet its anonymous rate limit. Forgejo reads only
`.forgejo/workflows` when it exists, so each forge runs its own copy. A change
to one copy goes in the other in the same commit; the gate's image check
compares both copies' service job with the Dockerfile. Each job names its own image by digest, so the
runner's image is never used. The gate and the audit run on uv's
`ghcr.io/astral-sh/uv:<version>-python3.13-trixie`, and the `service` job on
the Dockerfile's base.

| Workflow | When |
|---|---|
| `.forgejo/workflows/quality.yml`, job `gate` | Every push to `main`, every PR into it |
| `.forgejo/workflows/quality.yml`, job `service` | The same |
| `.forgejo/workflows/audit.yml` | Mondays 11:17 UTC, or by hand |

The `gate` job fails on any of these:

- a secret in a new commit (gitleaks)
- a ruff finding, or a file that `ruff format` would change
- a Semgrep finding
- a mypy error
- hadolint at warning level
- a known vulnerability the change adds to `requirements.txt` (osv-scanner)
- the `service` job's image not being the Dockerfile's base
- a failing MCP test

The `service` job fails when `service/install.sh` fails on the base image, or
when the smoke, session or API tests fail.

A first job, `changes`, reads which files the change touches, and the rest
skip what has nothing to check. A skipped check passes, and the gate's report
names it.

| Check | Runs when the change touches |
|---|---|
| gitleaks, the image check | always |
| ruff lint, Semgrep, mypy | Python files, `pyproject.toml` or `uv.lock`; Semgrep also `service/Dockerfile`, mypy also `service/requirements.txt` |
| ruff format | the same as ruff lint, or any Markdown file |
| hadolint | `service/Dockerfile` or `.hadolint.yaml` |
| the MCP tests | `mcp/` |
| osv-scanner | `service/requirements.txt` |
| the `service` job | `service/` or `tests/` |

A change to either copy of `quality.yml` runs everything. If `changes` itself
fails, every check runs. The audit fails on any known
vulnerability in `requirements.txt` on `main`.

ruff, the format check, Semgrep and mypy judge the whole tree, and each is
handed the tracked files by name, so an exclude in a config cannot drop a
file. gitleaks and osv-scanner judge what the change adds, against the commit
before the push or a PR's merge base. Run `uv run ruff format` before
committing.

No finding is silenced on its line: ruff runs with `--ignore-noqa` and Semgrep
with `--disable-nosem`. An accepted ruff finding is a per-file-ignore in
`pyproject.toml` with its reason, and a Semgrep rule that is off is named in
`quality.yml` with its reason. mypy checks against the service's own
libraries: the gate installs `service/requirements.txt` into a venv of its own
and runs `uv run mypy --python-executable <that venv's python>`. Those wheels
are x86_64 Linux only, so on another platform install the same versions
without the hashes.

The Python tools are locked in `uv.lock` (`uv sync --group dev`). gitleaks,
hadolint, osv-scanner and a snapshot of the open Semgrep rules are fetched by
version and checked by sha256. Settings live in `pyproject.toml` (ruff and
mypy), `.hadolint.yaml`, and `osv-scanner.toml`, which holds accepted
advisories with an `effectiveUntil` date. A check whose tool did not run to the
end (a crash, a failed download, a config it cannot read) fails the run too,
and the report lists it apart from findings.

The `service` job tests the service in its own runtime without building the
image, since a job has no Docker socket. It runs on the Dockerfile's base image
by the same digest, installs with `service/install.sh` as the Dockerfile does,
and runs the tests as `camoufox` with `SERVICE_FILE` pointing at the checkout.
A job cannot drop its network either. Once the installs are done, `/etc/hosts`
puts the four fixture names on 127.0.0.1, the resolver points at nothing, and
the job proves no other name resolves before a test starts. Every page load
goes through the service's guard, and the tests fail on any address the
service's own check would let through.

## Repository settings on GitHub

The GitHub repository adds GitHub's own checks to the CI, and settings that
keep a public repository's CI from being turned against it.

| Setting | Value |
|---|---|
| Secret scanning | on, with push protection |
| Dependabot alerts | on |
| Dependabot security update pull requests | off |
| Private vulnerability reporting | on (see [SECURITY.md](../SECURITY.md)) |
| Actions allowed | the repository's own workflows only |
| Default workflow token | read-only, cannot approve pull requests |
| Workflows from outside contributors | run after a maintainer approves them |
| `main` | no deletion or force push; a pull request with `gate` and `service` passing; admins may bypass |

Secret scanning and push protection catch known token formats, and gitleaks
in the gate catches the rest, in every commit a change adds. Dependabot's
security update pull requests are off because dependencies move through
Renovate and the hand re-lock described below; its alerts stay on.

Two things are not set up. GitHub's code scanning (CodeQL) is not configured,
because Semgrep in the gate runs over the whole tree. Secret scanning's
non-provider patterns and validity checks are off, because gitleaks covers
generic secrets.

## Dependency updates

Renovate opens PRs, and CI judges them like any other. `renovate.json` limits
it to:

- digest refreshes of the `python:3.13-slim-bookworm` base image, in the
  Dockerfile and the `service` job alike
- digest refreshes of the uv image the gate and the audit run on
- the weekly `uv.lock` refresh of the CI tools

A new uv is a hand bump in both workflows. The image's uv must be no older
than whichever uv last wrote `uv.lock`, or `uv sync --locked` can refuse it.

`requirements.txt` is re-locked by hand. Renovate's `pip_requirements` manager
cannot read the one-line `--hash` form, and its hash rewrite would list every
platform's wheels. A new CPython minor is off for the same reason: the lock is
cp313 wheels.

## Re-locking requirements.txt

Every package is pinned by sha256 to the one Linux wheel pip installs on
Python 3.13 slim-bookworm. To re-lock:

1. Resolve `camoufox==<version>` and `aiohttp` with `uv pip compile` for
   Python 3.13.
2. Download those versions with
   `pip download --only-binary=:all: --python-version 3.13` for the manylinux
   x86_64 platforms.
3. Hash the wheels it picks, and write each as `name==version --hash=sha256:...`.

Run the session tests after any Camoufox or Playwright bump. They pin the
undocumented `aria-ref=` selector and `aria_snapshot(mode="ai")`.
