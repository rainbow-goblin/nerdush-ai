# OpenZFS inventory through Linux SSH

The `linux_proc` collector supports a read-only `zfs` operation for hosts that already
allow the fixed Linux SSH collector. It never accepts a shell command from the model.

## Selector

Pass a JSON object as the operation selector:

```json
{"view":"summary","pool":"tank"}
```

Available views:

- `summary` — `zfs`/`zpool` versions, capacity, allocation, health, fragmentation, dedup ratio, and `zpool status -P`.
- `datasets` — filesystem and volume capacity, logical use, snapshot use, and mountpoints.
- `properties` — curated per-dataset policy: compression, record size, atime, checksums, sync, dedup, cache policy, quotas/reservations, mount/canmount, and encryption state. Values include their ZFS source.
- `snapshots` — name, used/referenced bytes, and creation time.
- `performance` — `zpool iostat` plus ARC counters when available.

The optional `pool` is one exact pool name. `datasets`, `properties`, and `snapshots` accept bounded `offset` and `limit` fields. Paging for `properties` is by dataset, so one dataset is never split across pages.

## Safety and limits

Only fixed read-only commands are emitted. The collector does not call `zfs get all`, does not collect encryption key locations, and never changes a pool or dataset. A host without both `zfs` and `zpool` returns an explicit unavailable result instead of a failed SSH command.

All limits are explicit under `topology` in `config.yml`:

- `zfs_tool_dynamic_cache_ttl_seconds`
- `zfs_tool_stable_cache_ttl_seconds`
- `zfs_tool_max_dataset_records`
- `zfs_tool_max_snapshot_records`
- `zfs_tool_max_property_datasets`
