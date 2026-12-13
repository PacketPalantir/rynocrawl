"""The playwright-service face on PORT: POST /scrape and GET /health."""

import asyncio
import ipaddress
import socket
import os
import time
from dataclasses import replace
from urllib.parse import urlsplit

from aiohttp import web

from .base import ApiError, log, registrable_domain, valid_url
from .browser import MAX_PAGES, holder, jar_path, sessions
from .pacing import MAX_QUEUE_MS, Refused, pacer, site_gap
from .loading import REASONS, UNREACHABLE, Load, render


PORT = int(os.environ.get("PORT", "3000"))


async def is_private(url):
    """True when the host resolves only to private, loopback or link-local addresses."""
    host = urlsplit(url).hostname or ""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        addrs = {info[4][0] for info in infos}
    except OSError:
        return False
    try:
        return bool(addrs) and all(ipaddress.ip_address(str(a).split("%")[0]).is_private for a in addrs)
    except ValueError:
        return False


async def scrape_request(request):
    """(url, Load) from a /scrape body; ApiError 400 when it will not do."""
    try:
        body = await request.json()
    except Exception:
        raise ApiError(400, "Invalid JSON") from None
    url = body.get("url")
    if not url:
        raise ApiError(400, "URL is required")
    if not valid_url(url):
        raise ApiError(400, "Invalid URL")
    return url, Load(
        headers=body.get("headers") or {},
        skip_tls=bool(body.get("skip_tls_verification")),
        timeout=int(body.get("timeout") or 15000),
        wait_after_load=int(body.get("wait_after_load") or 0),
        check_selector=body.get("check_selector"),
    )


async def scrape(request):
    try:
        url, how = await scrape_request(request)
    except ApiError as exc:
        return web.json_response(exc.body, status=exc.status)

    started = time.monotonic()
    site = registrable_domain(url)
    exempt = await is_private(url)
    try:
        if exempt:
            result = await render(url, how)
        else:
            if pacer.cooling_left(site):
                raise Refused(
                    "%s blocked us recently; cooling down for %ds more" % (site, pacer.cooling_left(site))
                )
            async with pacer.site_locks[site]:
                await pacer.wait_turn(site, started + MAX_QUEUE_MS / 1000)
                # A caller bringing its own Cookie header is logging in as someone;
                # that session is theirs, not the visitor's, so it is not kept.
                own_cookie = any(k.lower() == "cookie" for k in how.headers)
                try:
                    result = await render(url, replace(how, jar=None if own_cookie else jar_path(site)))
                finally:
                    # The gap runs from the end of a load, not its start.
                    pacer.site_next[site] = time.monotonic() + site_gap()
            if result["blocked"]:
                pacer.block(site)
    except Refused as exc:
        log.info("refused %s: %s", site, exc)
        return web.json_response({"content": "", "pageStatusCode": 429, "pageError": str(exc)})
    except Exception as exc:
        first = (str(exc).splitlines() or [type(exc).__name__])[0][:200]
        log.warning(
            "scrape failed %s after %dms: %s",
            urlsplit(url).netloc,
            (time.monotonic() - started) * 1000,
            first,
        )
        if UNREACHABLE.search(first):
            # A final status, so Firecrawl does not follow the browser with its
            # plain-HTTP fetch engine; the module docstring says why.
            status = 504 if "imeout" in first or "TIMEOUT" in first else 502
            return web.json_response(
                {"content": "", "pageStatusCode": status, "pageError": "%s: %s" % (REASONS[status], first)}
            )
        return web.json_response({"error": "An error occurred while fetching the page."}, status=500)

    status = result["status"]
    reply = {
        "content": result["content"],
        "pageStatusCode": status,
        "contentType": result["contentType"],
        "url": result["url"],
    }
    if status != 200:
        reply["pageError"] = REASONS.get(status, "No response" if status is None else "HTTP error")
    log.info(
        "scraped %s status=%s chars=%d %dms",
        urlsplit(url).netloc,
        status,
        len(result["content"]),
        (time.monotonic() - started) * 1000,
    )
    return web.json_response(reply)


async def health(request):
    try:
        await holder.ensure()
    except Exception as exc:
        return web.json_response({"status": "unhealthy", "error": str(exc)[:300]}, status=503)
    return web.json_response(
        {
            "status": "healthy",
            "maxConcurrentPages": MAX_PAGES,
            "activePages": holder.active,
            "sessions": len(sessions),
        }
    )
