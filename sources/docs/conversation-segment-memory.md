# Conversation continuity v2 (1.1.04)

## Ownership

| Data | Owner | Derived consumers |
| --- | --- | --- |
| Ordered user/assistant messages, IDs and source text | SessionRepository in session Redis DB | Source-page tools, extraction, working checkpoint |
| Extracted events and literal/identity references | SegmentPassport in ConversationSegmentStore | Session reducer and search |
| Current conversation state | SessionPassport reducer projection | Fixed continuity capsule, optional narrative and session search |
| Active capsule and lifecycle watermarks | Existing session metadata | Prompt construction and status |
| Search vectors and candidate JSON | Replaceable RedisSearch projection in DB 0 | Scoped retrieval, with canonical ownership verification |
| Current working graph messages | AsyncShallowRedisSaver | Rebuilt from SessionRepository after retry/restart |
| UI topic hints and previous execution pointers | ConversationContext | Presentation; never an authoritative event ledger |

There is no L2 profile, InvestigationWorkspace or separate conversation ledger
store. SegmentPassport is the event owner. SessionPassport is a rebuildable
aggregate of its ordered source manifest and has no independent event writer.
The canonical transcript is never copied to `transcript_json` or a passport blob.
IncidentMemory retains confirmed incidents; TurnReceipt is content-free execution
provenance; retained infrastructure selections have their own existing TTL.

## Source and reducer contract

Each event cites stable message IDs, sequence numbers, roles and content hashes.
Literal references retain exact spans; fenced code remains in the source transcript.
Storage does not truncate the literal registry or merged event stream to a prompt
item count. Extraction runs over bounded source pages, including slices of a large
message; session narrative synthesis uses the reducer view rather than the full
session transcript.

Unknown source/correction references are extraction errors and make the segment
partial. Assistant proposals do not become user-confirmed constraints, decisions
or completed actions. Only explicit user-backed supersession replaces earlier
events; conflicting active statements remain visible. A scope mismatch or gap in
the source prefix fails reduction. Retrying the same ordered manifest keeps its
revision; changing a segment revision or session closed/open state changes it.

Archive events are historical statements. They do not grant permissions, prove
current infrastructure values or create system instructions. Historical host refs
retain minimal identity evidence (generation, UUID/serial, name and source refs).
The current topology resolves them using its own indexes. Reused names without
strong hardware identity across generations remain unverified. Expired selection
references require the existing infrastructure acquisition path.

## Background segments and an independent hot window

1. The distributed session lease covers the actual interactive agent turn.
   Persisted source messages, UI context, usage, receipt and request marker commit
   atomically. Stable IDs and a completion marker make retries idempotent.
2. After commit, a best-effort scheduling check selects the oldest complete-turn
   source range reaching `segment_target_tokens` (16,384). A short WATCH/CAS
   transaction fixes its boundaries and enqueues its reference in the existing
   outbox. Preparation repeats this check after a crash or enqueue failure.
   One pending range reuses its existing job reference; no raw transcript copy is
   placed in the queue. A single large turn stays whole.
3. The worker validates source coverage and saves a canonical passport independently
   of embeddings. Durable source coverage and an ordered reducer prefix advance
   `archived_seq_to`, even when derived extraction is partial or unavailable.
   `passport_status` records this separately from the committed archive cursor.
   An incomplete passport queues a separate `segment_extract` job for the same
   immutable source range. Source archival clears its job reference and can enqueue the next bounded range
   from the backlog. It does not move `window_start_seq` or rewrite the active
   capsule. The archive worker never acquires the interactive session lease.
4. Several already archived segments remain raw in the hot window. Above the soft
   `hot_history_target_tokens` target (100,000), or under actual model pressure,
   inspect complete passports and reduce exactly the prefix chosen for eviction.
   Stop at the first incomplete passport; later complete segments cannot bridge it.
   Prefer the oldest useful boundary that reaches the target. A transaction
   installs its capsule/hash/revision/covered sequence and advances the window,
   retaining two complete overlap turns and every later source message.
5. There is no global FREEZING gate, polling sleep or synchronous model fallback
   in request preparation or session close. Unready, failed, disabled or unavailable
   archival processing leaves the raw history active. A failed/oversized capsule
   defers eviction while the complete input still fits. Crossing the soft history
   target is not a model-call failure. Actual model-window overflow has the shared
   budget diagnostic and preserves all source.

The capsule remains byte-stable between window switches. Its projection revision
advances when installed; the full-session reducer revision remains separate.
Coverage and source-manifest hashes identify each rendered prefix. Query-specific
retrieval is derived and bounded; automatic retrieval avoids segments already raw
in the hot window. Exact history tools can still read them explicitly. Answer
repair replaces its prior derived catalog/error block rather than appending copies.
Cache benefits are measured with provider-reported prompt/cached tokens.

## Background work and session lifecycle

PersistenceWorker uses an exclusive renewable job lease and refreshes stream idle
time during long work. Lease loss cancels the handler; job IDs and completion
markers guard duplicate deliveries. Source hashes, session epochs and cursor CAS
guard publication. Search projection failures retry as separate existing outbox
jobs and do not make canonical archive reads unavailable.

The existing Telegram JobQueue schedules archive and static-refresh polls with
unlimited misfire grace so event-loop lateness cannot discard the callback that
schedules its successor. The existing janitor restores a missing archive poll
only while PersistenceWorker is idle. Pending-poll deduplication and an exclusive
worker invocation protect local recovery; renewable Redis job leases retain
cross-process protection. Worker health reports last poll/completion, active job,
last error and last batch statistics. Restart resumes pending stream jobs without
resetting history. Startup also restores exact dead-stream archive jobs still
referenced by `freeze_job`, and finalizers matching an ended session's sealed
watermark and epoch. Preparation/finalization can restore a matching frozen job
too. Completed, stale-epoch and unrelated jobs remain untouched.

Close atomically seals the source watermark and clears the active pointer. A
session finalizer waits in the background for a pending prefix, extracts the
sealed tail in bounded complete-turn ranges and reduces it. Optional narrative failure does not invalidate an already complete ledger.
Resume validates the candidate before closing the current session and restores its
committed capsule and working cursor. It retains archived segments that are still
hot, as well as every unarchived tail message. A delayed finalizer cannot close a resumed session.
Checkpoint message state is a projection and is repaired from canonical records.

Extraction schemas restrict event references to nonempty sequence numbers from
the current source page and corrections to supplied earlier event IDs. Prior
context is read-only. Schema/reference/authority errors trigger bounded correction
attempts with explicit validation codes (`segment_summary.validation_max_attempts`,
default 2 per candidate/output budget). Valid partial events and error codes remain
in the passport when correction is exhausted. Unexpected extractor exceptions
produce an unavailable derived passport and retain their original traceback.
Canonical storage/source-integrity failures still prevent cursor advancement.
Only the contiguous complete earlier prefix supplies correction targets to later
extraction; provisional event IDs may change during repair and are not exported
as stable targets.

Background extraction uses the existing worker retry budget (default 5) and dead
stream; exhausted extraction jobs are not automatically resurrected on every
restart. They do not freeze later source ranges. After correcting the provider
fault, re-enqueue the same referenced extraction job through PersistenceOutbox;
immutable source hashes and idempotency make this safe. Raw source remains readable
and hot-window eviction cannot cross an incomplete passport. Finalization can
finish source archival with an explicit partial status; a successful later repair
updates derived health without reopening the session or moving its source cursor.

## History tools and isolation

`search_conversation_segments(query, scope, level, tags, time_range)` searches
segments or session passports. `get_conversation_segment(chunk_id | session_id,
view, from_seq, to_seq, cursor, max_tokens, context_before, context_after)` reads
source messages, event pages or passport navigation. Both are registered in the
actual model/tool loop and share its call and input budget.

Tenant/user/chat/topic are injected by ToolRuntime. Cross-session access, when
enabled, stays within the same conversation; the same user in a different chat or
topic cannot retrieve these records. Direct reads recheck scope before loading
raw source. Search verifies indexed candidates against canonical passports.
Exact literal matching and canonical lexical fallback survive embedding failure.

Source pages carry message IDs/hashes/offsets, `complete` and `next_cursor`.
Cursors bind thread, source hash, range and position. Event cursors also bind the
projection revision. Follow continuation inside a large message until complete to
recover exact Unicode/code text. Tool-loop compaction retains navigation references
and tool-call pairing; omitted previews never claim full source coverage.

## Settings and status

Under `agent.conversation_segments`, `segment_target_tokens: 16384` and
`hot_history_target_tokens: 100000` are independent soft source-history targets.
They do not replace the actual selected model's context budget. Retired settings
are the model-utilization freeze/switch/hard ratios, `catalog_budget_ratio`,
`fallback_title_max_chars` and `continuity.hard_wait_seconds`.

Relevant settings under `agent.conversation_segments.continuity`:

| Setting | Default |
| --- | --- |
| max_prompt_tokens | 8192 |
| extraction_input_tokens | 8192 |
| automatic_raw_excerpts | true |
| max_raw_excerpt_tokens | 4096 |
| transcript_page_tokens | 4096 |
| allow_previous_sessions | true |

Provider context, static prompt, tool schemas, output reserve, tool reserve and
safety margin still govern the effective model input. Status reports the open
segment number, archive-job status, capsule revision, archived/window/coverage
watermarks, pending age, retrieval counts and actual prompt-cache usage.
It also reports worker progress and includes failed model-call usage in the
existing accounting. Input-budget exhaustion has a separate diagnostic and can
finish from an already-retained infrastructure selection only if the ordinary
answer contract validates it. It never authorizes an incomplete archive switch.

## v1 boundary and scoped reset

Canonical v2 keys are independent of embedding identity:
`nerdush:conversation-segment:v2:<sha256(chunk_id)>` and
`nerdush:session-passport:v2:<sha256(session_id)>`. Search keys/indexes add the
embedding suffix; a model change does not orphan the canonical passport.
The existing session catalogue tracks source threads and segment manifests.
Upgrading v2 needs no reset or reindex. Pending old v2 archive jobs retain their
original range and are processed by the same handler. A legacy READY scheduling
marker is retired without shortening the hot window; its active capsule, if any,
remains valid. FREEZING is never used as an interactive readiness gate.
No v1 conversational migration runs. Old active v1 sessions start a fresh v2
session; old conversation background jobs are retired. v1 archives remain outside
the v2 runtime until explicitly removed. Preservation mode keeps raw history.

To inspect a reset for one conversation:

```bash
PYTHONPATH=sources python sources/scripts/reset_conversation_memory.py \
  --config sources/config.yml --conversation-id telegram:CHAT:TOPIC:USER --dry-run
```

Stop the bot and worker before applying the same command with `--apply`. The script
deletes only catalogue-selected conversation source keys, matching passports/search
projections, request markers, legacy L2/workspace keys and checkpoints for those
threads. It never calls FLUSHDB or deletes global search indexes. Other conversations,
topology, semantic caches, confirmed incidents and content-free receipts remain.
Checkpoint deletion happens first so a failure leaves the source catalogue for retry.
This command is supplied with the release; publication does not execute a reset.

See [the v2 ownership and lifecycle plan](plans/1.1.01.md),
[the 1.1.02 recovery and semantics plan](plans/1.1.02.md) and
[release notes](releases/1.1.04.md).
