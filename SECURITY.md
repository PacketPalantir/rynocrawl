# Security policy

## Reporting a vulnerability

Report it privately on GitHub. Open the repository's **Security** tab and
choose **Report a vulnerability**. Only you and the maintainer can see the
report. Please don't open a public issue.

A useful report covers:

- what is affected
- how to reproduce it
- what an attacker gains

## Scope

In scope:

- the service in `service/`, including the private-address guard, the `/v2`
  API, browser sessions, TLS pinning and session tokens
- the MCP client in `mcp/`
- the CI workflows in `.github/workflows` and `.forgejo/workflows`

Out of scope:

- [Camoufox](https://github.com/daijro/camoufox), the browser. Report it
  upstream.
- [SearXNG](https://github.com/searxng/searxng), the search backend. Report it
  upstream.
- A deployment that exposes the `/v2` API to an untrusted network. The API has
  no authentication by design. The README says to keep it on localhost or a
  trusted network.

## How the code is checked

CI checks every push to `main` and every pull request into it. It looks for
committed secrets, vulnerable dependencies and static-analysis findings.
[docs/development.md](docs/development.md) lists each check and the
repository's settings.
