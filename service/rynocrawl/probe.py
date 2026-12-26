"""Whether the browser still loads a page: loads() has it load one this service answers
itself, over the way every page takes, a context behind a SOCKS5 proxy. No
request leaves the container, so an exit that is down or a slow site does not
make it fail.
"""

import asyncio
import contextlib

from .base import log, log_line
from .guard import Guard

# A name no site can have (RFC 6761). The proxy below answers for it alone.
NAME = "probe.invalid"

PAGE = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"

# Seconds to close the probe's page and context. One that will not close stays open
# until the browser is next relaunched.
SHUT_S = 5


class Inward(Guard):
    """A Guard that takes the browser to PAGE for NAME, and refuses every other name.
    It resolves nothing and connects to nothing but its own server."""

    def __init__(self):
        super().__init__(lambda host, why: None)
        self.site = None

    async def start(self):
        self.site = await asyncio.start_server(answer, "127.0.0.1", 0)
        await super().start()

    async def close(self):
        await super().close()
        if self.site is not None:
            self.site.close()

    async def connect(self, host, port, reply):
        if host != NAME or self.site is None:
            await reply(2)
            return None
        upstream = await asyncio.open_connection(*self.site.sockets[0].getsockname())
        await reply(0)
        return upstream


async def answer(reader, writer):
    """PAGE, for whatever is asked."""
    with contextlib.suppress(OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(PAGE)
        await writer.drain()
    writer.close()


async def loads(browser, seconds):
    """Whether browser loads the probe's page within that many seconds. Never raises: a
    browser that fails in any way did not load it."""
    inward, context = Inward(), None
    try:
        async with asyncio.timeout(seconds):
            await inward.start()
            context = await browser.new_context(
                proxy={"server": "socks5://127.0.0.1:%d" % inward.port}, service_workers="block"
            )
            page = await context.new_page()
            response = await page.goto("http://%s/" % NAME)
            return response is not None and response.status == 200
    except Exception as exc:
        log.info("the browser did not load the service's own page: %s", log_line(exc) or type(exc).__name__)
        return False
    finally:
        if context is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(context.close(), SHUT_S)
        await inward.close()
