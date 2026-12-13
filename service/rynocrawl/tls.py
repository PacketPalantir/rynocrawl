"""The session port's TLS: a self-signed key made on first start, kept on the
volume, and pinned by clients.
"""

import base64
import hashlib
import os
import ssl
import subprocess

from .base import DATA_DIR, log


def tls_files():
    """The session port's key and certificate: made here on first start, kept on the volume.

    Self-signed, because the clients pin the key (tls_pin) and check nothing else.
    The key never leaves the volume. A new volume, which a rebuild of the host
    usually means, makes a new key, and every client's pin has to follow it.
    """
    tls_dir = os.path.join(DATA_DIR, "session-tls")
    key, cert = os.path.join(tls_dir, "key.pem"), os.path.join(tls_dir, "cert.pem")
    if os.path.exists(key) and os.path.exists(cert):
        return key, cert
    os.makedirs(tls_dir, mode=0o700, exist_ok=True)
    old = os.umask(0o077)
    try:
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "3650",
                "-subj",
                "/CN=camoufox-session",
                "-keyout",
                key + ".tmp",
                "-out",
                cert + ".tmp",
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    finally:
        os.umask(old)
    os.replace(key + ".tmp", key)
    os.replace(cert + ".tmp", cert)
    log.warning("session TLS: made a new key, so every client's pin must change to %s", tls_pin())
    return key, cert


def tls_pin():
    """The key's pin as curl's --pinnedpubkey takes it: sha256// and the base64 of its SPKI hash."""
    key = os.path.join(DATA_DIR, "session-tls", "key.pem")
    spki = subprocess.run(
        ["openssl", "pkey", "-in", key, "-pubout", "-outform", "DER"],
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout
    return "sha256//" + base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")


def tls_context():
    key, cert = tls_files()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(cert, key)
    return ctx
