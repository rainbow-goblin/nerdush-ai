# Nerdush AI V2 — durable L1/L2/L3 memory and cache continuity

Status: Stage 10 component implementation on `v2-rebuild`. This is not a running
V2 bot or a deployment. Paths below are repository-relative.

## 1. Ownership and construction

| Location | Responsibility |
|---|---|
| `src/nerdush/contracts/memory_runtime.py` | Memory policy, commit metadata, canonical record, dynamic state, frozen directory, exact archive, passport, candidate budget and outbox job. |
| `src/nerdush/contracts/cache.py` | Logical-prefix observations and provider-reported token aggregates. |
| `src/nerdush/memory/store.py` | Redis transactions, immutable artifacts, canonical commits, rollover/close, outbox leases and delivery state. |
| `src/nerdush/memory/service.py` | Asynchronous `MemoryPort`, audit/reference checks, scoped reads, explicit maintenance and recovery APIs. |
| `src/nerdush/app/memory.py` | Explicit storage construction and memory/evidence artifact namespace dispatch. |
| `src/nerdush/models/cache.py` | Durable cache telemetry in the model operation journal. |
| `src/nerdush/models/answer.py` | Registers each provider dispatch and records returned usage; completed replay creates no new sample. |
| `src/nerdush/turn/graph.py` | Loads canonical memory, supplies the persisted follow-up parent, carries validation audit and commits accepted outcomes. |
| `src/nerdush/turn/checks.py`, `src/nerdush/planning/compiler.py`, `src/nerdush/turn/understanding.py` | Verify canonical parent identity even when rollover has zero overlap. |
| `src/nerdush/prompting/assembler.py` | Existing single A/B/C/D/E/F assembler; no second prompt builder was introduced. |
| `config/v2/memory.json` | Rollover utilization 0.8, overlap 2 complete pairs, outbox lease 60 s. |

`prepare_memory(storage=redis_backend, artifacts=existing_store, policy=policy)`
returns `MemoryServices(memory, artifacts)`. Pass `memory` to the graph and the
combined `artifacts` reader to answer composition/validation and other consumers
of memory references. Artifact ownership is selected by the `memory:` namespace;
a failed read never falls back to another scope or owner. New evidence writes
continue to use the existing evidence store.

Construction requires an explicit Redis backend; it starts no background loop
and makes no Telegram request. Root package import remains inert. Atomic Redis
transactions retain immutable records, deduplication, sequence and ownership checks.
Durability follows the operator's Redis AOF configuration; see [redis-storage.md](redis-storage.md).

## 2. What each memory level contains

| Level | Stored content | Model placement |
|---|---|---|
| L1 | Exact accepted user/assistant pairs in the current segment, with sequence, outcome digest and retained attachment references. | D, using exact user/assistant text. |
| L2 stable | Frozen `MemoryCatalog` directory of closed archives known at segment open. Entries identify full archive, sequence range, count and completed passport reference where available. | C, canonical JSON, unchanged until rollover. |
| L2 dynamic | `MemoryDynamics`: global next sequence, last committed `IntentResolution`, session-closed status. | F; never an instruction/permission source. |
| L3 | Immutable full `ConversationArchive` per closed segment and a separate complete session archive at close. Canonical commit records also retain exact input, outcome, intent, audit and receipt. | Authorized recalled raw archives go to F. |

A passport in this checkpoint is **exact directory metadata**, not an LLM summary:
archive identity, kind, turn IDs, sequence range and full transcript digest. No
semantic dossier, inferred fact or summary model is added. Archive jobs publish
searchable chunks of the complete raw archive using the configured embedding space,
then complete the typed metadata passport. Automatic recall selects at most three
archives within the current authorized session. It updates dynamic references in F;
it never rewrites the frozen directory in C or the canonical raw archive.
A failed embedding/index request leaves the archive job retryable. This does not
import V1 history or claim to restore V1 summary passports. See [knowledge.md](knowledge.md).

Segment archives retain the complete active window, including overlap. Session
archives are built directly from canonical commit rows, ordered by global sequence,
not by concatenating overlapping segment archives or chaining summaries. Every
canonical pair therefore appears exactly once in the session archive.

## 3. Exact accepted-turn transaction

1. The application explicitly opens a session (`open(scope)`) before creating its
   first input. `load(scope)` is read-only and rejects an unknown session. Scope
   includes tenant, thread and session; no cross-session read is implicit.
2. The transport prepares an input with the exact memory fingerprint. The graph
   reloads it at intake and rejects a changed snapshot, closed session or already
   visible current turn.
3. For a typed Stage 10 snapshot, the graph supplies the stored `last_intent` to
   understanding. A different caller-supplied `prior_intent` is rejected. Existing
   parent target revalidation against the current entity catalog still applies.
4. Understanding, planning, execution, composition and validation use that immutable
   intake snapshot. No rollover occurs in the middle of a planned/executing turn.
5. Common validation retains its audit. `TurnState` v2 carries its scoped reference
   through the checkpoint. `persist_turn` passes `TurnCommit` plus `CommitContext`
   (canonical intent and validation audit) to memory.
6. Memory verifies intent/input identity, reads the retained audit and compares
   its verdict to the exact accepted outcome. It checks retained answer/evidence
   references before entering the Redis transaction. It does not claim that hashes
   prove semantic truth; semantic validation remains the validator's responsibility.
7. In one `BEGIN IMMEDIATE` transaction, memory checks the expected snapshot,
   request-key and turn-ID uniqueness, appends the exact pair, advances sequence,
   saves the canonical record, updates dynamic state and inserts a pending
   delivery outbox job. The receipt includes that job ID.
8. A failure before transaction commit rolls all those changes back. Returning a
   receipt means canonical persistence succeeded; it does not mean delivery did.

The accepted assistant answer is never reconstructed from a model transcript.
Repair drafts, raw tool messages, model attempts, live evidence and prompt suffix
are not appended to D. Accepted honest failure/clarification answers may be stored;
rejected or unvalidated drafts cannot be represented as a committed outcome.
The original attachments remain retained references, not automatically delivered
files. Actual attachment transmission belongs to transport.

The next input uses the updated fingerprint. Its D is the previous D plus exactly
`(User-N, Answer-N)`; its E is `User-(N+1)`. F is rebuilt. Existing D pairs and C are
not rewritten. Sequence numbers are global within one scoped session, including
a rollover configured with zero overlap.

## 4. Idempotency, conflicts and recovery

- Same scoped request key + identical commit/context returns the original receipt,
  even after restart, later turns or session close. It does not append or enqueue
  again and does not require the obsolete intake fingerprint to be current.
- Same key with different commit or metadata fails. A reused turn ID under another
  request key also fails. There is no last-writer-wins transcript overwrite.
- Different turns racing against the same snapshot yield one commit and one
  explicit snapshot conflict. The loser has no partial canonical/outbox write.
- `committed(scope, request_key)` exposes the full canonical record for a future
  transport to check **before rerouting or re-executing** a redelivered request.
- Cancellation or timeout while a threaded local transaction runs may lose the
  acknowledgement. Inspect/replay the identical commit; do not infer rollback
  from the caller's timeout and do not repeat acquisition/actions.
- Local canonical persistence is durable. The currently supplied LangGraph
  checkpointer is still explicitly ephemeral. Stage 12 adds durable exclusive
  transport admission and receipt recovery; these are not supplied by this memory transaction.
  In particular, rejecting a stale commit cannot undo actions already executed
  by two independently admitted turns. Existing tool/model operation journals
  remain required. See [transport.md](transport.md) for admission and unknown-run barriers.

Session policy fingerprint is pinned when the session opens. Reopening with a
changed policy fails explicitly; it does not reinterpret an active segment.
There is no automatic persisted-format or policy migration in this checkpoint.

## 5. Candidate-aware rollover

`SegmentBudget` identifies the scope, exact snapshot, provider, model, measured
input tokens and that candidate's input allowance after output reservation. Counts
must come from the actual provider representation or a documented conservative
counter. Include stable blocks, working history, current user message, response
schema and the reserved dynamic suffix. Character-count heuristics and a universal
history-length cap are not implemented.

`prepare_segment(budget, operation_key=...)` returns the same snapshot below the
configured utilization threshold. At or above the threshold it performs a rollover.
The application must call this **before binding/accepting the new TurnInput** and
must recount the new candidate request after rollover. Stage 12/13 wiring must
provide that admission-time measurement. This is not an implicit rollover during
composition, nor a guarantee that every oversized current request can be made to fit.
Final composition still performs its own complete per-candidate preflight.

One rollover transaction:

1. Checks snapshot and idempotent operation binding.
2. Writes the entire old active window as an immutable L3 archive.
3. Enqueues a local archive-passport job.
4. Opens a new segment and freezes a new C directory from the archive index as it
   exists in that transaction.
5. Carries the last configured number of whole pairs into D, preserves global
   sequence/last intent, and clears request-local recalled archives.

There must be a newly committed turn since the preceding segment opened. This
prevents an endless rollover loop when overlap or a single huge request still
cannot fit. Zero overlap is supported; follow-up identity remains in dynamic
canonical state and is verified by understanding, planning and graph guards.
No canonical pair or original source artifact is deleted to satisfy a model budget.

`rollover` and `close` have durable operation keys; retries return the recorded
snapshot, while conflicting bindings fail. Empty-session close marks the session
closed without inventing an empty archive. Reopening the same scope returns its
closed state; starting a new session requires a new session identity.

## 6. Archive completion and recall

`run_archive_job(scope)` performs one job. The application owns scheduling and
backpressure; no hidden worker starts on import. Claims have unique fencing tokens
and leases. Expired archive claims can be retried because this job only derives
idempotent local metadata. A stale worker cannot finish a newer claim. Result
artifact, archive-index update and job completion share one transaction.

Completing a passport updates the archive index only. **It changes neither the
active C artifact nor the active snapshot fingerprint.** A later segment's C can
include the newly available passport. Failed work leaves the exact raw archive
available and does not block new canonical commits.

`recall(scope, expected=snapshot_digest, references=(...))` explicitly selects full
raw archives into `retrieved_segments`, replacing the previous selection. It checks
scope, integrity, archive type and duplicate references. The CAS occurs before
intake; callers must bind the returned snapshot. Recall changes F inputs, not C/D,
and is cleared after the accepted turn. No semantic relevance decision, cross-scope
lookup, arbitrary truncation or automatic retrieval occurs here. Large artifacts
also support checked paginated reads; full raw content remains stored.

## 7. Delivery state is independent

Every accepted turn has a pending delivery job carrying its receipt and original
channel/destination. `claim_job(scope, 'delivery')` provides exclusive local claim
metadata. Stage 10 itself sends no message. Stage 12 consumes these jobs in canonical
sequence, withholding later answers behind unconfirmed earlier deliveries.

`save_delivery` uses optimistic state comparison and validates exact committed
turn, destination, planned part IDs/content digests and acknowledgement semantics.
Acknowledged parts cannot be rewritten; attempt counts cannot decrease. Pending,
failed, unknown and sent remain distinct. A confirmed complete send marks the job
done; a confirmed failure can be explicitly requeued with `retry_delivery`.

A delivery timeout or expired delivery lease becomes **unknown**, never an
automatic resend. Unknown parts must be reconciled to sent or confirmed failed
without increasing their attempt count. Only confirmed failure permits another
queued attempt. An acknowledged part in a partial delivery remains immutable.
Stage 12 adds `advance_delivery`: fenced CAS transitions write unknown before each
send, renew its lease and persist the result against that same attempt. Confirmed
failure requeue also permits untouched pending parts, without resending sent parts.
History, commit receipt and archive state do not change with delivery status.
These rules are durable state mechanics, not proof of exactly-once remote delivery.

## 8. Cache continuity and measurement

The Stage 9 assembler remains the sole A/B/C/D/E/F builder. Memory supplies frozen
C, canonical D and dynamic F. A/B are controlled by the existing prompt/model
policy. C/D stability is covered by real graph/engine/Broker/storage/composer tests.

Each model dispatch now journals a `CacheObservation` with scope, operation and
attempt, provider/model/system/tool/segment/snapshot lineage, complete prompt
fingerprint, logical A–D fingerprint and hashed prefix components. The latter record
A, ordered B, C and each exact D message. No raw prompt is copied into telemetry.
The common-component count is a structural diagnostic compared with the preceding
observed dispatch in that scope. It is not a token count or a provider cache hit.
Changed lineage resets that comparison. E/F changes do not enter the A–D digest;
D append extends the previous message prefix rather than requiring the entire
A–D fingerprint to stay identical.

Provider-returned `ModelUsage` is stored separately. Reports count only samples
with both reported input and cached-input tokens when calculating cached fraction;
missing measurements remain unknown, not zero. An unknown/cancelled dispatch remains
visible. Replaying a completed model operation does not create another sample or
charge its tokens twice in aggregate telemetry. Different scopes are isolated.

No live provider was connected in this stage. Controlled adapters verify counting,
lineage, failover boundaries and replay behavior. Exact provider message serialization,
cache lifetime, provider-specific wire placement of tools/schema and real hit rates
remain live integration measurements. No 100% cache promise is made.

## 9. Contract/version impact and acceptance

Ten additive wire roots are introduced. `TurnState` changes explicitly from v1 to
v2 because the accepted validation audit must survive a checkpoint and canonical
commit. The 60 other existing root schemas retain their exact fingerprints.
There is no silent reader for old ephemeral graph checkpoints. `MemoryPort.commit`
now requires typed `CommitContext`; test doubles were adapted to the same call.

The regression suite exercises duplicate/concurrent commits, optimistic conflicts,
transaction rollback, lost commit acknowledgement, restart, scope boundaries,
audit/reference mismatch, frozen C during async completion, complete overlapping
segment/session archives, zero-overlap follow-up through the actual Understanding
service and graph, explicit recall, lease fencing, unknown delivery and cache usage.
External source/model adapters remain controlled. Real Stanza is checked by the
unchanged mandatory remote workflow. No NLP dataset, latency gate, evidence rule,
profile selection or collection budget was relaxed.

Stage 11 now implements knowledge RAG without replacing this memory owner.
Remaining stages: 12 transport/Telegram; 13 live domain/provider integration and
V1 parity; 14 clean cutover/removal of V1. The current stop is before Stage 12.
