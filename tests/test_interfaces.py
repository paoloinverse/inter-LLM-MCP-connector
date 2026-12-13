"""SP-05 interface discovery (spec 6.2): loopback, wildcard, active NICs."""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from subagent_mcp.core.errors import ListenerConfigError
from subagent_mcp.transports import interfaces as ifaces


def _addr(family, address):
    return SimpleNamespace(family=family, address=address)


@pytest.fixture()
def fake_net(monkeypatch):
    def install(addrs, stats):
        monkeypatch.setattr(ifaces.psutil, "net_if_addrs", lambda: addrs)
        monkeypatch.setattr(ifaces.psutil, "net_if_stats", lambda: stats)

    return install


def test_fixed_choices_always_first(fake_net):
    fake_net({}, {})
    result = ifaces.discover_interfaces()
    assert [item.address for item in result] == ["127.0.0.1", "0.0.0.0"]
    assert result[0].is_loopback and result[0].label.startswith("localhost")
    assert result[1].is_wildcard and result[1].label.startswith("all interfaces")


def test_active_nics_are_discovered_and_sorted(fake_net):
    fake_net(
        {
            "eth1": [_addr(socket.AF_INET, "10.0.0.7")],
            "eth0": [
                _addr(socket.AF_INET, "192.168.1.5"),
                _addr(socket.AF_INET6, "2001:db8::5"),
            ],
            "lo": [
                _addr(socket.AF_INET, "127.0.0.1"),
                _addr(socket.AF_INET6, "::1"),
            ],
        },
        {name: SimpleNamespace(isup=True) for name in ("eth0", "eth1", "lo")},
    )
    result = ifaces.discover_interfaces()
    addresses = [item.address for item in result]
    assert addresses == ["127.0.0.1", "0.0.0.0", "192.168.1.5", "10.0.0.7", "2001:db8::5"]
    assert result[2].name == "eth0" and result[2].family == "IPv4"
    assert result[-1].family == "IPv6"


def test_down_and_duplicate_addresses_are_skipped(fake_net):
    fake_net(
        {
            "down0": [_addr(socket.AF_INET, "10.9.9.9")],
            "eth0": [
                _addr(socket.AF_INET, "0.0.0.0"),
                _addr(socket.AF_INET, "192.168.1.5"),
                _addr(socket.AF_INET, "192.168.1.5"),
            ],
        },
        {
            "down0": SimpleNamespace(isup=False),
            "eth0": SimpleNamespace(isup=True),
        },
    )
    result = ifaces.discover_interfaces()
    assert [item.address for item in result] == ["127.0.0.1", "0.0.0.0", "192.168.1.5"]


def test_ipv6_zone_is_preserved(fake_net):
    fake_net(
        {"eth0": [_addr(socket.AF_INET6, "fe80::1%eth0")]},
        {"eth0": SimpleNamespace(isup=True)},
    )
    result = ifaces.discover_interfaces()
    assert result[-1].address == "fe80::1%eth0"
    assert result[-1].family == "IPv6"


def test_discovery_failure_degrades_to_fixed_choices(monkeypatch):
    def boom():
        raise OSError("no netlink")

    monkeypatch.setattr(ifaces.psutil, "net_if_addrs", boom)
    assert [item.address for item in ifaces.discover_interfaces()] == ["127.0.0.1", "0.0.0.0"]


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.1.2.3", "::1", "[::1]", "::1%lo", "localhost", "LOCALHOST"],
)
def test_loopback_detection(host):
    assert ifaces.is_loopback_host(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "2001:db8::1", "example.com", ""])
def test_non_loopback_detection(host):
    assert not ifaces.is_loopback_host(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "0:0:0:0:0:0:0:0"])
def test_wildcard_detection(host):
    assert ifaces.is_wildcard_host(host)


def test_validate_bind_host_normalizes():
    assert ifaces.validate_bind_host("localhost") == "127.0.0.1"
    assert ifaces.validate_bind_host("0:0:0:0:0:0:0:1") == "::1"
    assert ifaces.validate_bind_host(" 192.168.1.5 ") == "192.168.1.5"
    assert ifaces.validate_bind_host("[::1]") == "::1"
    assert ifaces.validate_bind_host("fe80::1%eth0") == "fe80::1%eth0"


def test_validate_bind_host_rejects_names_and_garbage():
    with pytest.raises(ListenerConfigError, match="Invalid bind host"):
        ifaces.validate_bind_host("example.com")
    with pytest.raises(ListenerConfigError):
        ifaces.validate_bind_host("")
