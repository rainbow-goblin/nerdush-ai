# Native-resident topology2 design and migration

Status: resident Static and TTL Live tables implemented for 1.0.48, 2026-10-05.
The transition still retains the Python topology2 graph as the collector output and
identity compatibility surface. Redis retains its present session/cache role.

## Evidence and diagnosis

Before 1.0.48, `SqlExecution` created a new unnamed `:memory:` database per plan.
`prepare()` walks the entire graph, builds refs and field states, and validates
statements by materializing their relations. `convert()` recursively converts all
fields of each needed record; selecting a host name still materializes its nested
hardware/network/storage/service branches. `table()` serializes these rows to JSON
and `from_json_strict()` parses them into a new DuckDB table. `close()` discards the
loaded database. DuckDB could not optimize the Python work that occurred before SQL
execution. Native SQL itself is already fast.

The uploaded 2026-10-05 command log records 3992 live service owners, 20 sequential
200-identity reads, 20.47 s collection, 4.61 s preparation and 28.16 s total SQL
plan execution. The actual final SQL SELECT took 7 ms. The 1.0.48 fixed command
filters directly at Checkmk; arbitrary model queries still need a general change.

An isolated local experiment reconstructed typed hosts/interfaces from the uploaded
2026-10-04 archive. It retained each already-materialized connection and compared
its preparation with 20 repeated SELECTs. It did not call a model or a Live source,
and did not implement a new repository. Collector runs were not reconstructed,
so this experiment establishes timing/row equivalence, not provenance equivalence.

| Query | Rows | Existing preparation | Warm SQL median | Warm SQL maximum |
|---|---:|---:|---:|---:|
| Host names/monitoring endpoints | 78 | 837.36 ms | 0.864 ms | 2.987 ms |
| Hosts with distinct ordered inventoried addresses | 78 | 718.877 ms | 3.740 ms | 4.247 ms |
| Interface counts by inventory oper_status | 5 groups / 1182 inputs | 308.241 ms | 0.517 ms | 0.657 ms |

The implemented bounded-batch loader builds all declared native Static relations for
the same archive in 3487.782 ms once per generation and reports 129,189,888 bytes of
DuckDB-managed memory. Twenty isolated cursor executions then measured:

| Query | Rows | Resident SQL median | Resident SQL maximum |
|---|---:|---:|---:|
| Host names/monitoring endpoints | 78 | 1.081 ms | 2.152 ms |
| Hosts with distinct ordered inventoried addresses | 78 | 3.818 ms | 6.259 ms |
| Interface counts by inventory oper_status | 5 groups / 1182 inputs | 0.526 ms | 1.243 ms |

These are local measurements, not production latency guarantees. Live transport,
LLM calls, rendering and Telegram delivery remain separate costs. The newer host-list
log took 36.35 s overall with four model calls and two tool calls: native SQL storage
alone cannot make the complete conversation a millisecond operation.

## Target storage

Use one in-memory DuckDB owner connection per published generation. Keep the owner
alive and create independent cursor/connection handles from it for requests. An
unrelated unnamed `:memory:` connection would create a different database; the
implementation never opens one per question.
Maintain request deadlines and restrict model-visible execution to read-only SQL.

Store facts in native typed tables, principally one row per entity with stable
identity and ownership keys. Keep genuinely cohesive nested values as typed STRUCT,
LIST or MAP. Avoid storing the entire graph in one JSON cell or repeatedly embedding
all child branches in every parent row. Collections requiring joins, filtering or
coverage should have child relations. Their nested result shape can be produced by
SQL views/aggregations when needed. The model sees the catalogue and useful views,
not the storage loader.

| Relation family | Purpose |
|---|---|
| Hosts and monitoring objects | Inventory identity, source locator, role, endpoint |
| Interfaces, addresses, physical ports, links | Network entities and relationships |
| CPU, DIMMs, disks, filesystems, ZFS objects, other declared components | Typed facts with host/parent ownership |
| Service inventory and source locators | Known Checkmk identities and command bindings |
| Identity references | Names, aliases, IPs, MACs, serials mapped to stable host keys |
| Collection runs and field/branch states | Source, observation/attempt times, failures, explicit absence/applicability |
| Generation metadata | Collection state, counts and publication identity |

Names above describe logical families; do not invent a second fixed schema beside
`schema.yml`/`queries.yml`. Generate typed table definitions and bindings from the
existing declaration. Preserve Decimal values and declared units without rounding
storage. Keep the field-state/provenance relations first-class and queryable. NULL
alone must never replace absent/not_collected/failed/not_applicable. UNKNOWN is a
value/status distinction as well as a source-availability concern.

Update by staging a complete new generation, validate it and atomically publish its
repository handle. Existing queries finish on their pinned generation; close old
connections after their users finish. During staging two generations may coexist
briefly. They are not two independent stores that must be synchronized forever.
If collection fails, retain the previously published generation and surface the
failure; do not publish a falsely healthy empty inventory.

## TTL Live generation

Native static tables do not collect current observations by themselves. JobQueue
refreshes the shared generation before its configurable TTL expires:

1. The source reader fetches all declared owner observations in a small number of
   real table requests. Service identities sharing hosts are widened to host-scoped
   reads and matched back to exact owners locally.
2. Normalize observations, states, source times and provenance once.
3. Replace `_live` tables in one DuckDB transaction. Readers already in transactions
   finish on the previous generation.
4. SQL selects requested owners from the retained tables and reports observation age,
   TTL and the last refresh failure. Foreground questions never wait for a running refresh.
5. A failed refresh retains the previous successful tables. Initial failure remains
   explicit failed/not-collected coverage rather than an empty healthy result.

For a fleet service question, a single `GET services` with needed columns is normally
cheaper than many large OR expressions of individual host/service pairs. Where
possible use source-side scope/status filters. For targeted component metrics,
retain command/item bindings and read only the necessary source rows/columns. Bulk
source rows can be mapped to typed component observation records before insertion.

Do not implement network scalar UDFs called for each SQL row. Do not add a general
SQL-to-LQL expression engine merely to optimize a few predicates. Start with bulk
source table reads and declared source capabilities; add proven-equivalent simple
pushdown only when it materially helps. Arbitrary joins and aggregates stay in
DuckDB. A source-filtered problem set does not establish whole-fleet observation
coverage: record the fetched scope, success and errors separately; use an additional
bulk read/Stats query when full-scope totals or unknown counts require it. A failed
or disabled read cannot be interpreted as an empty healthy result.

## Collector changes: recommended scope

Retain the socat transport, named source queries, inventory parser, identity rules,
normalization, applicability and component matching. Change the collector output
contract to typed batches of facts, ownership/relationship records, runs and states.
One native loader owns table writes and transactions. Do not put ad-hoc INSERTs
inside every extractor or create a second schema-maintenance layer.

The fast first milestone can accept temporary typed records from the present
collector and load DuckDB once. This immediately removes repeat preparation without
changing source interpretation. Then convert collector families to typed batches
and remove the staging Python graph once all consumers have moved. A temporary graph
and new database may coexist during migration/testing; the final runtime owns one
native store. Full collector rewrites should be justified by specific remaining
collection inefficiencies, not by the choice of database.

## Migration and acceptance

1. Build generation-scoped native tables plus collection/state/provenance relations;
   compare them with the current builder on the archived evidence.
2. Change GraphQueryService to run SELECTs against that generation and retained TTL
   Live tables. Remove per-request index/recursive conversion/JSON/table creation.
3. Move identity resolution, E0 identity bindings, deterministic topology2 actions,
   dumps and diagnostics to SQL-backed repository methods. Update `/graph2_dump` to
   export native data while retaining documented collection metadata. Audit the
   operator Live probe and object-property APIs before retiring them.
4. Adapt collectors to typed batches and remove the permanently retained Python graph.
5. Align the tool catalogue/prompt with the final schema. Keep SQL conclusions at the
   requested entity grain; pre-aggregate children instead of multiplying parent rows.

Gate the migration on matching identities, ownership relationships, quantities,
units, all collection-state distinctions, evidence timestamps and partial failures.
Exercise concurrent Live queries for isolation and generation replacement while a
reader is active. Test full-scope uncertainty summaries independently of source-side
filters. Benchmark preparation, SELECT, source reads/bytes, model and delivery times
separately; report rows returned versus owners asked for. Use EXPLAIN ANALYZE for SQL
bottlenecks. Add ART indexes only after selective lookup measurements justify them;
they will not remove ingestion/transport costs or accelerate arbitrary aggregates.

## Alternatives and documentation

- Native DuckDB RAM tables fit a small inventory queried repeatedly with joins and
  aggregates. A persistent `.duckdb` file is optional for recovery/export, not a
  prerequisite for RAM queries. No new external database service is needed.
- Arrow is a useful ingestion interface if measured Python-to-DuckDB loading becomes
  expensive. It does not eliminate conversion of arbitrary Python dataclasses into
  typed columnar buffers; it is not required for this migration.
- A custom C/C++ scanner could read graph data with pushdown, but adds an extension,
  native build/deployment and optimizer integration while preserving the Python
  object design the operator no longer needs.
- Redis is not a native DuckDB storage backend. The community Redis extension exposes
  Redis client operations/table functions, not native DuckDB table storage. Keeping
  inventory in Redis then loading it for each question repeats the current cost.

Primary documentation:
- [Python connections, named in-memory instances and lifetime](https://duckdb.org/docs/current/clients/python/dbapi)
- [DuckDB storage format](https://duckdb.org/docs/current/internals/storage)
- [Typed nested STRUCT values](https://duckdb.org/docs/current/sql/data_types/struct)
- [Indexes and workload limits](https://duckdb.org/docs/current/guides/performance/indexing)
- [Query profiling](https://duckdb.org/docs/current/dev/profiling)
- [Livestatus columns, filtering and aggregates](https://docs.checkmk.com/latest/en/livestatus.html)
- [Redis community extension capabilities](https://duckdb.org/community_extensions/extensions/redis)
