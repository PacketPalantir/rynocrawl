# Security policy

## Reporting a vulnerability

Report it privately through GitHub: open the repository's **Security** tab
and choose **Report a vulnerability**. That opens an advisory that only you
and the maintainer can see. Please do not open a public issue for a security
problem.

A useful report says what is affected, how to reproduce it, and what an
attacker gains.

## Scope

In scope:

- the service in `service/`: the guard that refuses private addresses, the
  `/v2` API, browser sessions and their TLS pinning and tokens
- the MCP client in `mcp/`
- the CI workflows in `.github/workflows` and `.forgejo/workflows`

Out of scope, and best reported upstream:

- [Camoufox](https://github.com/daijro/camoufox), the browser
- [SearXNG](https://github.com/searxng/searxng), the search backend
- a deployment that publishes the `/v2` API to an untrusted network. The API
  has no authentication by design, and the README says to keep it on
  localhost or a trusted network.

## How the code is checked

Every pull request into `main`, and every push to it, is checked for
committed secrets, known-vulnerable dependencies and static-analysis findings.
[docs/development.md](docs/development.md) lists each check and the
repository's settings.
