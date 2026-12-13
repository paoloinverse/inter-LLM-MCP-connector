"""Network-interface discovery for the HTTP listener (SP-05, spec 6.2).

Spec section 6.2: the bind-address choices are ``127.0.0.1`` (localhost),
``0.0.0.0`` (all interfaces) and every active IPv4/IPv6 NIC on the host, as
reported by :func:`psutil.net_if_addrs`. The GUI (SP-07) renders exactly this
list in its interface dropdown; the CLI (SP-05) validates ``--host`` against
the same rules.

Interfaces that are administratively down are skipped, as are loopback and
wildcard addresses reported per-NIC (the canonical loopback/wildcard entries
are always first and never duplicated). IPv6 link-local addresses keep their
``%zone`` suffix - that is what the OS needs to bind a scoped address.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Literal

import psutil

from ..core.errors import ListenerConfigError

Family = Literal["IPv4", "IPv6"]

LOOPBACK_HOST = "127.0.0.1"
WILDCARD_HOST = "0.0.0.0"


@dataclass(frozen=True)
class BindInterface:
    """One selectable bind address (spec 6.2)."""

    address: str
    name: str
    family: Family
    is_loopback: bool = False
    is_wildcard: bool = False

    @property
    def label(self) -> str:
        """Human-readable dropdown label, e.g. ``eth0 — 192.168.1.5 (IPv4)``."""
        if self.is_loopback:
            return f"localhost — {self.address} (loopback)"
        if self.is_wildcard:
            return f"all interfaces — {self.address} (wildcard)"
        return f"{self.name} — {self.address} ({self.family})"


#: The two fixed choices, always present and always first (spec 6.2).
_FIXED_INTERFACES = (
    BindInterface(LOOPBACK_HOST, "loopback", "IPv4", is_loopback=True),
    BindInterface(WILDCARD_HOST, "all interfaces", "IPv4", is_wildcard=True),
)


def _normalize_ip(value: str) -> str:
    """Lower-case/compress an IP literal, keeping any IPv6 ``%zone`` suffix."""
    raw = value.strip()
    if not raw:
        return raw
    address, sep, zone = raw.partition("%")
    try:
        normalized = str(ipaddress.ip_address(address))
    except ValueError:
        return raw
    return f"{normalized}%{zone}" if sep else normalized


def _strip_zone(value: str) -> str:
    return value.split("%", 1)[0]


def is_loopback_host(host: str) -> bool:
    """True for ``localhost``, ``127.0.0.0/8`` and ``::1`` (zone-aware)."""
    candidate = _strip_zone((host or "").strip()).strip("[]").lower()
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def is_wildcard_host(host: str) -> bool:
    """True for ``0.0.0.0`` and ``::``."""
    candidate = _strip_zone((host or "").strip()).strip("[]")
    try:
        return ipaddress.ip_address(candidate).is_unspecified
    except ValueError:
        return False


def validate_bind_host(host: str) -> str:
    """Validate a ``--host`` value; returns the normalized literal.

    Only IP literals and ``localhost`` are accepted: a bind host must be an
    address of this machine, not an arbitrary DNS name (spec 6.2). IPv6
    ``%zone`` suffixes are preserved - link-local addresses need them to bind.
    """
    candidate = (host or "").strip()
    if not candidate:
        raise ListenerConfigError("Bind host must not be empty.")
    if candidate.lower() == "localhost":
        return LOOPBACK_HOST
    address, sep, zone = candidate.partition("%")
    try:
        normalized = str(ipaddress.ip_address(address.strip("[]")))
    except ValueError as exc:
        raise ListenerConfigError(
            f"Invalid bind host {host!r}: expected an IP literal or 'localhost'."
        ) from exc
    return f"{normalized}%{zone}" if sep and zone else normalized


def discover_interfaces() -> list[BindInterface]:
    """Return the bind choices of spec 6.2 (loopback, wildcard, then NICs).

    ``psutil.net_if_addrs`` is patched in tests; a psutil failure degrades to
    just the two fixed choices instead of taking the listener down.
    """
    interfaces: list[BindInterface] = list(_FIXED_INTERFACES)
    seen = {_strip_zone(item.address).lower() for item in interfaces}

    try:
        addresses = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
    except Exception:  # noqa: BLE001 - discovery must never break startup
        return interfaces

    discovered: list[BindInterface] = []
    for name in sorted(addresses):
        stat = stats.get(name)
        if stat is not None and not stat.isup:
            continue
        for entry in addresses[name]:
            if entry.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            address = _normalize_ip(entry.address)
            bare = _strip_zone(address).lower()
            if not bare or bare in seen:
                continue
            try:
                parsed = ipaddress.ip_address(bare)
            except ValueError:
                continue
            if parsed.is_loopback or parsed.is_unspecified:
                continue
            seen.add(bare)
            family: Family = "IPv4" if entry.family == socket.AF_INET else "IPv6"
            discovered.append(BindInterface(address=address, name=name, family=family))

    discovered.sort(key=lambda item: (item.family != "IPv4", item.name, item.address))
    return interfaces + discovered
