#!/usr/bin/env python3
"""rynocrawl's MCP client, run from a checkout or a copy: python3 -I mcp/server.py

It uses only the standard library and requires Python 3.11 or later. This file finds the
rynocrawl_mcp package beside it and starts it. rynocrawl_mcp/main.py gives the arguments and
the settings, and README.md in this directory covers every mode.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

# The client's code is the rynocrawl_mcp directory beside this file. A deploy copies
# the two together, and may give this file another name. python3 -I leaves this file's
# directory off sys.path, so the package is loaded by its own path, found from this
# file's real one. Its modules are found in the package's directory alone. Nothing in
# the working directory or on sys.path can stand in for any of them.
PACKAGE = "rynocrawl_mcp"


def package():
    """The rynocrawl_mcp package from the directory beside this file, and from no other."""
    where = Path(__file__).resolve().parent / PACKAGE
    loaded = sys.modules.get(PACKAGE)
    if loaded is not None:
        if getattr(loaded, "__path__", None) != [str(where)]:
            sys.exit(f"rynocrawl-mcp: {PACKAGE} is already loaded from somewhere other than {where}.")
        return loaded
    init = where / "__init__.py"
    spec = importlib.util.spec_from_file_location(PACKAGE, init, submodule_search_locations=[str(where)])
    if not init.is_file() or spec is None or spec.loader is None:
        sys.exit(
            f"rynocrawl-mcp: {where} is missing. The client is this file and that directory, copied together."
        )
    # The one file never wrote bytecode, and a run writes none beside the package either,
    # so a deploy finds only the files it copied.
    sys.dont_write_bytecode = True
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


package()

from rynocrawl_mcp.launch import run

if __name__ == "__main__":
    sys.exit(run())
