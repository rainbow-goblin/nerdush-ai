# Redis storage

Nerdush AI uses one Redis Stack service and separate logical databases configured
in `sources/config.yml`.

| Role | DB | Contents |
| --- | ---: | --- |
| Vector/search | 0 | RediSearch/HNSW indexes and searchable archive projections |
| Checkpoint | 0 | Graph checkpoints required beside searchable runtime data |
| Runtime | 1 | evidence, operations, cache and coordination records |
| Session | 2 | Telegram delivery, polling and approval/session records |
| Memory | 3 | canonical turns, segments, archive jobs and durable outbox |

All keys are scoped by the `nerdush` namespace. The base URL has no database
suffix; the five database numbers are explicit configuration fields and are
passed to separate Redis clients.

The driver is `redis[hiredis]==8.1.0`. RedisVL is not used. The application owns
its schemas, key names, index definitions and transaction boundaries directly.
Mutations that depend on a previously read value use optimistic Redis
transactions: watch the relevant keys, reread, create a transaction, queue the
writes, then execute. Conflicts retry up to `redis.transaction_attempts`.

Redis cannot atomically transact across logical databases. The canonical memory
write and its archive job therefore commit together in DB 3. A resumable worker
projects the archive into the DB 0 RediSearch index and marks the DB 3 job complete
only after publication succeeds. Reprocessing is idempotent.

The deployment enables AOF and uses `noeviction`; the Redis data directory remains
`/opt/redis-stack-data`.
