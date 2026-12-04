"""One egress policy: is this address, or this literal host, on the public internet?

The same question is asked in four places — the HTTP tools, the browser
operator, the monitor adapter and the schedule compiler — and each used to
answer it with its own copy of the same expression. A copy shared by nobody is
a policy that drifts one place at a time, so the predicate lives here once and
the call sites import it.

The rule is intentionally fail-closed: anything not positively identified as
public is internal. Python's ``ipaddress`` flags carry most of the weight; what
it does not classify is handled explicitly below, and the fixture table in
``tests/test_netpolicy.py`` pins every case.

Explicitly rejected even though ``ipaddress.is_global`` accepts them:

* IPv6 site-local ``fec0::/10`` (RFC 3879) — deprecated for public routing but
  still a LAN prefix on real networks, and ``is_global`` returns True for it.
* ORCHIDv2 ``2001:20::/28`` (RFC 7343) — an identifier space, not routable,
  which ``is_global`` also accepts.
* IPv4-mapped IPv6 (``::ffff:a.b.c.d``) — unwrapped first, so the embedded
  address is judged by IPv4 rules rather than IPv6 ones.

6to4 and Teredo wrap an IPv4 address (Teredo wraps both a server and a
client). Current 3.11/3.12 releases already classify those outer ranges as
non-public, but that classification has changed across interpreter patches;
every embedded address is therefore checked explicitly so the answer does not
depend on the interpreter patch level.

Not a security boundary on its own: a public reverse proxy can still forward a
request to an internal origin. See the note at the top of ``leo.tools.builtins``.
"""

from __future__ import annotations

import ipaddress
from typing import Union

Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# Ranges `ipaddress.is_global` reports True for that are not public networks.
NON_PUBLIC_V6 = (
    ipaddress.ip_network("fec0::/10"),  # RFC 3879 site-local
    ipaddress.ip_network("2001:20::/28"),  # RFC 7343 ORCHIDv2 identifiers
)

# Names that never resolve to anything public, matched before any DNS work.
PRIVATE_HOST_NAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "0.0.0.0",
        "::",
        "::1",
    }
)


def parse_literal(text: str) -> Address | None:
    """Parse a bare address literal, or return None.

    ``ipaddress`` deliberately refuses the ambiguous legacy IPv4 forms that
    some resolvers still accept (``0177.0.0.1``, ``127.1``, ``0x7f.0.0.1``).
    None of them are valid hostnames either, so callers treat an unparsable
    non-name as unresolvable rather than as public — see ``is_internal_host``.
    """
    try:
        return ipaddress.ip_address(str(text).strip().strip("[]"))
    except ValueError:
        return None


def _unwrap(address: Address) -> Address:
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return mapped
    return address


def is_public_ip(address: Address) -> bool:
    """True only for an address this process may connect to on the public net."""
    address = _unwrap(address)
    if isinstance(address, ipaddress.IPv6Address):
        if any(address in network for network in NON_PUBLIC_V6):
            return False
        # 6to4 / Teredo wrap an IPv4 address that the outer flags may miss.
        # Teredo carries both a server and a client, so every embedded half is
        # checked: a private address must not hide behind a public one.
        sixtofour = address.sixtofour
        if sixtofour is not None and not is_public_ip(sixtofour):
            return False
        teredo = address.teredo
        if teredo is not None:
            for inner in teredo:
                if inner is not None and not is_public_ip(inner):
                    return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    )


def is_internal_host(host: str) -> bool:
    """True for an obvious local name or any literal address that is not public.

    A name that is neither a known-local name nor a parseable literal returns
    False: it still has to be resolved, and every resolved address goes through
    ``is_public_ip`` before a connection is made.
    """
    text = str(host or "").strip().strip("[]").lower()
    if not text:
        return True
    if text in PRIVATE_HOST_NAMES:
        return True
    address = parse_literal(text)
    if address is None:
        return False
    return not is_public_ip(address)
