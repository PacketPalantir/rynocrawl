"""What this process holds while it runs: its profile, which main() sets once from its
arguments, and its browser session, which every browser tool shares."""

from __future__ import annotations

import threading
from typing import Any


# Who is running this client. The default is the full client, with every tool and
# the token in the keychain. main() switches it for --browser-only: the browser
# tools alone, and a token file or a relay. Behind a relay the client holds no
# token and cannot resolve names, so the service's own guard is the only address
# check.
PROFILE: dict[str, Any] = {"browser_only": False, "token_file": None, "relay": None, "resolve": True}


# This process's session. The service lets a token hold several, one for each
# conversation, and each process keeps the id of its own. "lost" is the window
# (sent, gave up) of an open that got no answer, whose session this process may
# hold without knowing its id; browser_close force ends that one only.
_browser: dict[str, Any] = {"id": None, "token": None, "lost": None}
_browser_lock = threading.Lock()  # one action at a time, in the order Claude sent them
