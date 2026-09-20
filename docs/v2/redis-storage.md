# V2 Redis Stack storage correction

V2 uses the existing Redis Stack instance. There is no SQLite runtime backend or
fallback. Production paths and the Redis volume stay unchanged. All new keys and
search indexes are under the explicit `nerdush:v2` namespace in database 0; no
FLUSHDB, FLUSHALL, destructive migration or V1 key conversion is performed.

## Stored domains

Redis holds canonical memory, exact archives, evidence, operation and model claims,
cache telemetry, Telegram inbox/cursor/outbox, LangGraph checkpoints and pending
writes, knowledge revisions, web retention, infrastructure snapshots and timings.
Only process locks, profiler output and the compiled NLP cache use local files.

The shared adapter uses native hashes and WATCH/MULTI/EXEC. Pure transactions can
retry an observed WATCH conflict. External tool/provider calls never run inside
that retry loop. Connection failure or a lost EXEC acknowledgement is surfaced;
it does not replay a potentially completed operation. Immutable identity, scope,
revision and lease checks remain at the owning domain boundary. A polling lease
has a TTL and fencing token; canonical state has no TTL. Redis access is trusted
application access, not a substitute for actor authorization.

Disk durability is controlled by the existing Redis AOF/appendfsync configuration.
A successful EXEC does not itself promise a power-loss-safe fsync. The deployment
retains AOF and noeviction; tests use their own isolated Redis instance. Redis
failure causes the operation to fail, never an implicit switch to local storage.

## Search and memory

RediSearch stores native TEXT/TAG and HNSW FLOAT32 vector fields. The configured
provider/space stays `fireworks/qwen3-embedding-8b`, 1024 dimensions, space
`qwen3-embedding-8b-1024`, revision `2`, through `fireworks_primary`. HNSW parameters
are M=16, EF_CONSTRUCTION=200, EF_RUNTIME=50, with 20 semantic candidates.

Document grants are applied before candidate selection; current heads and access
are rechecked before returning evidence. Canonical publication and native search
hashes share one transaction. Versioned indexes prevent mixing embedding spaces.
Deterministic ranking still reads the authorized corpus; scalability is not claimed.

Archive jobs index raw transcript chunks and retain the complete immutable archive.
The archive worker renews its fenced lease during slow embedding batches.
Automatic recall selects up to three archives in the current authorized session and
updates dynamic references without rewriting the frozen prompt directory. Metadata
passports are not LLM summaries. This change does not auto-import V1 history or
promise cross-session recall. An explicit offline export can be imported with
`scripts/import_v1_history.py --config /opt/nerdush/operator/application.json ...`;
it writes V2 records and does not scan V1 Redis namespaces.

## Deployment and validation

See [in-place-upgrade.md](in-place-upgrade.md). The old `98098e3` image must be rebuilt.
The separate `deploy/v2/docker-compose.yml.j2` retains Ansible paths, environment
credentials, mounts, Redis data and optional Ollama. Operator identity/inventory
must be populated with actual existing values; examples are not a ready live config.

Tests require an explicit isolated `NERDUSH_TEST_REDIS_URL` with RediSearch enabled.
They use random namespaces, exercise restart/reopen, contention, lost commit
acknowledgement, ACL/provenance, HNSW and automatic archive recall. They make no
paid model calls. Software tests do not establish production startup, provider
availability, old-history migration or a completed live cutover.
