"""Look up public IP network registrations through the IANA RDAP bootstrap."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from urllib.parse import unquote

import httpx

from nerdush.address_policy import public_ip_address


Address = IPv4Address | IPv6Address
Network = IPv4Network | IPv6Network
_BOOTSTRAP = "https://data.iana.org/rdap/ipv{version}.json"
_ACCEPT = "application/rdap+json, application/json"
_REDIRECTS = {301, 302, 303, 307, 308}


class _RdapError(ValueError):
    def __init__(self, code: str, source_url: str | None = None) -> None:
        super().__init__(code)
        self.source_url = source_url


def _authority(value: str) -> httpx.URL | None:
    try:
        url = httpx.URL(value)
        if (url.scheme != "https" or not url.host or url.userinfo or url.port not in {None, 443}
                or url.query or url.fragment):
            return None
    except (httpx.InvalidURL, ValueError):
        return None
    try:
        ip_address(url.host)
    except ValueError:
        return url.copy_with(path=url.path.rstrip("/") + "/")
    return None


def _request_key(url: httpx.URL) -> tuple[str, int, str]:
    return url.host, url.port or 443, unquote(url.path).rstrip("/")


@dataclass(frozen=True)
class _Bootstrap:
    networks: tuple[tuple[Network, httpx.URL], ...]
    authorities: frozenset[httpx.URL]

    @classmethod
    def parse(cls, document: Mapping, version: int) -> _Bootstrap:
        networks, authorities = [], set()
        services = document.get("services")
        if not isinstance(services, list):
            raise _RdapError("rdap_invalid_bootstrap")
        for service in services:
            if (not isinstance(service, list) or len(service) != 2
                    or any(not isinstance(part, list) for part in service)):
                continue
            prefixes, endpoints = service
            urls = [url for endpoint in endpoints if isinstance(endpoint, str)
                    and (url := _authority(endpoint)) is not None]
            if not urls:
                continue
            for prefix in prefixes:
                if not isinstance(prefix, str):
                    continue
                try:
                    network = ip_network(prefix)
                except ValueError:
                    continue
                if network.version == version:
                    networks.append((network, urls[0]))
                    authorities.update(urls)
        if not networks:
            raise _RdapError("rdap_invalid_bootstrap")
        return cls(tuple(networks), frozenset(authorities))

    def lookup_urls(self, address: Address) -> tuple[httpx.URL, set[tuple[str, int, str]]]:
        selected = max(
            ((network, url) for network, url in self.networks if address in network),
            key=lambda item: item[0].prefixlen,
            default=None,
        )
        if selected is None:
            raise _RdapError("rdap_registry_unavailable")
        path = f"ip/{address}"
        return selected[1].join(path), {_request_key(url.join(path)) for url in self.authorities}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _organization(document: Mapping) -> str | None:
    entities = document.get("entities")
    if not isinstance(entities, list):
        return None
    for entity in entities:
        if not isinstance(entity, Mapping):
            continue
        roles = entity.get("roles")
        if not isinstance(roles, list) or "registrant" not in roles:
            continue
        card = entity.get("vcardArray")
        if (not isinstance(card, list) or len(card) != 2 or card[0] != "vcard"
                or not isinstance(card[1], list)):
            continue
        properties = {entry[0]: entry[3] for entry in card[1] if isinstance(entry, list)
                      and len(entry) == 4 and isinstance(entry[0], str)}
        organization = properties.get("org")
        if isinstance(organization, list):
            organization = " ".join(part for part in organization if isinstance(part, str)) or None
        if _text(organization):
            return organization
        if properties.get("kind") == "org":
            return _text(properties.get("fn"))
    return None


def _registration(document: Mapping, address: Address, url: httpx.URL) -> dict:
    try:
        start = ip_address(_text(document.get("startAddress")))
        end = ip_address(_text(document.get("endAddress")))
    except ValueError as exc:
        raise _RdapError("rdap_invalid_registration", str(url)) from exc
    if (document.get("objectClassName") != "ip network" or
            start.version != address.version or end.version != address.version or
            not int(start) <= int(address) <= int(end)):
        raise _RdapError("rdap_invalid_registration", str(url))
    return {
        "address": str(address),
        "registrar": url.host,
        "source_url": str(url),
        "name": _text(document.get("name")),
        "handle": _text(document.get("handle")),
        "start_address": str(start),
        "end_address": str(end),
        "country": _text(document.get("country")),
        "organization": _organization(document),
        "observed_at": datetime.now(UTC).isoformat(),
    }


class RdapService:
    """Read one public IP registration and retain its original lookup time."""

    def __init__(
        self, redis_client, *, cache_prefix: str, timeout_seconds: float,
        cache_ttl_seconds: int, max_response_bytes: int, ipv6: bool,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.redis = redis_client
        self.cache_prefix = f"{cache_prefix.rstrip(':')}:rdap:v1"
        self.timeout_seconds = timeout_seconds
        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_response_bytes = max_response_bytes
        self.ipv6 = ipv6
        self.client = client
        self._bootstrap: dict[int, tuple[float, _Bootstrap]] = {}
        self._bootstrap_lock = asyncio.Lock()

    async def lookup(self, address: str, *, force_refresh: bool = False) -> dict:
        try:
            target = public_ip_address(address, ipv6=self.ipv6)
        except ValueError as exc:
            return {"address": address, "error": str(exc)}
        try:
            address = str(target)
            key = f"{self.cache_prefix}:{address}"
            async with asyncio.timeout(self.timeout_seconds):
                if self.cache_ttl_seconds > 0 and not force_refresh:
                    raw = await self.redis.get(key)
                    if raw is not None:
                        try:
                            cached = json.loads(raw)
                        except (ValueError, UnicodeError):
                            cached = None
                        if isinstance(cached, dict) and cached.get("address") == address:
                            return {**cached, "cache_hit": True}
                if self.client is None:
                    async with httpx.AsyncClient() as client:
                        result = await self._fetch(client, target)
                else:
                    result = await self._fetch(self.client, target)
                if self.cache_ttl_seconds > 0:
                    await self.redis.set(key, json.dumps(result), ex=self.cache_ttl_seconds)
                return result
        except _RdapError as exc:
            result = {"address": address, "error": str(exc)}
            if exc.source_url:
                result["source_url"] = exc.source_url
            return result
        except (TimeoutError, httpx.TimeoutException):
            return {"address": address, "error": "rdap_timeout"}
        except httpx.HTTPError:
            return {"address": address, "error": "rdap_transport_error"}

    async def _fetch(self, client: httpx.AsyncClient, address: Address) -> dict:
        async with self._bootstrap_lock:
            bootstrap = self._bootstrap.get(address.version)
            if bootstrap is None or bootstrap[0] <= time.monotonic():
                bootstrap_url = httpx.URL(_BOOTSTRAP.format(version=address.version))
                document, _ = await self._request(client, bootstrap_url)
                registry = _Bootstrap.parse(document, address.version)
                self._bootstrap[address.version] = (time.monotonic() + self.cache_ttl_seconds, registry)
            else:
                registry = bootstrap[1]
        url, allowed = registry.lookup_urls(address)
        document, source_url = await self._request(client, url, redirects=allowed)
        return _registration(document, address, source_url)

    async def _request(
        self, client: httpx.AsyncClient, url: httpx.URL, *,
        redirects: set[tuple[str, int, str]] | None = None,
    ) -> tuple[dict, httpx.URL]:
        visited = set()
        while _request_key(url) not in visited:
            visited.add(_request_key(url))
            async with client.stream("GET", url, headers={"Accept": _ACCEPT},
                                     timeout=self.timeout_seconds, follow_redirects=False) as response:
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("Location")
                    try:
                        redirect = url.join(location) if location else None
                    except (httpx.InvalidURL, ValueError):
                        redirect = None
                    if (redirects is None or redirect is None or _authority(str(redirect)) is None
                            or _request_key(redirect) not in redirects):
                        raise _RdapError("rdap_invalid_redirect", str(url))
                    url = redirect
                    continue
                if response.status_code == 404 and redirects is not None:
                    raise _RdapError("rdap_record_not_found", str(url))
                if response.status_code == 429:
                    raise _RdapError("rdap_rate_limited", str(url))
                if not response.is_success:
                    raise _RdapError("rdap_http_error", str(url))
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > self.max_response_bytes:
                        raise _RdapError("rdap_response_too_large", str(url))
                    body.extend(chunk)
            try:
                document = json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise _RdapError("rdap_invalid_response", str(url)) from exc
            if not isinstance(document, dict):
                raise _RdapError("rdap_invalid_response", str(url))
            return document, url
        raise _RdapError("rdap_redirect_loop", str(url))
