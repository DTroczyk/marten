"""Client address and scheme behind reverse proxies (spec §7).

``X-Forwarded-For`` and ``X-Forwarded-Proto`` are honoured only when the direct peer is one of
``TRUSTED_PROXIES``; from any other peer they are ignored, so clients cannot spoof them.
"""

import re
from collections.abc import Sequence
from ipaddress import IPv4Address, IPv6Address, ip_address

from starlette.requests import HTTPConnection

from marten.config import IPNetwork

UNKNOWN_CLIENT = "unknown"
"""Client address used when the server did not report a usable peer address."""

_FORWARDED_SCHEMES = frozenset({"http", "https"})
_BRACKETED_RE = re.compile(r"\[([^\]]+)\](?::\d{1,5})?", re.ASCII)
_IPV4_WITH_PORT_RE = re.compile(r"([\d.]+):\d{1,5}", re.ASCII)


def _parse_ip(value: str) -> IPv4Address | IPv6Address | None:
    try:
        return ip_address(value.strip())
    except ValueError:
        return None


def _parse_forwarded_ip(entry: str) -> IPv4Address | IPv6Address | None:
    """Parse an ``X-Forwarded-For`` entry, which some proxies send with a port."""
    value = entry.strip()
    match = _BRACKETED_RE.fullmatch(value) or _IPV4_WITH_PORT_RE.fullmatch(value)
    return _parse_ip(match.group(1) if match else value)


def is_trusted_proxy(address: str | None, trusted: Sequence[IPNetwork]) -> bool:
    """Return whether ``address`` is an IP address inside one of the ``trusted`` networks."""
    if address is None:
        return False
    parsed = _parse_ip(address)
    return parsed is not None and any(parsed in network for network in trusted)


def resolve_client_ip(
    peer: str | None, forwarded_for: Sequence[str], trusted: Sequence[IPNetwork]
) -> str:
    """Return the client IP for a request from ``peer`` with the given forwarded-for headers.

    When the peer is a trusted proxy, the ``X-Forwarded-For`` chain is walked from the right,
    skipping trusted proxies; the first untrusted address is the client. Ports on entries
    (``1.2.3.4:5555``, ``[2001:db8::1]:443``) are ignored. A malformed entry stops the walk
    at the last trusted hop, which is the address that reported it.
    """
    peer_ip = _parse_ip(peer) if peer else None
    if peer_ip is None:
        return UNKNOWN_CLIENT
    if not is_trusted_proxy(peer, trusted):
        return str(peer_ip)
    hops = [hop for header in forwarded_for for hop in header.split(",") if hop.strip()]
    client = peer_ip
    for hop in reversed(hops):
        hop_ip = _parse_forwarded_ip(hop)
        if hop_ip is None:
            break
        client = hop_ip
        if not any(hop_ip in network for network in trusted):
            break
    return str(client)


def resolve_scheme(
    scheme: str, peer: str | None, forwarded_proto: str | None, trusted: Sequence[IPNetwork]
) -> str:
    """Return the client's scheme: ``X-Forwarded-Proto`` from a trusted peer, else ``scheme``.

    With several comma-separated values the first one, set by the outermost proxy, wins.
    """
    if forwarded_proto and is_trusted_proxy(peer, trusted):
        value = forwarded_proto.split(",")[0].strip().lower()
        if value in _FORWARDED_SCHEMES:
            return value
    return scheme


def _peer(connection: HTTPConnection) -> str | None:
    return connection.client.host if connection.client else None


def client_ip(connection: HTTPConnection, trusted: Sequence[IPNetwork]) -> str:
    """Return the client IP of a request or WebSocket connection (see :func:`resolve_client_ip`)."""
    forwarded_for = connection.headers.getlist("x-forwarded-for")
    return resolve_client_ip(_peer(connection), forwarded_for, trusted)


def request_scheme(connection: HTTPConnection, trusted: Sequence[IPNetwork]) -> str:
    """Return the effective scheme of a request (see :func:`resolve_scheme`)."""
    scheme = connection.url.scheme
    forwarded = connection.headers.get("x-forwarded-proto")
    return resolve_scheme(scheme, _peer(connection), forwarded, trusted)
