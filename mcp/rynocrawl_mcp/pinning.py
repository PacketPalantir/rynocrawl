"""The openers every request to the service goes through. Neither follows a redirect or
a proxy. The session API's also speaks TLS 1.3 only to the key RYNOCRAWL_SESSION_PIN
pins, in curl's sha256// form."""

from __future__ import annotations

import base64
import functools
import hashlib
import http.client
import ssl
import urllib.request

from .settings import SESSION_PIN


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect, so urllib raises the 3xx as an HTTPError and api() reports it.

    Neither port of the service ever redirects. urllib would carry every header of the
    request to wherever a Location pointed, the session token's Authorization among them,
    and to plain http from the pinned port.
    """

    def redirect_request(self, *args, **kwargs):
        return None


# Proxy variables in the environment must not reroute a call to the service.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


INTEGER, SEQUENCE, VERSION = 0x02, 0x30, 0xA0


def der_element(buf, i, end, tag):
    """(start of contents, end) of the DER element at offset i. Raises ValueError unless the
    element has this tag, a DER length, and ends at or before end.

    OpenSSL also accepts BER, including indefinite-length encoding (0x80). If this parser
    accepted an encoding that OpenSSL reads differently, an attacker could send a
    certificate that OpenSSL uses with the attacker's key and that parses here to the
    pinned key. Accepting DER alone removes that ambiguity."""
    if i + 2 > end or buf[i] != tag:
        raise ValueError("not the element expected")
    n, i = buf[i + 1], i + 2
    if n >= 0x80:
        k = n - 0x80  # 0 is BER's indefinite length
        if not 1 <= k <= 4 or i + k > end:
            raise ValueError("not a DER length")
        n, i = int.from_bytes(buf[i : i + k], "big"), i + k
        if n < 0x80 or n >> (8 * (k - 1)) == 0:
            raise ValueError("a non-minimal length")
    if n > end - i:
        raise ValueError("an element that runs past its container")
    return i, i + n


def spki_pin(cert):
    """curl's sha256// pin of a DER certificate's public key, its SubjectPublicKeyInfo."""
    try:
        i, end = der_element(cert, 0, len(cert), SEQUENCE)
        if end != len(cert):
            raise ValueError("bytes after the certificate")
        i, end = der_element(cert, i, end, SEQUENCE)  # tbsCertificate
        if cert[i] == VERSION:
            i = der_element(cert, i, end, VERSION)[1]
        # serial, signature algorithm, issuer, validity, subject
        for tag in (INTEGER, SEQUENCE, SEQUENCE, SEQUENCE, SEQUENCE):
            i = der_element(cert, i, end, tag)[1]
        spki = cert[i : der_element(cert, i, end, SEQUENCE)[1]]
    except (IndexError, TypeError, ValueError):
        return "(a certificate that does not parse)"
    return "sha256//" + base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")


class PinMismatch(OSError):
    """The session port answered with a key other than the pinned one."""


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Checks the server's key against the pin before a byte of the request is sent."""

    def __init__(self, *args, pin, **kwargs):
        super().__init__(*args, **kwargs)
        self.pin = pin

    def connect(self):
        super().connect()
        got = spki_pin(self.sock.getpeercert(binary_form=True))
        if got != self.pin:
            self.sock.close()
            raise PinMismatch(f"it presented {got}, and this client pins {self.pin}")


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pin):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # self-signed: the pin is the check
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        super().__init__(context=ctx)
        self.ctx = ctx
        self.pin = pin

    def https_open(self, req):
        connection = functools.partial(PinnedHTTPSConnection, pin=self.pin)
        return self.do_open(connection, req, context=self.ctx)


def session_opener():
    """The opener for the session API: no proxy, no redirect, and https only to the pinned key."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(), PinnedHTTPSHandler(SESSION_PIN)
    )
