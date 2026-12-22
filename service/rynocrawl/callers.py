"""What every API handler reads of its request: the JSON body, and whether the
caller is one no human watches (UNATTENDED_CALLERS).
"""

from aiohttp import web

from .base import ApiError, network_list, remote_ip


# The API's callers no human watches, such as an agent on a schedule: what reads
# as a prompt injection is cut from their pages, not only flagged.
UNATTENDED_CALLERS = network_list("UNATTENDED_CALLERS")


def unattended(request):
    source = remote_ip(request)
    return source is not None and any(source in net for net in UNATTENDED_CALLERS)


async def api_body(request):
    try:
        return await request.json()
    except web.HTTPException:
        raise
    except Exception:
        raise ApiError(
            400,
            "Bad Request",
            details=[{"code": "invalid_json", "path": [], "message": "the body must be JSON"}],
        ) from None
