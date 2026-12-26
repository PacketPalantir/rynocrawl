"""How the client starts, from server.py or as the installed command rynocrawl-mcp.

The settings are read from the environment when the settings module is imported, so the
saved connection must be in the environment before that. The imports below wait for it.
"""

from __future__ import annotations

import sys

from . import connection


def run():
    """The exit status of one run with the process's own arguments."""
    if sys.argv[1:] == ["connect"]:
        from .connect import connect

        return connect()
    argv = connection.use(sys.argv)
    from .main import main

    return main(argv)
