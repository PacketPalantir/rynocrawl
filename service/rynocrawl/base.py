"""What every part of the service uses: its log, its data directory, a few helpers,
and the error a handler raises to answer with a status.
"""

import ipaddress
import json
import logging
import os
from urllib.parse import urlsplit


DATA_DIR = os.environ.get("DATA_DIR", "/data")


log = logging.getLogger("camoufox-service")


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def valid_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def registrable_domain(url):
    host = urlsplit(url).hostname or ""
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) > 2 else host


class ApiError(Exception):
    """An answer to the caller: an HTTP status and a JSON body."""

    def __init__(self, status, message, /, **extra):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def first_line(exc):
    return ((str(exc).strip().splitlines() or [type(exc).__name__])[0])[:300]


def remote_ip(request):
    """The connecting address (never X-Forwarded-For, which a caller writes), or None."""
    try:
        source = ipaddress.ip_address((request.remote or "").split("%")[0])
    except ValueError:
        return None
    return source.ipv4_mapped if source.version == 6 and source.ipv4_mapped else source
