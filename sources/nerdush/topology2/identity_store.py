"""Persist hardware anchors and classifications, never source payloads or secrets."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from zipfile import ZipFile

from .enrichment_projection import get_path, put_path
from .model import Snapshot
from .records import Host, from_mapping, to_mapping


class IdentityStoreError(RuntimeError):
    """An anchor checkpoint could not be loaded, validated or committed safely."""


@dataclass(frozen=True, slots=True)
class IdentityCheckpoint:
    raw: str | None
    snapshot: Snapshot


# CAS also protects a checkpoint from concurrent application instances or imports.
_CAS = """
local current = redis.call('GET', KEYS[1])
if ARGV[1] == 'absent' then
  if current then return 0 end
elseif current ~= ARGV[2] then return 0 end
if ARGV[3] == 'absent' then redis.call('DEL', KEYS[1])
else redis.call('SET', KEYS[1], ARGV[4]) end
return 1
"""


def project_identity(snapshot, declaration):
    """Keep only fields selected by the shared YAML persistence standard."""
    policy = declaration.identity["persistence"]
    hosts = {}
    for asset, host in snapshot.hosts.items():
        source, selected = to_mapping(host, declaration), {}
        for path in policy["retained_paths"]:
            value = get_path(source, path)
            if value is None:
                continue
            if path in policy["collection_fields"]:
                names = policy["collection_fields"][path]
                value = {key: {name: ({} if name == "addresses" else deepcopy(row[name]))
                               for name in names if name in row}
                         for key, row in value.items()}
            put_path(selected, path, value)
        hosts[asset] = selected
    return hosts


def restore_identity(hosts, declaration):
    """Reject damaged checkpoints rather than silently remapping hardware IDs."""
    if not isinstance(hosts, dict):
        raise IdentityStoreError("identity hosts must be a mapping")
    snapshot, names = Snapshot(), set()
    for asset, value in hosts.items():
        if (not isinstance(value, dict) or value.get("asset") != asset
                or not asset.startswith("asset:sha256:")
                or declaration.check_record("Host", value)):
            raise IdentityStoreError("invalid persisted hardware identity")
        if value["name"] in names:
            raise IdentityStoreError("duplicate persisted host name")
        names.add(value["name"])
        snapshot.hosts[asset] = from_mapping(Host, value)
    # Never let a caller import unrelated fields from a full graph as evidence.
    return Snapshot(hosts={asset: from_mapping(Host, value)
                          for asset, value in project_identity(snapshot, declaration).items()})


class RedisIdentityStore:
    """A permanent, versioned, atomic checkpoint in the existing runtime Redis DB."""

    def __init__(self, redis, key, declaration):
        self.redis, self.key, self.declaration = redis, key, declaration

    async def load(self):
        raw = await self.redis.get(self.key)
        if raw is None:
            return IdentityCheckpoint(None, Snapshot())
        try:
            value = json.loads(raw)
            if value["version"] != self.declaration.identity["persistence"]["version"]:
                raise IdentityStoreError("unsupported identity checkpoint version")
            snapshot = restore_identity(value["hosts"], self.declaration)
        except (KeyError, ValueError, TypeError) as exc:
            raise IdentityStoreError("invalid identity checkpoint") from exc
        return IdentityCheckpoint(raw, snapshot)

    async def _swap(self, expected, replacement):
        changed = await self.redis.eval(_CAS, 1, self.key,
            "absent" if expected is None else "present", expected or "",
            "absent" if replacement is None else "present", replacement or "")
        if changed != 1:
            raise IdentityStoreError("identity checkpoint changed concurrently")

    async def commit(self, checkpoint, snapshot, generation):
        # Retain disappeared hosts' anchors; reappearance must not re-key them.
        combined = {**checkpoint.snapshot.hosts}
        current_names = {host.name for host in snapshot.hosts.values()}
        combined = {asset: host for asset, host in combined.items() if host.name not in current_names}
        combined.update(snapshot.hosts)
        hosts = project_identity(Snapshot(hosts=combined), self.declaration)
        restore_identity(hosts, self.declaration)
        raw = json.dumps({"version": self.declaration.identity["persistence"]["version"],
                          "generation": generation, "hosts": hosts}, sort_keys=True, separators=(",", ":"))
        await self._swap(checkpoint.raw, raw)
        return raw

    async def rollback(self, checkpoint, committed):
        """Compensate only our own checkpoint if final file promotion fails."""
        await self._swap(committed, checkpoint.raw)

    async def import_dump(self, path):
        """Bootstrap an empty ledger from the current production ZIP, before startup."""
        checkpoint = await self.load()
        if checkpoint.raw is not None:
            raise IdentityStoreError("identity checkpoint already exists; import refused")
        with ZipFile(path) as archive:
            graph = json.loads(archive.read("graph2.json"))
        snapshot = restore_identity(graph["root"]["hosts"], self.declaration)
        await self.commit(checkpoint, snapshot, "dump-import")
        return len(snapshot.hosts)
