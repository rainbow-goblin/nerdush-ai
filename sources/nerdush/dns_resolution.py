"""Bounded DNS observations through explicitly configured recursive servers.

This service never resolves through libc or creates asset identities. Positive,
negative and failed responses from different DNS views remain separate evidence.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import ipaddress
import re
import time

import dns.asyncresolver
import dns.exception
import dns.name
import dns.rcode
import dns.rdatatype
import dns.resolver
import dns.reversename


RECORD_TYPES = frozenset({"A", "AAAA", "PTR", "CNAME", "MX", "NS", "SOA", "SRV", "TXT"})
COMPLETE_STATUSES = frozenset({"ok", "no_answer", "nxdomain"})


def iso_time(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, UTC).isoformat()


def epoch_time(value):
    return datetime.fromisoformat(value).timestamp() if value else 0.0


def normalize_target(value):
    """Validate DNS syntax; a source string can never become command text."""
    value = str(value).strip()
    try:
        address = ipaddress.ip_address(value.strip("[]"))
        if address.is_unspecified or address.is_multicast or address.is_loopback or "%" in str(address):
            raise ValueError("dns_address_not_an_asset_locator")
        return str(address)
    except ValueError:
        if ":" in value or "%" in value or value.startswith("["):
            raise ValueError("invalid_dns_target") from None
    try:
        name = dns.name.from_unicode(value).canonicalize().to_text(omit_final_dot=True)
    except (dns.exception.DNSException, UnicodeError):
        raise ValueError("invalid_dns_target") from None
    if (len(name) > 253 or not name or all(part.isdecimal() for part in name.split("."))
            or any(not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", part)
                   for part in name.split("."))):
        raise ValueError("invalid_dns_target")
    return name


def is_address(value):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def lookup_key(server, name, record_type):
    return hashlib.sha256(f"{server}|{name}|{record_type}".encode()).hexdigest()


def consistent_forward(item, servers, record_types=("A", "AAAA")):
    """Require every enabled address family in each configured resolver view."""
    return bool(servers and item.get("complete") and not item.get("conflict")
                and all(set(item.get("views", {}).get(kind, {})) == set(servers)
                        for kind in record_types))


def cname_names(lookup):
    """Use only the answer's actual CNAME chain, never unrelated additional data."""
    if lookup["record_type"] not in {"A", "AAAA"}:
        return []
    names, current = [], lookup["query_name"]
    links = {row["owner"]: row["value"] for row in lookup["records"] if row["record_type"] == "CNAME"}
    for _ in range(17):
        if current in names:
            break
        names.append(current)
        if current not in links:
            break
        current = links[current]
    if lookup.get("canonical_name") and lookup["canonical_name"] not in names:
        names.append(lookup["canonical_name"])
    return names


def negative_expiry(responses):
    """RFC 2308 lifetime: min(SOA TTL, SOA minimum), bounded by any CNAME."""
    lifetimes = []
    for response in responses:
        soa = [min(rrset.ttl, *(item.minimum for item in rrset))
               for rrset in response.authority if rrset.rdtype == dns.rdatatype.SOA]
        if not soa:
            return None
        lifetimes.extend(soa)
        lifetimes.extend(rrset.ttl for rrset in response.answer
                         if rrset.rdtype in {dns.rdatatype.CNAME, dns.rdatatype.DNAME})
    return iso_time(time.time() + min(lifetimes)) if lifetimes else None


class DnsResolutionService:
    def __init__(self, settings, network_settings, *, transport=None, ipv6=True):
        self.settings = settings
        self.ipv6 = ipv6
        self.forward_types = ("A", "AAAA") if ipv6 else ("A",)
        inherited = [server for network in network_settings.networks
                     for server in (network.dns_servers if network.dns_servers is not None
                                    else network_settings.nmap_dns_servers)]
        from nerdush.address_policy import allowed
        self.servers = tuple(server for server in dict.fromkeys(settings.servers or [*inherited, *network_settings.nmap_dns_servers])
                             if allowed(server, ipv6))
        self._transport = transport or self._query
        self._semaphore = asyncio.Semaphore(settings.concurrency)
        self._cache = OrderedDict()

    async def _query(self, server, name, record_type):
        resolver = dns.asyncresolver.Resolver(configure=False)
        resolver.nameservers = [server]
        resolver.timeout = self.settings.timeout_seconds
        resolver.lifetime = self.settings.lifetime_seconds
        qname = dns.reversename.from_address(name) if record_type == "PTR" and is_address(name) else name + "."
        answer = await resolver.resolve(qname, record_type, search=False, raise_on_no_answer=False)
        rows = []
        for rrset in answer.response.answer:
            kind = dns.rdatatype.to_text(rrset.rdtype)
            owner = rrset.name.canonicalize().to_text(omit_final_dot=True)
            for item in rrset:
                value = (item.target.canonicalize().to_text(omit_final_dot=True)
                         if kind in {"CNAME", "DNAME", "PTR", "NS"} else item.to_text())
                rows.append({"owner": owner, "record_type": kind, "value": value,
                             "ttl_seconds": rrset.ttl, "expires_at": iso_time(time.time() + rrset.ttl)})
        # dnspython uses MAX_TTL when a negative answer has no SOA. That is
        # an unknown negative lifetime, not a cacheable answer until 2162.
        expires_at = iso_time(answer.expiration) if answer.rrset is not None else negative_expiry([answer.response])
        return {"status": "ok" if answer.rrset is not None else "no_answer",
                "canonical_name": answer.canonical_name.canonicalize().to_text(omit_final_dot=True),
                "addresses": [str(item.address) for item in answer] if record_type in {"A", "AAAA"} else [],
                "records": rows, "expires_at": expires_at}

    async def _lookup(self, server, name, kind, force):
        key = lookup_key(server, name, kind)
        cached = self._cache.get(key)
        if not force and cached and cached[0] > time.time():
            self._cache.move_to_end(key)
            return key, {**deepcopy(cached[1]), "cached": True}
        async with self._semaphore:
            attempted = time.time()
            result = {"query_name": name, "record_type": kind, "resolver": server,
                      "attempted_at": iso_time(attempted), "observed_at": None,
                      "expires_at": iso_time(attempted), "canonical_name": "", "addresses": [],
                      "records": [], "status": "unavailable", "error": "", "complete": False, "cached": False}
            try:
                async with asyncio.timeout(self.settings.lifetime_seconds):
                    value = await self._transport(server, name, kind)
                result.update(value)
                result["observed_at"] = iso_time()
                result["complete"] = result["status"] in COMPLETE_STATUSES
                if len(result["records"]) > self.settings.max_records_per_query:
                    result["records"] = result["records"][:self.settings.max_records_per_query]
                    result.update(complete=False, error="dns_record_limit")
            except dns.resolver.NXDOMAIN as exc:
                result.update(status="nxdomain", observed_at=iso_time(), complete=True,
                              expires_at=negative_expiry(exc.responses().values()))
            except (dns.exception.Timeout, TimeoutError):
                result.update(status="timeout", error="dns_query_timeout")
            except dns.resolver.NoNameservers as exc:
                codes = {dns.rcode.to_text(item[4].rcode()) for item in exc.kwargs.get("errors", [])
                         if len(item) > 4 and item[4] is not None}
                status = "servfail" if "SERVFAIL" in codes else "refused" if "REFUSED" in codes else "unavailable"
                result.update(status=status, error=type(exc).__name__)
            except (dns.exception.DNSException, OSError) as exc:
                result.update(status="unavailable", error=type(exc).__name__)
            expires = min(epoch_time(result["expires_at"]), time.time() + self.settings.max_cache_ttl_seconds)
            if result["complete"] and expires > time.time():
                self._cache[key] = (expires, deepcopy(result))
                self._cache.move_to_end(key)
                while len(self._cache) > self.settings.cache_entries:
                    self._cache.popitem(last=False)
            return key, result

    async def resolve(self, targets, *, mode="cross", record_types=None, force_refresh=False, bulk=False):
        if not self.settings.enabled:
            raise ValueError("dns_resolution_disabled")
        if not self.servers:
            raise ValueError("dns_servers_not_configured")
        if mode not in {"forward", "reverse", "cross"}:
            raise ValueError("invalid_dns_mode")
        targets = list(dict.fromkeys(normalize_target(value) for value in targets))
        from nerdush.address_policy import allowed
        if not self.ipv6:
            targets = [value for value in targets if allowed(value, False)]
            if not targets:
                raise ValueError("ipv6_disabled")
            if record_types and "AAAA" in record_types:
                raise ValueError("dns_record_type_disabled: AAAA (ipv6=false)")
        if not targets or (not bulk and len(targets) > self.settings.max_targets_per_call):
            raise ValueError("dns_target_limit")
        if mode != "reverse":
            targets = list(dict.fromkeys([*targets, *(normalize_target(value + "." + domain)
                for value in targets if not is_address(value) and "." not in value
                for domain in self.settings.search_domains)]))
        kinds = list(dict.fromkeys(record_types or self.forward_types))
        if not kinds or any(kind not in RECORD_TYPES for kind in kinds):
            raise ValueError("unsupported_dns_record_type")
        if mode == "reverse" and any(not is_address(value) for value in targets):
            raise ValueError("reverse_dns_requires_ip_address")
        if mode == "forward" and any(is_address(value) for value in targets):
            raise ValueError("forward_dns_requires_name")
        maximum = self.settings.max_queries_per_refresh if bulk else self.settings.max_queries_per_call
        timeout = self.settings.refresh_timeout_seconds if bulk else self.settings.request_timeout_seconds
        lookups, seen, issues = {}, set(targets), []
        frontier = list(targets)
        attempted = set()
        async def run():
            nonlocal frontier
            for depth in range(self.settings.max_cross_depth + 1 if mode == "cross" else 1):
                requests = []
                for target in frontier:
                    types = ["PTR"] if is_address(target) or mode == "reverse" else list(dict.fromkeys(
                        [*kinds, *(self.forward_types if mode == "cross" else [])]))
                    for server in self.servers:
                        for kind in types:
                            key = lookup_key(server, target, kind)
                            if key in attempted:
                                continue
                            if len(attempted) >= maximum:
                                if "dns_query_limit" not in issues:
                                    issues.append("dns_query_limit")
                                continue
                            attempted.add(key)
                            requests.append((server, target, kind))
                async def capture(request):
                    key, value = await self._lookup(*request, force_refresh)
                    if not self.ipv6:
                        value["addresses"] = [address for address in value["addresses"] if allowed(address, False)]
                        value["records"] = [record for record in value["records"]
                            if record["record_type"] != "AAAA" and allowed(record["value"], False)]
                    lookups[key] = value
                await asyncio.gather(*(capture(request) for request in requests))
                next_targets = []
                if mode != "cross":
                    break
                for server, target, kind in requests:
                    result = lookups[lookup_key(server, target, kind)]
                    values = [*result["addresses"], *cname_names(result)]
                    values += [r["value"] for r in result["records"] if r["record_type"] == "PTR"]
                    for value in values:
                        try:
                            value = normalize_target(value)
                        except ValueError:
                            continue
                        if not allowed(value, self.ipv6):
                            continue
                        if value not in seen:
                            seen.add(value)
                            next_targets.append(value)
                frontier = next_targets
                if not frontier:
                    break
                if depth == self.settings.max_cross_depth:
                    issues.append("dns_cross_depth_limit")
        try:
            async with asyncio.timeout(timeout):
                await run()
        except TimeoutError:
            issues.append("dns_operation_timeout")
        # Forward-confirm PTR answers within the SAME resolver view.
        for result in lookups.values():
            if result["record_type"] != "PTR":
                continue
            for row in result["records"]:
                if row["record_type"] != "PTR":
                    continue
                checks = [lookups.get(lookup_key(result["resolver"], row["value"], kind)) for kind in self.forward_types]
                answers = {address for check in checks if check for address in check["addresses"]}
                row["forward_confirmed"] = (result["query_name"] in answers if all(check and check["complete"] for check in checks)
                                             else True if result["query_name"] in answers else None)
        names = {}
        for key, result in lookups.items():
            if result["record_type"] not in {"A", "AAAA"}:
                continue
            for name in cname_names(result):
                item = names.setdefault(name, {"addresses": set(), "lookup_keys": set(), "views": {}, "complete": True})
                item["addresses"].update(result["addresses"])
                item["lookup_keys"].add(key)
                item["complete"] &= result["complete"]
                if result["complete"]:
                    item["views"].setdefault(result["record_type"], {})[result["resolver"]] = tuple(sorted(result["addresses"]))
        for name, item in names.items():
            item["conflict"] = any(len(set(views.values())) > 1 for views in item["views"].values())
            item["addresses"] = sorted(item["addresses"])
            item["lookup_keys"] = sorted(item["lookup_keys"])
        return {"targets": targets, "lookups": dict(sorted(lookups.items())), "names": names,
                "complete": not issues and all(value["complete"] for value in lookups.values()),
                "issues": issues, "servers": list(self.servers)}


def retained_report(resolved):
    """Use the same retained-result and original observation contract as other tools."""
    from nerdush.observations.adapters import normalize_result, assess_groups
    from nerdush.observations.records import Origin
    rows, origins = [], []
    for key, lookup in resolved["lookups"].items():
        for record in lookup["records"] or [{}]:
            rows.append({"target": lookup["query_name"], "resolver": lookup["resolver"],
                         "record_type": record.get("record_type", lookup["record_type"]),
                         "owner": record.get("owner"), "value": record.get("value"),
                         "ttl_seconds": record.get("ttl_seconds"), "observed_at": lookup["observed_at"],
                         "expires_at": record.get("expires_at", lookup["expires_at"]), "status": lookup["status"],
                         "forward_confirmed": record.get("forward_confirmed")})
            origins.append(key)
    complete = resolved["complete"]
    failures = [{"source": "dns", "code": lookup["error"] or lookup["status"],
                 "resolver": lookup["resolver"], "target": lookup["query_name"], "record_type": lookup["record_type"]}
                for lookup in resolved["lookups"].values() if not lookup["complete"]]
    failed = not any(lookup["complete"] for lookup in resolved["lookups"].values())
    report = normalize_result({"source": "dns", "rows": rows, "query_complete": complete,
        "execution_status": "complete" if complete else "failed" if failed else "partial",
        "coverage": {"objects": "complete" if complete else "partial", "fields": "complete", "predicates": "complete"},
        "issues": [{"source": "dns", "code": code} for code in resolved["issues"]] + failures,
        "diagnostics": [{"code": "dns_resolvers", "servers": resolved["servers"]}],
        "column_semantics": {
            **{key: {"kind": "DnsLookup", "field": field, "source_backed": True}
               for key, field in {"target": "query_name", "resolver": "resolver", "status": "status",
                                  "observed_at": "observed_at", "expires_at": "expires_at"}.items()},
            **{key: {"kind": "DnsRecord", "field": key, "source_backed": True}
               for key in ("owner", "value", "record_type", "ttl_seconds", "forward_confirmed")}},
        "columns": list(rows[0]) if rows else []})
    contract = report["observations"]
    contract["groups"], contract["default_evidence_ids"] = {}, []
    for key, lookup in resolved["lookups"].items():
        observed = lookup["observed_at"]
        contract["groups"][key] = Origin(evidence_id=key, source="dns", attempted_at=lookup["attempted_at"],
            collected_at=observed, source_observed_at=observed, acquisition="cache" if lookup["cached"] else "direct",
            freshness_max_age_seconds=max(0, epoch_time(lookup["expires_at"]) - epoch_time(observed)) if observed and lookup["expires_at"] else None,
            availability="present" if lookup["complete"] else "source_failed", reason=lookup["error"] or None).as_dict()
    contract["row_overrides"] = {str(index): {"evidence_ids": [key]} for index, key in enumerate(origins)}
    contract["assessments"] = assess_groups(contract["groups"])
    return report
