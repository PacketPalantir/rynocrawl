"""The container's own egress rules: what a process in it may connect to, held
by the kernel, behind the Guard.

The Guard is a proxy in this process. These rules are an nftables table in the
container's network namespace, so a connection that never went through the
Guard (a browser exploit, WebRTC, a context opened without the proxy) still
meets them. The image's entrypoint loads them as root and then drops to the
service's user with no capabilities, which cannot read or change them.

    python -I egress.py --rules     print the rules for nft -f, from the environment

The table is inet rynocrawl_guard, one output chain, policy drop:

  accept   loopback, and replies on connections already open
  accept   DNS to each nameserver in /etc/resolv.conf that is not loopback
  accept   TCP to SEARXNG_URL's address and port, resolved when the rules load
  accept   TCP to EXTRACT_URL's address and port, the same way, while it is set
  accept   new TCP to a public address that is not on the deny list
  reject   everything else, counted: TCP with a reset, the rest (all other UDP
           and ICMP, so WebRTC too) with an ICMP administratively-prohibited

The deny list is SESSION_DENY_ADDRS and the lines of DENY_ADDRS_FILE as they
are when the rules load. The Guard re-reads the file while it runs and the
kernel's copy does not.

require() is the service's own check, before it listens, that it is running
under the rules.
"""

import errno
import ipaddress
import os
import socket
import sys
from urllib.parse import urlsplit

TABLE = "rynocrawl_guard"

# IPv4 the rules refuse, as the Guard does: this network, private, shared,
# loopback, link-local, protocol assignments, documentation, benchmarking,
# multicast and reserved.
INTERNAL4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
# IPv6 passes only inside 2000::/3, which leaves out loopback, mapped IPv4,
# NAT64, unique-local, link-local and multicast. These are refused inside it:
# protocol assignments (Teredo among them), documentation and 6to4.
GLOBAL6 = "2000::/3"
INTERNAL6 = ("2001::/23", "2001:db8::/32", "2002::/16", "2620:4f:8000::/48", "3fff::/20")

# A connect here answers "connection refused" with no rules, and "no route to
# host" only when this table is loaded: nothing else rejects a loopback
# connection with an ICMP error. It needs no route and sends nothing anywhere.
CANARY = ("127.255.255.254", 9)
# A documentation address (TEST-NET-1), in the internal set. Under the rules a
# connect is reset at once. A container with no network has no route to it.
PROBE = ("192.0.2.1", 9)
PROBE_TIMEOUT_S = 3

state: dict[str, object] = {"state": "off", "rules": None}


class RulesError(Exception):
    """A setting the rules cannot be built from. The message names it."""


def internal(addr):
    """Whether the rules refuse addr before the deny list is looked at.

    A connect to an IPv4-mapped address leaves as IPv4, and is judged as that.
    """
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.version == 4:
        return any(addr in ipaddress.ip_network(n) for n in INTERNAL4)
    return addr not in ipaddress.ip_network(GLOBAL6) or any(
        addr in ipaddress.ip_network(n) for n in INTERNAL6
    )


def nameservers(path="/etc/resolv.conf"):
    """The nameservers in resolv.conf that are not loopback, which the first rule already passes."""
    found = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as exc:
        raise RulesError("%s cannot be read (%s)" % (path, exc.strerror or exc)) from exc
    for line in lines:
        words = line.split("#")[0].split()
        if len(words) >= 2 and words[0] == "nameserver":
            try:
                addr = ipaddress.ip_address(words[1].split("%")[0])
            except ValueError as exc:
                raise RulesError(
                    "%s names a nameserver that is not an address: %s" % (path, words[1])
                ) from exc
            if not addr.is_loopback and addr not in found:
                found.append(addr)
    return found


def endpoint(setting, url):
    """(addresses, port) of a setting's URL, resolved now, or ([], 0) when it is unset:
    SEARXNG_URL, or EXTRACT_URL, the json and summary formats' model."""
    url = url.strip()
    if not url:
        return [], 0
    try:
        parts = urlsplit(url)
        port = parts.port or {"http": 80, "https": 443}[parts.scheme]
        host = parts.hostname or ""
    except (ValueError, KeyError) as exc:
        raise RulesError("%s is not an http or https URL with a host" % setting) from exc
    if not host:
        raise RulesError("%s is not an http or https URL with a host" % setting)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RulesError("%s's host %s does not resolve (%s)" % (setting, host, exc.strerror or exc)) from exc
    addrs = []
    for info in infos:
        addr = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        if addr not in addrs:
            addrs.append(addr)
    return addrs, port


# The settings whose address and port the rules accept, each with its rule's comment.
ENDPOINTS = (("SEARXNG_URL", "searxng"), ("EXTRACT_URL", "extract"))


# The same cap the Guard puts on the file.
DENY_FILE_MAX = 1024 * 1024


def deny_networks(env):
    """SESSION_DENY_ADDRS and DENY_ADDRS_FILE's networks.

    The file is read by the Guard's rules (guard.parse_deny): one address or
    CIDR a line, # comments, at most 1 MB. A bad line is named by its number
    alone, since the file may hold an address its owner keeps to themselves.
    """
    nets = []
    for text in env.get("SESSION_DENY_ADDRS", "").split():
        try:
            nets.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise RulesError("SESSION_DENY_ADDRS holds %r, which is not an address or a CIDR" % text) from exc
    path = env.get("DENY_ADDRS_FILE", "")
    if not path:
        return nets
    try:
        with open(path, "rb") as f:
            data = f.read(DENY_FILE_MAX + 1)
    except OSError as exc:
        raise RulesError("DENY_ADDRS_FILE %s cannot be read (%s)" % (path, exc.strerror or exc)) from exc
    if len(data) > DENY_FILE_MAX:
        raise RulesError("DENY_ADDRS_FILE %s is over %d KB" % (path, DENY_FILE_MAX >> 10))
    for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            why = "DENY_ADDRS_FILE %s: line %d is not an address or a network" % (path, number)
            raise RulesError(why) from None
    return nets


def elements(nets, version):
    """An nft set's elements line for the networks of one IP version, or nothing for none."""
    mine = [n for n in nets if n.version == version]
    merged = ipaddress.collapse_addresses(mine)
    text = ", ".join(str(n) for n in merged)
    return "    elements = { %s }\n" % text if text else ""


def rules(env=None, resolv="/etc/resolv.conf"):
    """The whole table as text for nft -f. Loading it again replaces the table in one transaction.

    Only this table is touched: the namespace also holds Docker's own rules for
    its DNS, which a flush of the ruleset would remove.
    """
    env = os.environ if env is None else env
    denied = deny_networks(env)
    allowed = [(comment, *endpoint(setting, env.get(setting, ""))) for setting, comment in ENDPOINTS]
    out = [
        "table inet %s" % TABLE,
        "delete table inet %s" % TABLE,
        "table inet %s {" % TABLE,
    ]
    for name, kind, nets in (
        ("internal4", "ipv4_addr", [ipaddress.ip_network(n) for n in INTERNAL4]),
        ("internal6", "ipv6_addr", [ipaddress.ip_network(n) for n in INTERNAL6]),
        ("deny4", "ipv4_addr", denied),
        ("deny6", "ipv6_addr", denied),
    ):
        out.append(
            "  set %s {\n    type %s\n    flags interval\n%s  }" % (name, kind, elements(nets, int(name[-1])))
        )
    chain = [
        'ip daddr %s tcp dport %d counter reject with icmp type admin-prohibited comment "canary"' % CANARY,
        'oif "lo" accept',
        "ct state established,related accept",
        # Neighbour discovery, without which no IPv6 address is reachable at all.
        "icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert, nd-router-solicit } accept",
    ]
    for ns in nameservers(resolv):
        family = "ip" if ns.version == 4 else "ip6"
        chain.append(
            '%s daddr %s meta l4proto { tcp, udp } th dport 53 accept comment "nameserver"' % (family, ns)
        )
    for comment, addrs, port in allowed:
        for addr in addrs:
            family = "ip" if addr.version == 4 else "ip6"
            chain.append('%s daddr %s tcp dport %d accept comment "%s"' % (family, addr, port, comment))
    chain += [
        "ct state new meta l4proto tcp ip daddr != @internal4 ip daddr != @deny4 accept",
        "ct state new meta l4proto tcp ip6 daddr %s ip6 daddr != @internal6 ip6 daddr != @deny6 accept"
        % GLOBAL6,
        'meta l4proto tcp counter reject with tcp reset comment "refused tcp"',
        'counter reject with icmpx type admin-prohibited comment "refused other"',
    ]
    out.append("  chain output {\n    type filter hook output priority filter; policy drop;")
    out += ["    " + rule for rule in chain]
    out += ["  }", "}"]
    return "\n".join(out) + "\n"


def attempt(target):
    """The errno of a TCP connect to target: 0 if it connected, ETIMEDOUT if nothing answered."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(PROBE_TIMEOUT_S)
        try:
            s.connect(target)
        except TimeoutError:
            return errno.ETIMEDOUT
        except OSError as exc:
            return exc.errno or errno.EIO
    return 0


def said(code):
    return "connected" if code == 0 else "%s (%s)" % (errno.errorcode.get(code, code), os.strerror(code))


HOW = (
    "Start the image through its entrypoint, as root with the capabilities NET_ADMIN, SETUID, "
    "SETGID and SETPCAP, or set EGRESS_RULES=off to run without the rules."
)


def require():
    """Exit unless this process is under the egress rules, or EGRESS_RULES=off.

    Two connects, neither of which sends a packet off the machine when the
    rules are loaded. The canary proves the table is in this network namespace.
    The probe proves an internal address is reset at once; with no route to it
    (a container with no network) there is nothing to reach and that is fine.
    """
    if os.environ.get("EGRESS_RULES", "on") == "off":
        state.update(state="off", rules=None)
        return
    got = attempt(CANARY)
    if got != errno.EHOSTUNREACH:
        sys.exit(
            "The egress rules are not loaded: a connect to %s:%d gave %s, and under the rules it "
            'gives "No route to host". %s' % (*CANARY, said(got), HOW)
        )
    got = attempt(PROBE)
    if got not in (errno.ECONNREFUSED, errno.ENETUNREACH):
        sys.exit(
            "The egress rules do not refuse an internal address: a connect to %s:%d gave %s, and "
            'under the rules it gives "Connection refused" at once. %s' % (*PROBE, said(got), HOW)
        )
    count = os.environ.get("EGRESS_RULE_COUNT", "")
    state.update(state="on", rules=int(count) if count.isdigit() else None)
    state["probe"] = "refused" if got == errno.ECONNREFUSED else "no route"


def status():
    """What api_root reports: {"state": "on" or "off"}, and when on, "rules", the count the
    entrypoint read back, and "probe", how the test connection failed."""
    return dict(state)


if __name__ == "__main__":
    if sys.argv[1:] != ["--rules"]:
        sys.exit("usage: python -I egress.py --rules")
    try:
        sys.stdout.write(rules())
    except RulesError as exc:
        sys.exit("egress: %s" % exc)
