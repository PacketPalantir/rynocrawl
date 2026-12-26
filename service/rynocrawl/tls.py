"""The service's TLS. The session port has a self-signed key made on first start,
kept on the volume, and pinned by clients. The handoff port, which a person's
browser opens, has a certificate for HANDOFF_URL's host: the deployment's own,
or one made here, signed by an authority made with it that each device trusts
once and that can sign for that host alone.
"""

import base64
import contextlib
import hashlib
import ipaddress
import os
import secrets
import shutil
import ssl
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit

from . import handoff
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


# -- the handoff port ---------------------------------------------------------------


# How long a certificate made here lasts, in days. Apple's browsers refuse a
# server certificate that lasts longer than 825.
HANDOFF_CERT_DAYS = 825


# A certificate made here with less than this left, in seconds, is made again at start.
HANDOFF_CERT_RENEW_S = 30 * 86400


# A DNS name nothing answers to (RFC 6761). An authority made for an address
# is permitted this one name, so that it can sign for no name at all.
NO_NAME = "unused.invalid"


EC_KEY = ("-pkeyopt", "ec_paramgen_curve:P-256")


def handoff_tls_dir():
    return os.path.join(DATA_DIR, "handoff-tls")


def handoff_name():
    """HANDOFF_URL's host as a certificate names it: (IP or DNS, the host)."""
    if handoff.HANDOFF_URL is None:
        raise RuntimeError("HANDOFF_URL is not set, so there is no host to make a certificate for")
    host = urlsplit(handoff.HANDOFF_URL.origin).hostname or ""
    try:
        return "IP", str(ipaddress.ip_address(host))
    except ValueError:
        return "DNS", host


def name_constraints(kind, host):
    """The nameConstraints of an authority that may sign for host alone.

    A constraint binds only names of its own kind, so each kind is named: an
    authority for an address is permitted that one address and no DNS name that
    exists, and one for a DNS name is permitted that name and no address. A DNS
    constraint covers the name's subdomains as well, which X.509 gives no way
    to leave out."""
    if kind == "IP":
        address = ipaddress.ip_address(host)
        mask = ipaddress.ip_address(2**address.max_prefixlen - 1)
        return "critical,permitted;IP:%s/%s,permitted;DNS:%s" % (address.exploded, mask.exploded, NO_NAME)
    every = ("0.0.0.0/0.0.0.0", "0:0:0:0:0:0:0:0/0:0:0:0:0:0:0:0")
    return "critical,permitted;DNS:%s,%s" % (host, ",".join("excluded;IP:" + net for net in every))


def ca_extensions(kind, host):
    """The extensions of the authority made here, as openssl's -addext takes them: it
    signs server certificates for host, and for nothing else."""
    return (
        "basicConstraints=critical,CA:TRUE,pathlen:0",
        "keyUsage=critical,keyCertSign",
        "extendedKeyUsage=serverAuth",
        "nameConstraints=" + name_constraints(kind, host),
    )


def leaf_extensions(kind, host):
    """The extensions of the certificate the port serves: host's, a server's, and no authority."""
    return (
        "subjectAltName=%s:%s" % (kind, host),
        "basicConstraints=critical,CA:FALSE",
        "keyUsage=critical,digitalSignature",
        "extendedKeyUsage=serverAuth",
    )


def addext(extensions):
    return [arg for ext in extensions for arg in ("-addext", ext)]


def openssl(*args, key=None, check=True):
    """Run openssl. key, a private key's PEM, is given to it on its standard input,
    where an argument of /dev/stdin reads it: the key is in no file."""
    return subprocess.run(["openssl", *args], input=key, check=check, capture_output=True, timeout=60)


def key_matches(key, cert):
    """Whether key is the private half of the key cert certifies."""
    mine = openssl("pkey", "-in", key, "-pubout", check=False)
    certified = openssl("x509", "-in", cert, "-noout", "-pubkey", check=False)
    if mine.returncode != 0 or certified.returncode != 0:
        return False
    return bool(mine.stdout.strip()) and mine.stdout.strip() == certified.stdout.strip()


def handoff_cert_good(key, cert, ca, kind, host):
    """Whether the certificate made here is still signed by the authority beside it for
    host, key is its own, and both certificates have HANDOFF_CERT_RENEW_S left."""
    if not os.path.exists(ca):
        return False
    named = "-verify_ip" if kind == "IP" else "-verify_hostname"
    if openssl("verify", "-CAfile", ca, named, host, cert, check=False).returncode != 0:
        return False
    if not key_matches(key, cert):
        return False
    left = str(HANDOFF_CERT_RENEW_S)
    return all(
        openssl("x509", "-in", made, "-noout", "-checkend", left, check=False).returncode == 0
        for made in (cert, ca)
    )


# What a directory being made, and one being replaced, are named beside
# DATA_DIR/handoff-tls. One left by a start that stopped is removed by the next.
MAKING, REPLACED = "handoff-tls.new-", "handoff-tls.old-"


def clear_unfinished(tls_dir):
    """Remove what a make that stopped partway left beside tls_dir."""
    parent = os.path.dirname(tls_dir)
    with contextlib.suppress(OSError):
        for name in os.listdir(parent):
            if name.startswith((MAKING, REPLACED)):
                shutil.rmtree(os.path.join(parent, name), ignore_errors=True)


def make_handoff_cert(tls_dir, kind, host):
    """Make an authority for host, sign the port's certificate with it, and keep the
    authority's certificate and none of its key.

    The authority's key is made into this process's memory and handed to
    openssl on a pipe each time it signs. It is in no file, on the volume or
    off it, and is gone when this returns.

    All three files are made in a directory of their own beside tls_dir, which
    then takes tls_dir's place whole. A make that stops partway leaves tls_dir
    as it was, or gone, and never a certificate beside another's key."""
    days = str(HANDOFF_CERT_DAYS)
    parent = os.path.dirname(tls_dir)
    os.makedirs(parent, exist_ok=True)
    new = tempfile.mkdtemp(prefix=MAKING, dir=parent)  # its owner's alone
    key, cert, ca = (os.path.join(new, name) for name in ("key.pem", "cert.pem", "ca.pem"))
    request = os.path.join(new, "cert.csr")
    try:
        ca_key = openssl("genpkey", "-algorithm", "EC", *EC_KEY).stdout
        openssl(
            *("req", "-x509", "-new", "-key", "/dev/stdin", "-days", days),
            *("-subj", "/CN=rynocrawl handoff authority for %s" % host),
            *addext(ca_extensions(kind, host)),
            *("-out", ca),
            key=ca_key,
        )
        openssl(
            *("req", "-new", "-newkey", "ec", *EC_KEY, "-nodes", "-subj", "/CN=rynocrawl handoff"),
            *addext(leaf_extensions(kind, host)),
            *("-keyout", key, "-out", request),
        )
        openssl(
            *("x509", "-req", "-in", request, "-CA", ca, "-CAkey", "/dev/stdin"),
            *("-set_serial", "0x" + secrets.token_hex(16), "-days", days),
            *("-copy_extensions", "copyall", "-out", cert),
            key=ca_key,
        )
        os.remove(request)
        replaced = os.path.join(parent, REPLACED + os.path.basename(new)[len(MAKING) :])
        if os.path.lexists(tls_dir):
            os.rename(tls_dir, replaced)
        try:
            os.rename(new, tls_dir)
        except OSError:
            # The set that was served goes back, when it still can.
            with contextlib.suppress(OSError):
                os.rename(replaced, tls_dir)
            raise
        shutil.rmtree(replaced, ignore_errors=True)
    finally:
        shutil.rmtree(new, ignore_errors=True)


def handoff_tls_files(make=True):
    """The handoff port's key and certificate: HANDOFF_TLS_KEY and HANDOFF_TLS_CERT when
    set, else a pair made here and kept in DATA_DIR/handoff-tls.

    The one made here is signed by an authority made with it, whose certificate
    is ca.pem beside it. A person's device trusts that authority once
    (--handoff-cert prints its fingerprint). The authority can sign for
    HANDOFF_URL's host alone, by a critical nameConstraints, and its key is
    kept nowhere (make_handoff_cert), so a device that trusts it trusts this
    one port and nothing that could be made later. The port's own key never
    leaves the volume: its directory is the service's alone and the key is
    readable by no one else.

    All three are made at start, by the service or by --handoff-cert, and made
    again, with a new authority, when HANDOFF_URL's host changes, under 30 days
    are left, or the key is not the certificate's own. The log says so, since
    every device must then trust the new authority. With make off, which is
    how the port reads them when it opens for a handoff, nothing is made and
    nothing but the files is asked for.
    """
    if handoff.HANDOFF_TLS_CERT and handoff.HANDOFF_TLS_KEY:
        return handoff.HANDOFF_TLS_KEY, handoff.HANDOFF_TLS_CERT
    kind, host = handoff_name()
    tls_dir = handoff_tls_dir()
    key, cert = os.path.join(tls_dir, "key.pem"), os.path.join(tls_dir, "cert.pem")
    ca = handoff_ca_file()
    had = os.path.exists(key) and os.path.exists(cert)
    if not make:
        if not had or not os.path.exists(ca):
            raise RuntimeError(
                "there is no handoff certificate in %s; the service makes it at start" % tls_dir
            )
        return key, cert
    clear_unfinished(tls_dir)
    if had:
        # A directory that exists keeps the mode it has, whoever made it.
        os.chmod(tls_dir, stat.S_IRWXU)
        os.chmod(key, stat.S_IRUSR | stat.S_IWUSR)
        if handoff_cert_good(key, cert, ca, kind, host):
            return key, cert
    old = os.umask(0o077)
    try:
        make_handoff_cert(tls_dir, kind, host)
    finally:
        os.umask(old)
    log.warning(
        "handoff TLS: made a %s certificate for %s, and the authority that signed it, whose "
        "fingerprint is %s. Trust that authority on each device that opens a handoff link: it can "
        "sign for %s alone, and its key was kept nowhere.",
        "new" if had else "first",
        host,
        colons(fingerprint_of(ca)),
        host,
    )
    return key, cert


def handoff_ca_file():
    """The certificate of the authority that signed the one made here."""
    return os.path.join(handoff_tls_dir(), "ca.pem")


def fingerprint_of(cert):
    """The SHA-256 of a certificate file's first certificate, in upper-case hex. colons()
    puts it in the form a browser shows."""
    with open(cert, encoding="ascii") as f:
        pem = f.read()
    begin, end = "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"
    first = pem[pem.index(begin) : pem.index(end) + len(end)]
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(first)).hexdigest().upper()


def colons(hexed):
    return ":".join(hexed[i : i + 2] for i in range(0, len(hexed), 2))


# The fingerprint a person is given. handoff_context() refreshes it at start and each
# time the port opens, so it matches the certificate then served.
_fingerprints: dict[str, str] = {}


def trusted_file(cert):
    """The certificate a device is asked to trust for the port that serves cert: the
    authority's when the pair was made here, and the deployment's own otherwise."""
    return cert if handoff.HANDOFF_TLS_CERT else handoff_ca_file()


def handoff_fingerprint():
    """The SHA-256 fingerprint of the certificate a person's device trusts for the
    handoff port, which they can hold against the one the device shows: the
    authority's, for a certificate made here, and HANDOFF_TLS_CERT's own
    otherwise. None with HANDOFF_TLS off: the proxy in front serves its own."""
    if not handoff.HANDOFF_TLS:
        return None
    if "handoff" not in _fingerprints:
        _fingerprints["handoff"] = colons(fingerprint_of(trusted_file(handoff_tls_files(make=False)[1])))
    return _fingerprints["handoff"]


def authority_fingerprint():
    """The fingerprint a handoff's reply carries: that of the authority made here, which a
    person checks as they add it to a device. None with HANDOFF_TLS_CERT, whose own
    authority the service does not know, so there is nothing of ours to add."""
    return None if handoff.HANDOFF_TLS_CERT else handoff_fingerprint()


def handoff_context(make=True):
    """The handoff port's TLS, or None with HANDOFF_TLS off. With make, which is the
    start's, it makes the certificate when there is none, or the one there no
    longer serves. It runs openssl then, so the start calls it in a thread."""
    if not handoff.HANDOFF_TLS:
        return None
    key, cert = handoff_tls_files(make)
    _fingerprints["handoff"] = colons(fingerprint_of(trusted_file(cert)))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(cert, key)
    return ctx
