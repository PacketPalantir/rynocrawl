# Contributing

## Reporting a bug

Open an issue with the request you sent, the response you received and the
rynocrawl commit you are running. Report security problems privately, as
described in [SECURITY.md](SECURITY.md).

## Submitting a pull request

1. Run the tests described in [docs/development.md](docs/development.md#tests).
2. Run `uv run ruff format` before committing.
3. If you change a workflow, make the same change to its other copy, and run
   `python3 .github/workflow-diffs/check.py`.
   [docs/development.md](docs/development.md#the-workflow-copies) explains
   the copies.
4. Open the pull request against `main`.

CI runs the `gate` and `service` jobs on every pull request, and both must pass
before it is merged. Workflows from outside contributors run after a
maintainer approves them.

[docs/development.md](docs/development.md) covers the code layout, every CI
check and how dependencies are updated.
