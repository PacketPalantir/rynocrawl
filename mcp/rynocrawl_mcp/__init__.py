"""rynocrawl's MCP client. mcp/server.py is its entry point: it loads this package from
the directory beside it and runs main().

The modules, each importing only from those above it:
  errors        ToolError and NoAnswer
  settings      every setting from the environment, and the constants the rest share
  state         the profile main() sets, and this process's browser session
  pinning       the openers: no proxy, no redirect, and TLS pinned for the session API
  arguments     each tool's parameters, their schema and their checks
  targets       rule 5: no URL that reaches an internal address
  service_api   api(), post(), the /v2 API's key, the words for each refusal, and the
                service's limits
  masking       every typed secret masked in each form, and trim()
  tokens        the session token from the keychain or a file, and --login
  session       the session API and the browser_* tools that drive it
  handoff       browser_handoff and browser_handoff_wait
  vault         browser_type_secret
  web           search, scrape, map and crawl
  instructions  what the client tells the agent at the start
  tools         the tool table, what each profile offers, and call_tool()
  stdio         MCP over stdio: JSON-RPC 2.0, one line a message
  modes         the modes main() runs, and --self-test
"""
