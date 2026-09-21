# Nerdush AI V2 architecture

Nerdush AI V2 is the only executable application on `main`. Its Python package is
`sources/nerdush`; the V1 implementation is available from the `v1-legacy` branch.

The runtime has explicit boundaries for Telegram transport, request understanding,
planning, evidence acquisition, execution engines, answer composition, canonical
memory, knowledge retrieval and infrastructure adapters. Pydantic contracts cross
these boundaries, and `architecture/v2-boundaries.json` is checked in CI to prevent
forbidden imports.

`sources/config.yml` is read once during process construction. The loader rejects
duplicate, missing and unknown fields and builds the typed policies used by every
runtime subsystem. The process does not merge per-feature JSON files or silently
fill operator settings with Python defaults.

The operator-owned NLP source tree is `resources/nlp`: language-neutral action
definitions, the tool catalogue, and separate reviewed datasets for all five
languages. `config.yml` names every source, model and compiled path. The compiled
catalogue is derived startup data under `/opt/nerdush/nlp`; it is not another
maintained source of truth.

Language detection runs before Telegram admission is persisted. Cyrillic and
Hebrew retain the V1 script gates; the other configured languages use the same
seeded `langdetect` ranking and confidence floor. The detected language and
confidence are carried into the canonical turn input.

Runtime diagnostics are configured only under `logging` in `config.yml`.
Component levels cover Telegram, lifecycle phases, NLP/understanding, execution,
LLM/cache and delivery. Stage timings, model usage and exact exception types are
available without writing user text or model request/response bodies to logs.

Redis is accessed through `redis-py` with Hiredis. Each logical store receives an
explicit client for its configured database. Optimistic mutations use
`WATCH`/`MULTI`/`EXEC`; exhausted conflicts fail instead of silently overwriting a
concurrent update. RediSearch is used only for searchable vector/checkpoint data
in DB 0. Canonical memory is written in DB 3 and projected to the DB 0 search index
through the durable, resumable archive outbox.

The container keeps the previous bootstrap and Supervisor process model. The
whole `/opt/nerdush` tree is mounted into the container, and `PYTHONPATH` points at
`/opt/nerdush/bot/code/sources`. Application code is intentionally absent from the
image so a source-only update does not require a build.

## Component ownership

The machine-readable policy is authoritative; this table is its readable counterpart.

| Component | Owner | Allowed direct component dependencies |
| --- | --- | --- |
| `contracts/` | Provider-neutral, versioned values and ports shared across V2 phases. | None |
| `observability/` | Structured diagnostics and traces; never routing or execution authority. | `contracts`, `storage` |
| `nlp/` | Stanza UD analysis, compiled grammar matching and linguistic catalog preparation. | `contracts`, `observability` |
| `planning/` | Pure deterministic compilation of intent plus catalog and policy snapshots into a turn plan. | `contracts` |
| `evidence/` | Raw evidence references, typed projections, provenance and target-by-requirement coverage. | `contracts`, `observability`, `storage` |
| `models/` | Provider adapters, structured model calls, usage accounting, candidate budgets and failover. | `contracts`, `observability`, `storage` |
| `memory/` | Canonical L1 turns, frozen L2 snapshots, L3 archives, rollover and durable turn persistence. | `contracts`, `observability`, `storage` |
| `knowledge/` | Optional scoped RAG sources, retrieval, ranking and knowledge provenance. | `contracts`, `observability`, `storage` |
| `tools/` | Generic tool execution, permissions, execution policy and typed result envelopes. | `contracts`, `evidence`, `observability`, `storage` |
| `actions/` | Action DSL validation and execution, deterministic reducers and renderer invocation. | `contracts`, `tools`, `evidence`, `observability` |
| `context/` | Plan-driven acquisition, internal fan-out, deduplication and context bundle assembly. | `contracts`, `tools`, `evidence`, `memory`, `knowledge`, `observability` |
| `prompting/` | Single prompt assembler, stable prefix representation, dynamic suffix and packing. | `contracts`, `observability` |
| `capabilities/` | Explicit domain contributions: descriptors, adapters, data paths, datasets, actions and renderers. | `contracts`, `evidence`, `nlp`, `observability`, `storage` |
| `engines/` | Plan-constrained conversation, action, query, investigation and consultation execution strategies. | `contracts`, `actions`, `context`, `tools`, `models`, `prompting`, `evidence`, `observability` |
| `turn/` | The sole turn lifecycle: intake, understanding, planning, execution, composition, validation and commit. | `contracts`, `nlp`, `planning`, `engines`, `memory`, `prompting`, `models`, `evidence`, `observability`, `storage` |
| `transport/` | Channel authorization, normalized intake and outbound delivery with independent delivery state. | `contracts`, `turn`, `observability`, `storage` |
| `compatibility/` | Explicit persisted-format conversion only; no legacy runtime or parallel orchestration. | `contracts` |
| `app/` | Composition root, configuration, readiness, explicit registration and process startup/shutdown. | `contracts`, `observability`, `nlp`, `planning`, `evidence`, `models`, `memory`, `knowledge`, `tools`, `actions`, `context`, `prompting`, `capabilities`, `engines`, `turn`, `transport`, `compatibility`, `storage` |
| `storage/` | Redis transactions and versioned RediSearch indexes. No routing or provider calls. | `contracts` |
