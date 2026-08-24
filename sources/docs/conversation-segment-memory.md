# Segmented conversation memory (0.7.28)

## Ownership boundaries

- `AsyncShallowRedisSaver` stores only the latest LangGraph working state for an
  active session. The Telegram session `thread_id` remains stable across rollovers.
- `SessionRepository` remains the append-only raw user/assistant audit trail and
  Telegram session catalog.
- `ConversationSegmentStore` owns immutable segment passports, bounded inline raw
  transcript ranges (or a safe SessionRepository range reference), HNSW embeddings,
  exact filters, and hybrid retrieval.
- Segmented memory is the only conversation compression and retrieval path.
- Conversation segments are derived context, never confirmed incident memory.

## Redis migration

The segment migration is additive. Startup creates an HNSW HASH index named
`idx:nerdush:conversation-segments:v1:<embedding-suffix>` over keys with prefix
`nerdush:conversation-segment:v1:<embedding-suffix>:`. Existing session, incident,
tool-experience and vector indexes are not dropped or rebuilt. Historical
Capsule keys are left untouched as unreachable legacy data.

Segment keys are derived from `sha256(chunk_id)`; `chunk_id` itself remains the
stable public identity `<session_id>:<zero-padded chunk number>`. An upsert with
the same content hash is a retry. A different hash for the same chunk is rejected.

The index uses HNSW only. `hnsw_m` and `hnsw_ef_construction` are configurable.
Benchmark candidate count/latency against production-like session distributions
before changing those parameters.

## Crash order

1. Read the unarchived raw message range.
2. Build the deterministic chunk id and content hash.
3. Summarize once; on failure store a deterministic non-authoritative fallback.
4. Store the raw transcript and passport; embedding failure does not block this.
5. CAS `archived_seq_to` and `next_chunk_no` in session metadata.
6. Replace checkpoint messages with complete-turn overlap and checkpoint the node.

A lifecycle lock serializes rollover, `/end`, inactivity closure, and janitor
operations. Ending the session additionally CAS-checks the active pointer.

## Retention state in this release

`session_lifecycle.retention_cleanup_enabled: false` is preservation mode. The
janitor closes inactive sessions but does not delete old conversations; it removes
legacy TTLs with `PERSIST`. Segment archive records have no TTL. A later release
must add explicit tenant/user deletion and retention workflows before enabling
cleanup.

## Retrieval security

Both retrieval tools receive tenant/user/session identity from `ToolRuntime`.
The model cannot provide a user id. Every RedisSearch query includes tenant and
user filters, and `get_conversation_segment` rechecks ownership after loading.
Automatic retrieval remains current-session-only. Previous-session retrieval is
available only through the explicit tool scope and still enforces tenant/user
filters injected by runtime.
