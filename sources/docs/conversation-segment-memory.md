# Conversation continuity v2 (1.1.02)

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

## Freeze, publish and switch

1. The distributed session lease covers the actual agent turn. Persisted source
   messages, UI context, usage, receipt, request marker and outbox jobs commit in
   one transaction. Stable IDs and a completion marker make retries idempotent.
2. At the freeze ratio, WATCH/CAS captures the unarchived range and queues its
   reference in the same transaction. `archived_seq_to` and `window_start_seq`
   remain unchanged. New turns continue into the canonical transcript.
3. The worker extracts and saves the passport independently of embeddings, then
   CAS-advances the archive cursor. Partial extraction stays retryable and cannot
   authorize a working-window switch. A complete reducer projection publishes a
   pending capsule/hash/revision and transitions FREEZING → READY.
4. At the switch ratio, one transaction installs the fixed capsule and moves the
   working start to the frozen watermark minus complete-turn overlap. Every
   post-freeze source message remains. The thread ID does not change.
5. The capsule's bytes remain fixed within the active segment. Query-specific
   retrieval is separate, marked derived data and bounded. If a complete capsule
   and retained working history cannot fit, the request fails explicitly and keeps
   the source history. Critical state exceeding its own capsule budget also fails.

The hard ratio permits a short wait for extraction; it never silently drops source
history. The behavioral prefix remains stable. Cache benefits are validated using
provider-reported prompt/cached tokens, not promised for every request.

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
resetting history; dead-stream jobs need the explicit recovery described below.

Close atomically seals the source watermark and clears the active pointer. A
session finalizer waits for a frozen prefix, extracts the sealed tail and reduces
it. Optional narrative failure does not invalidate an already complete ledger.
Resume validates the candidate before closing the current session, rehydrates the
latest complete projection, retains every source message after that projection
and restores the working window. A delayed finalizer cannot close a resumed session.
Checkpoint message state is a projection and is repaired from canonical records.

Exhausted retries go to the existing outbox dead stream. After correcting the
provider/index fault, re-enqueue the same referenced job through PersistenceOutbox;
immutable source hashes and idempotency make this safe. Raw source remains readable
while extraction is incomplete. The archive is not implicitly marked resolved.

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

The shipped freeze/switch/hard ratios are `0.65 / 0.80 / 0.95`. Relevant settings
under `agent.conversation_segments.continuity`:

| Setting | Default |
| --- | --- |
| max_prompt_tokens | 8192 |
| extraction_input_tokens | 8192 |
| automatic_raw_excerpts | true |
| max_raw_excerpt_tokens | 4096 |
| transcript_page_tokens | 4096 |
| allow_previous_sessions | true |
| hard_wait_seconds | 2 |

Provider context, static prompt, tool schemas, output reserve, tool reserve and
safety margin still govern the effective model input. Status reports segment
state/number, active revision, archived/window/freeze/switch watermarks, extraction
lag, retrieval counts and existing actual prompt-cache usage.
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
[release notes](releases/1.1.02.md).
