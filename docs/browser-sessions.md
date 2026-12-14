# Browser sessions

A browser session gives an agent its own tab on the server, where it can
click, type and scroll. Sessions handle what a single page load cannot, such
as cookie banners, logins and forms.

Sessions run on a separate port over TLS. The service generates a self-signed
certificate on first start and keeps it in `/data`. Clients verify the
certificate by its pin, and each agent authenticates with its own token.

## Enabling sessions

1. Generate a token and its SHA-256 hash for each agent:

   ```bash
   token="$(openssl rand -hex 32)"
   printf %s "$token" | sha256sum | cut -c1-64
   ```

   The agent keeps the token. rynocrawl needs only the hash.
2. Add each agent to `SESSION_CALLERS` as `name:mode:hash`. An agent in `act`
   mode can submit forms and type passwords. An agent in `browse` mode can
   only read pages.
3. Set `SESSION_SOURCES` to the networks your agents connect from.
4. Set `SESSION_PORT` (3010 in these examples) and publish that port.
5. Read the certificate's pin from inside the container and give it to each
   agent:

   ```bash
   docker exec rynocrawl python -I /app/service.py --tls-pin
   ```

   Do not fetch the pin over the network, because that would trust whatever
   answered.

The other session settings are listed in
[Configuration](configuration.md#browser-sessions).

## Clients

The [MCP client](../mcp/README.md) offers a `browser_*` tool for each action
and can run as a browser-only client for another agent.
