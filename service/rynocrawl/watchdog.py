"""The watchdog: a stalled event loop ends the process, so its restart policy starts it again.

The API, the sessions and the health check all run on one asyncio loop. A call
that blocks the loop stops all three, and a restart policy never acts on a
process that is still alive. A thread asks the loop to answer once a second.
When an answer is WATCHDOG_S seconds late, the thread logs where the loop is
stuck and exits the process with status 70.
"""

import asyncio
import logging
import os
import sys
import threading
import time
import traceback

from .base import log, whole


# Seconds the event loop may go without running before the process exits; 0 turns the watchdog off.
WATCHDOG_S = whole("WATCHDOG_S", 120, 0, 86400)


EXIT_STATUS = 70  # EX_SOFTWARE in sysexits.h


def where(thread_id):
    """file:line in function for the innermost frame the thread is running, or "unknown"."""
    frame = sys._current_frames().get(thread_id)
    if frame is None:
        return "unknown"
    last = traceback.extract_stack(frame)[-1]
    return "%s:%s in %s" % (os.path.basename(last.filename), last.lineno, last.name)


def watch(loop, loop_thread, limit):
    """Ask the loop to answer once a second, and exit the process when an answer is limit seconds late."""
    answered = threading.Event()
    while True:
        answered.clear()
        asked = time.monotonic()
        try:
            # The loop sets the event a second after it reads the ask, so its
            # own timer paces the asks.
            loop.call_soon_threadsafe(loop.call_later, 1, answered.set)
        except RuntimeError:  # the loop has closed: the service is stopping
            return
        if answered.wait(limit + 1) or not loop.is_running():
            continue
        log.error(
            "watchdog: the event loop has not run for %ds (WATCHDOG_S is %d), stuck at %s; exiting",
            time.monotonic() - asked,
            limit,
            where(loop_thread),
        )
        for handler in logging.getLogger().handlers:
            handler.flush()
        os._exit(EXIT_STATUS)


def start():
    """Watch the running loop from a daemon thread, unless WATCHDOG_S is 0. Call it on the loop."""
    if WATCHDOG_S <= 0:
        log.info("watchdog off (WATCHDOG_S is 0)")
        return
    loop = asyncio.get_running_loop()
    threading.Thread(
        target=watch, args=(loop, threading.get_ident(), WATCHDOG_S), name="watchdog", daemon=True
    ).start()
