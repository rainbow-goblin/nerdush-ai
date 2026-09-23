"""Normalization helpers for infrastructure host identity resolution."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)
_IP_TOKEN_RE = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?![0-9.])")
_MAC_TOKEN_RE = re.compile(
    r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])"
)
_NAME_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])[A-Za-z][A-Za-z0-9_.-]{1,252}(?![A-Za-z0-9_.-])"
)
_PLACEHOLDER_IDENTIFIERS = frozenset(
    {
        "",
        "0",
        "na",
        "n/a",
        "none",
        "null",
        "unknown",
        "not applicable",
        "not specified",
        "default string",
        "system serial number",
        "to be filled by o.e.m.",
    }
)
_ZERO_UUIDS = frozenset(
    {
        "00000000-0000-0000-0000-000000000000",
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
    }
)
HOST_FINGERPRINT_SCHEMA = "host-fingerprint/v1"


@dataclass(frozen=True, slots=True)
class HostSelectorSpan:
    """One syntactically bounded host-reference candidate in source text."""

    start: int
    end: int
    text: str
    kind: str


def normalize_ipv4(value: Any) -> str | None:
    """Return an identity-eligible IPv4 address without a prefix length."""

    text = str(value or "").strip()
    if not text:
        return None
    try:
        address = (
            ipaddress.ip_interface(text).ip
            if "/" in text
            else ipaddress.ip_address(text)
        )
    except ValueError:
        return None
    if (
        address.version != 4
        or address.is_loopback
        or address in ipaddress.ip_network("128.0.0.0/8")
    ):
        return None
    return str(address)


def normalize_mac(value: Any) -> str | None:
    """Return a lower-case colon-separated unicast MAC address."""

    text = str(value or "").strip().lower().replace("-", ":")
    if not _MAC_RE.fullmatch(text):
        return None
    if text == "00:00:00:00:00:00" or int(text[:2], 16) & 1:
        return None
    return text


def normalize_hardware_identifier(value: Any) -> str | None:
    """Normalize a UUID/serial and reject common firmware placeholders."""

    text = " ".join(str(value or "").strip().split()).casefold()
    if text in _PLACEHOLDER_IDENTIFIERS or text in _ZERO_UUIDS:
        return None
    compact = re.sub(r"[^0-9a-z]", "", text)
    if not compact or len(set(compact)) == 1:
        return None
    return text


def host_fingerprint(
    *,
    physical_macs: Iterable[Any],
    product_uuid: Any = None,
    serials: Iterable[Any] = (),
    preferred_mac: Any = None,
) -> dict[str, Any]:
    """Build a stable host identity from one physical NIC and hardware IDs.

    All physical MACs are retained as identity evidence.  The checksum uses a
    deterministic primary MAC: the default-route NIC when supplied, otherwise
    the lexicographically first normalized physical MAC.  UUID/serial values
    strengthen the identity but are never accepted when they are degenerate.
    """

    macs = sorted(
        {normalized for value in physical_macs if (normalized := normalize_mac(value))}
    )
    preferred = normalize_mac(preferred_mac)
    primary_mac = preferred if preferred in macs else (macs[0] if macs else None)
    uuid = normalize_hardware_identifier(product_uuid)
    # The caller supplies serials in authority order: product, chassis, board,
    # platform-specific. Keep that order so a less authoritative serial cannot
    # replace the primary merely because it sorts earlier.
    normalized_serials = list(
        dict.fromkeys(
            normalized
            for value in serials
            if (normalized := normalize_hardware_identifier(value))
        )
    )
    if primary_mac is None:
        return {
            "schema": HOST_FINGERPRINT_SCHEMA,
            "status": "insufficient",
            "reason": "no_physical_mac",
            "value": None,
            "primary_mac": None,
            "physical_macs": macs,
            "product_uuid": uuid,
            "serials": normalized_serials,
        }
    material = {
        "schema": HOST_FINGERPRINT_SCHEMA,
        "primary_mac": primary_mac,
        "product_uuid": uuid or "",
        "serial": normalized_serials[0] if normalized_serials else "",
    }
    digest = hashlib.sha256(
        json.dumps(
            material,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema": HOST_FINGERPRINT_SCHEMA,
        "status": "verified",
        "algorithm": "sha256",
        "value": digest,
        "primary_mac": primary_mac,
        "physical_macs": macs,
        "product_uuid": uuid,
        "serials": normalized_serials,
    }


def host_selector_spans(text: str) -> list[HostSelectorSpan]:
    """Extract non-overlapping IP, MAC and host/DNS spans in stable order.

    Character spans intentionally precede NLP tokenization.  SpaCy may split
    FQDN, IPv4 and MAC literals on punctuation; identity matching must retain
    the exact original reference independently of that parser behaviour.
    """

    value = str(text or "")
    candidates: list[HostSelectorSpan] = []
    for kind, pattern in (
        ("ipv4", _IP_TOKEN_RE),
        ("mac", _MAC_TOKEN_RE),
        ("name", _NAME_TOKEN_RE),
    ):
        for match in pattern.finditer(value):
            candidate = match.group(0)
            end = match.end()
            if kind == "name":
                # Preserve dots inside FQDNs while leaving sentence-final
                # punctuation outside the reference span.
                trimmed = candidate.rstrip(".")
                if not trimmed:
                    continue
                end -= len(candidate) - len(trimmed)
                candidate = trimmed
            candidates.append(HostSelectorSpan(match.start(), end, candidate, kind))

    result: list[HostSelectorSpan] = []
    occupied: list[tuple[int, int]] = []
    seen: set[tuple[int, int, str]] = set()
    for candidate in sorted(
        candidates,
        key=lambda item: (item.start, -(item.end - item.start), item.kind),
    ):
        key = (candidate.start, candidate.end, candidate.text.casefold())
        if key in seen or any(
            candidate.start < end and candidate.end > start for start, end in occupied
        ):
            continue
        seen.add(key)
        occupied.append((candidate.start, candidate.end))
        result.append(candidate)
    return result


def host_selector_tokens(text: str) -> list[str]:
    """Return unique candidate values while preserving source order."""

    seen: set[str] = set()
    result: list[str] = []
    for span in host_selector_spans(text):
        key = span.text.casefold()
        if key not in seen:
            seen.add(key)
            result.append(span.text)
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
