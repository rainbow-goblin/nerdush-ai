"""Normalization helpers for infrastructure host identity resolution."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from typing import Any

_MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)
_IP_TOKEN_RE = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?![0-9.])")
_MAC_TOKEN_RE = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")
_NAME_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z][A-Za-z0-9_.-]{1,252}(?![A-Za-z0-9_.-])")


def normalize_ipv4(value: Any) -> str | None:
    """Return a non-loopback IPv4 address without a prefix length."""

    text = str(value or "").strip()
    if not text:
        return None
    try:
        address = ipaddress.ip_interface(text).ip if "/" in text else ipaddress.ip_address(text)
    except ValueError:
        return None
    if address.version != 4 or address.is_loopback:
        return None
    return str(address)


def normalize_mac(value: Any) -> str | None:
    """Return a lower-case colon-separated unicast MAC address."""

    text = str(value or "").strip().lower().replace("-", ":")
    if not _MAC_RE.fullmatch(text):
        return None
    if text == "00:00:00:00:00:00" or text.startswith("01:"):
        return None
    return text


def host_selector_tokens(text: str) -> list[str]:
    """Extract bounded candidate IP, MAC and host/DNS tokens in stable order."""

    value = str(text or "")
    candidates: list[tuple[int, str]] = []
    candidates.extend((match.start(), match.group(0)) for match in _IP_TOKEN_RE.finditer(value))
    candidates.extend((match.start(), match.group(0)) for match in _MAC_TOKEN_RE.finditer(value))
    candidates.extend((match.start(), match.group(0)) for match in _NAME_TOKEN_RE.finditer(value))
    seen: set[str] = set()
    result: list[str] = []
    for _, candidate in sorted(candidates):
        key = candidate.casefold()
        if key not in seen:
            seen.add(key)
            result.append(candidate)
    return result


def addresses_from_interface(value: Any) -> set[str]:
    """Collect normalized non-loopback IPv4 addresses from an interface value."""

    result: set[str] = set()
    items: Iterable[Any]
    if isinstance(value, (str, bytes, Mapping)):
        items = (value,)
    elif isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        items = value
    else:
        items = ()
    for item in items:
        if isinstance(item, Mapping):
            candidate = item.get("address") or item.get("ipv4")
        else:
            candidate = item
        if address := normalize_ipv4(candidate):
            result.add(address)
    return result
