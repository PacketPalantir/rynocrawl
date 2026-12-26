"""rynocrawl: a self-hosted browser service for AI agents.

The service drives Camoufox, a Firefox build, and listens on two ports. It exits
at start when neither is set.

  - API_PORT: the /v2 HTTP API, which scrapes, searches, maps and crawls. It
    implements part of Firecrawl's v2 API and refuses request fields it does not
    know, so some Firecrawl clients do not work. "Firecrawl compatibility" in
    docs/api.md lists the differences.
  - SESSION_PORT: browser sessions, in which an agent clicks and types. An agent
    can hand its session to a person (docs/browser-sessions.md).

These constraints span modules:

  - Every load and every session connects through a Guard (guard.py), which checks
    each address. The egress rules (egress.py) apply to a connection that bypasses
    the Guard. Keep both: they fail independently.
  - Every page load needs the Pacer's permission (pacing.py). All callers share one
    public address, so a site that blocks one of them blocks them all.
  - The API, the sessions and the health check share one event loop. Work that can
    run long, such as reading a PDF or converting a page, runs in a worker process
    that can be killed (worker.py). The watchdog exits the process when the loop
    stalls for WATCHDOG_S (watchdog.py).
  - Loads and sessions share one browser and one identity, and each has a browser
    context of its own. A session starts from its account's cookie jar or the
    site's. It never saves its cookies to the site's jar. A handoff that clears a
    bot wall adds the wall's cookies to it (handoff.py).

docs/configuration.md covers the settings, the limits and the outcome log line.
SECURITY.md covers the threats and the control for each.
"""

# The release this tree is: tagged v<version> on the commit that sets it, and
# reported on GET / and in the start line. The MCP client's VERSION is the same
# number, and its tests fail when the two differ.
__version__ = "0.3.2"
