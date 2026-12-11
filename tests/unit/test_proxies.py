"""Tests for client IP and scheme resolution behind reverse proxies."""

from ipaddress import ip_network

import pytest
from starlette.requests import Request

from marten.config import IPNetwork
from marten.proxies import (
    UNKNOWN_CLIENT,
    client_ip,
    is_trusted_proxy,
    request_scheme,
    resolve_client_ip,
    resolve_scheme,
)

PROXIES: list[IPNetwork] = [ip_network("10.0.0.0/8"), ip_network("fd00::/8")]


def test_untrusted_peer_cannot_spoof_forwarded_for() -> None:
    assert resolve_client_ip("198.51.100.9", ["1.2.3.4"], PROXIES) == "198.51.100.9"


def test_forwarded_for_without_trusted_proxies_is_ignored() -> None:
    assert resolve_client_ip("10.0.0.1", ["1.2.3.4"], []) == "10.0.0.1"


def test_trusted_peer_without_header_is_the_client() -> None:
    assert resolve_client_ip("10.0.0.1", [], PROXIES) == "10.0.0.1"


def test_chain_is_walked_from_the_right_skipping_trusted_proxies() -> None:
    header = "6.6.6.6, 198.51.100.7, 10.0.0.3"
    assert resolve_client_ip("10.0.0.1", [header], PROXIES) == "198.51.100.7"


def test_several_headers_form_one_chain() -> None:
    assert resolve_client_ip("10.0.0.1", ["198.51.100.7", "10.0.0.2"], PROXIES) == "198.51.100.7"


def test_all_trusted_hops_yield_the_leftmost() -> None:
    assert resolve_client_ip("10.0.0.1", ["10.0.0.5, 10.0.0.2"], PROXIES) == "10.0.0.5"


def test_malformed_entry_stops_at_the_reporting_proxy() -> None:
    assert resolve_client_ip("10.0.0.1", ["1.2.3.4, evil<script>, 10.0.0.2"], PROXIES) == (
        "10.0.0.2"
    )


def test_addresses_are_normalised() -> None:
    assert resolve_client_ip("fd00::1", [" 2001:DB8::0001 "], PROXIES) == "2001:db8::1"


@pytest.mark.parametrize("peer", [None, "", "testclient"])
def test_unusable_peer_is_unknown(peer: str | None) -> None:
    assert resolve_client_ip(peer, ["1.2.3.4"], PROXIES) == UNKNOWN_CLIENT


def test_is_trusted_proxy() -> None:
    assert is_trusted_proxy("10.1.2.3", PROXIES)
    assert not is_trusted_proxy("11.1.2.3", PROXIES)
    assert not is_trusted_proxy("not-an-ip", PROXIES)
    assert not is_trusted_proxy(None, PROXIES)


@pytest.mark.parametrize(
    ("peer", "header", "expected"),
    [
        ("10.0.0.1", "https", "https"),
        ("10.0.0.1", "HTTPS, http", "https"),
        ("10.0.0.1", "gopher", "http"),
        ("10.0.0.1", None, "http"),
        ("198.51.100.9", "https", "http"),
    ],
)
def test_forwarded_proto_only_from_trusted_peer(
    peer: str, header: str | None, expected: str
) -> None:
    assert resolve_scheme("http", peer, header, PROXIES) == expected


def test_request_helpers_read_the_connection() -> None:
    request = Request(
        {
            "type": "http",
            "scheme": "http",
            "server": ("marten.test", 80),
            "path": "/",
            "headers": [(b"x-forwarded-for", b"198.51.100.7"), (b"x-forwarded-proto", b"https")],
            "client": ("10.0.0.1", 5000),
        }
    )
    assert client_ip(request, PROXIES) == "198.51.100.7"
    assert request_scheme(request, PROXIES) == "https"
    assert client_ip(request, []) == "10.0.0.1"
    assert request_scheme(request, []) == "http"


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("198.51.100.7:5555", "198.51.100.7"),
        ("[2001:db8::1]:443", "2001:db8::1"),
        ("[2001:db8::1]", "2001:db8::1"),
        ("2001:db8::1", "2001:db8::1"),
    ],
)
def test_ports_on_forwarded_entries_are_ignored(entry: str, expected: str) -> None:
    assert resolve_client_ip("10.0.0.1", [f"{entry}, 10.0.0.2:8080"], PROXIES) == expected


@pytest.mark.parametrize("entry", ["[2001:db8::1]junk", "198.51.100.7:http", "[]:80"])
def test_malformed_port_syntax_stops_the_walk(entry: str) -> None:
    assert resolve_client_ip("10.0.0.1", [entry], PROXIES) == "10.0.0.1"
