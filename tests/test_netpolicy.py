"""Egress policy fixtures.

The address table is ported from OpenClaw's ``packages/net-policy`` IP tests
(``isCanonicalDottedDecimalIPv4`` / ``isLegacyIpv4Literal`` /
``isPrivateOrLoopbackIpAddress``), which is the only audited list of hostile
literal forms available to check against. Each row is a case a real resolver or
URL parser has been observed to accept.
"""

from __future__ import annotations

import ipaddress

import pytest

from leo.security.netpolicy import is_internal_host, is_public_ip, parse_literal

# (literal, is public)
ADDRESS_CASES = [
    # RFC1918 / loopback / link-local
    ("127.0.0.1", False),
    ("10.42.0.59", False),
    ("172.16.0.1", False),
    ("192.168.1.1", False),
    ("169.254.169.254", False),  # cloud metadata
    ("0.0.0.0", False),
    ("::", False),
    ("::1", False),
    ("fd00::1", False),
    ("fe80::1", False),
    # carrier-grade NAT
    ("100.64.0.1", False),
    ("100.127.255.254", False),
    # benchmarking ranges
    ("198.18.0.1", False),
    ("198.19.255.254", False),
    # documentation / reserved
    ("192.0.2.1", False),
    ("2001:db8::1", False),
    ("100::1", False),
    ("2001:2::1", False),
    # ORCHIDv2 identifiers are not routable, but is_global accepts them
    ("2001:20::1", False),
    # IPv6 site-local: is_global is True, so this case is why the module exists
    ("fec0::1", False),
    ("fec0:0:0:ffff::1", False),
    # multicast
    ("224.0.0.1", False),
    ("ff02::1", False),
    ("ff05::1:3", False),
    # IPv4-mapped IPv6 is judged by the embedded address
    ("::ffff:127.0.0.1", False),
    ("::ffff:10.0.0.1", False),
    ("::ffff:8.8.8.8", True),
    # NAT64 well-known prefix
    ("64:ff9b::8.8.8.8", False),
    ("64:ff9b::7f00:1", False),
    # 6to4 wrapping a private address, then a public one. Current interpreters
    # reject the whole 2002::/16 range; the embedded check is defence in depth
    # for versions that classify it as global.
    ("2002:7f00:1::1", False),
    ("2002:808:808::1", False),
    # Teredo wraps the client address in the last 32 bits, XOR 0xffffffff.
    # The earlier 32 bits are the Teredo server; either half may be private.
    ("2001:0:4136:e378:8000:63bf:80ff:fffd", False),  # public server, private client
    ("2001:0:0a00:1:8000:63bf:f7f7:f7f7", False),  # private server, public client
    # genuinely public
    ("8.8.8.8", True),
    ("1.1.1.1", True),
    ("2001:4860:4860::8888", True),
    ("2606:4700:4700::1111", True),
]


@pytest.mark.parametrize("literal,public", ADDRESS_CASES)
def test_is_public_ip(literal: str, public: bool) -> None:
    address = ipaddress.ip_address(literal)
    assert is_public_ip(address) is public, literal


@pytest.mark.parametrize("literal,public", ADDRESS_CASES)
def test_is_internal_host(literal: str, public: bool) -> None:
    assert is_internal_host(literal) is (not public), literal


@pytest.mark.parametrize(
    "literal",
    ["localhost", "localhost.localdomain", "ip6-localhost", "", "  "],
)
def test_local_names_are_internal(literal: str) -> None:
    assert is_internal_host(literal) is True


def test_bracketed_ipv6_is_stripped() -> None:
    assert is_internal_host("[fd00::1]") is True
    assert is_internal_host("[2001:4860:4860::8888]") is False


@pytest.mark.parametrize("literal", ["0177.0.0.1", "127.1", "0x7f.0.0.1", "017700000001"])
def test_legacy_ipv4_literals_do_not_parse(literal: str) -> None:
    """Ambiguous legacy forms are not addresses to us; callers resolve instead."""
    assert parse_literal(literal) is None


@pytest.mark.parametrize("name", ["example.com", "api.openai.com", "127.0.0.1.nip.io"])
def test_names_are_not_literal_internal(name: str) -> None:
    """A resolvable name is not internal until its addresses are checked."""
    assert is_internal_host(name) is False
