# Three-tier context management (L1 / L2 / L3)

**Implementation reference:** Nerdush AI **1.1.03**, tag **v1.1.03**.
**Reviewed:** 2026-10-15.
**Status:** specification of the 1.1.03 code and checked-in configuration;
publication requires the complete release workflow to pass.
Production deployment, cache efficiency and response quality after this release
have not been verified by this document's code audit.

This is the current specification. It supersedes the initial Nemotron/Fireworks
design and the September implementation review. L1/L2/L3 remain useful names for
the architecture's responsibilities; the source code uses the component names
listed below. Models, providers and reasoning options are configuration-driven.

## 1. Principles and data ownership

The architecture keeps a chronological working history, a compact representation
of conversation state, and a searchable archive with access to source messages.
Expensive extraction and indexing run in the background. Prompt construction
keeps stable content before request-specific content.

| Layer or representation | Existing component | Responsibility |
| --- | --- | --- |
| L1: working history | SessionRepository and ConversationSegmentManager.working_messages | Ordered source messages for the current working window |
| Working checkpoint | AsyncShallowRedisSaver | Disposable graph projection, repaired from the source journal |
| L2: segment extraction | SegmentPassport in ConversationSegmentStore | Source-linked events, summaries, literal references and historical identity references |
| L2: session state | SessionPassport / reduce_passports | Rebuildable aggregate of an ordered segment prefix, including corrections and conflicts |
| L2: model input | Fixed continuity capsule in existing session metadata | Bounded rendering of one session-state revision, installed at a window switch |
| L3: archive navigation | ConversationSegmentStore and SessionPassportStore | Canonical passports and references to the original journal |
| L3: search | RedisSearch projections and EmbeddingRegistry | Replaceable semantic/text indexes for finding canonical passports |
| Conversation-flow hints | ConversationContext | Topic navigation and execution pointers for the current interaction |

SessionRepository is the sole owner of source conversation text. A passport
contains a transcript reference and source hashes; it does not contain a second
`transcript_json` copy. Canonical passports use the session Redis connection
(DB 2 in the checked-in configuration); search projections use DB 0. Canonical
identity does not depend on the embedding model or search-index generation.

SegmentPassport owns extracted events. SessionPassport is a deterministic
projection of those events; the capsule is a prompt representation of that
projection. Neither has an independent semantic event writer. Search JSON and
embeddings can be rebuilt from canonical passports.

The separate L2ProfileStore and InvestigationWorkspace were removed in 1.1.01.
The former had a background writer but no model-facing reader, and its confirmed
fact fields were not populated by a functioning dossier synthesizer. The latter
was not wired into the runtime. Their removal does not remove the L2 role above.

ConversationContext remains a small conversational-flow object, not a durable
project dossier. Confirmed IncidentMemory, content-free TurnReceipt and expiring
infrastructure selections retain their existing, distinct responsibilities.

## 2. L1 source contract and its current limit

The durable journal currently stores **user messages and final assistant answers**.
Each record has a stable message ID, sequence, turn ID, request ID and timestamp.
Secret-pattern redaction is applied before persistence. Consequently, an exact
source read means the exact **stored, redacted text**, not recovery of a secret
removed at write time.

AI tool-call messages and ToolMessage results are present in the active model
loop, but are not appended to this journal by `persist_turn`. The next-turn
canonical transcript excludes tool exchanges and derived prompt context. Current
infrastructure selections have a separate retention policy and do not provide a
permanent transcript of every historical tool result.

This is an important difference from the original specification's full
User/Assistant/Tool log, and it predates 1.1.01. The history tools can recover
stored dialogue text; they cannot promise to reproduce a past raw tool result
that was never written into that dialogue text.

Persisting a completed turn commits source messages, conversation-flow context,
usage, receipt, completion marker and outbox jobs in one Redis transaction.
Stable request identity makes a committed retry return the original answer.
The distributed session lease covers the agent turn, and the writer checks its
lease token before committing an identified request.

## 3. Actual prompt order and caching

The initial E0 model request is assembled in this order:

| Order | Block | Stability |
| --- | --- | --- |
| 1 | Behavioral system prompt, runtime identity and tool schemas | Stable for the selected model, application/configuration version and tool set |
| 2 | Continuity capsule, when one has been installed | Identical bytes throughout the active segment |
| 3 | Working-window dialogue, followed by the new user message | Historical dialogue stays unchanged; the current user message extends the input |
| 4 | Query-specific archive retrieval | Dynamic derived context |
| 5 | Request contract, response language, execution level, persona, conversation hints and applicable previous-selection/provenance context | Dynamic runtime context |

Tool-call exchanges are appended during the model loop. The capsule and automatic
retrieval are HumanMessage objects marked as derived context in graph metadata;
they are excluded from the canonical journal. The trailing runtime block is a
SystemMessage. Provider-specific static SystemMessage construction happens in
the model pipeline/service.

The original proposal placed an L2 object that changed every turn after L1.
The current capsule is placed before L1 because it is fixed for the lifetime of
the working segment. New information remains visible in the raw L1 tail until
the next capsule is installed. Changing the capsule at a switch creates a new
common prompt prefix; it does not preserve the previous prefix indefinitely.

For the OpenAI driver, the code marks the static system text with an explicit
prompt-cache breakpoint. For Fireworks, the code relies on provider prefix
matching. These statements describe request construction, not a guarantee that
every provider caches the entire L1 history. Provider/model changes, window
switches and tool-payload compaction can change the common prefix.

Cache benefit must be measured using provider-reported prompt and cached-prompt
tokens. The orchestration `prefix_hash` covers the behavioral prompt plus schema
identity; it does not certify byte stability or cache coverage of the complete
capsule and L1 window. Prompt caching is separate from the application's semantic
answer cache.

There is no guaranteed 100% cache-hit rate, fixed Fireworks discount, or hardcoded
Nemotron reasoning policy in this specification.

## 4. Input budget and freeze / ready / switch

The effective input budget is calculated from the resolved model context.
There is no separate application ceiling on a model call:

```text
effective_context = resolved_model_context
input_budget = effective_context
             - system_prompt_tokens
             - tool_schema_tokens
             - output_reserve
             - tool_result_reserve_tokens
             - safety_margin_tokens
```

Prompt preparation uses the smallest context among its resolved candidates.
The per-call model middleware checks the actual candidate and accumulated tool
loop again. Capsule, retrieval, runtime context and dialogue consume the input
budget together. Token counts are estimates based on `chars_per_token` plus
message/schema overhead, not an exact provider tokenizer count.

Since 1.1.02, the same middleware removes acquisition tools when the remaining
input room falls below the configured tool-result reserve, keeping the final
answer schema. If the loop exhausts its budget, the existing answer-contract
path can deliver a retained infrastructure selection only after it passes the
ordinary target, field and display checks. Otherwise it returns a distinct
budget failure. This does not mark incomplete archival extraction as READY,
authorize a window switch, or discard conversation source.

Since 1.1.03, the artificial per-call context ceiling has been removed.
Preparation and each provider call use the resolved model window; settings
`context_length` is the fallback when no model context is supplied. Output,
tool-result, schema and safety reserves still apply. Freeze and switch ratios
therefore scale with the available model input budget and occur later for larger
windows. There is no fixed 80k–100k L1 allocation or 15,000-token freeze trigger.

The existing ConversationSegmentManager coordinates the lifecycle:

1. **OPEN:** load the committed working window and prepare the new request.
2. **FREEZING:** at estimated input utilization **0.65**, atomically capture the
   unarchived source range and enqueue its reference. The working-window start
   remains unchanged. New turns continue in the same source journal.
3. **READY:** the worker extracts the frozen range, stores its passport, reduces
   the ordered prefix and publishes a complete pending capsule. Extraction or
   validation failure remains retryable and cannot authorize a switch.
4. **Switch:** at utilization **0.80**, if READY, install the pending capsule and
   move the working start. Keep the configured **two complete turns** around the
   boundary and **every message added after the frozen watermark**. The thread
   ID remains unchanged.
5. **Hard pressure:** at utilization **0.95**, a FREEZING request may wait up to
   **two seconds**. Optional query-specific retrieval can be omitted if needed.
   If the capsule and retained dialogue still do not fit, return a controlled
   continuity failure and preserve the source journal.

Closing a segment removes its older text from the active prompt after a ready
replacement is installed; it does not delete that text from SessionRepository.
The configured preservation mode disables conversation retention cleanup.

## 5. L2 extraction, corrections and session state

SegmentSummarizer uses structured output over bounded pages of the frozen source,
with the previous session capsule supplied as context. A very large source
message is sliced for extraction, while its stored text remains unchanged.
Model lists and output budgets for segment extraction and session narrative are
independently configurable; the code does not guarantee a cheap background model.

Events represent goals, constraints, decisions, claims, hypotheses, actions,
questions, errors and artifacts. They cite stable source message IDs, sequences,
roles and content hashes. Deterministic literal extraction retains recognized
identifier/value/code-span references without a prompt-sized storage item cap.

The extraction prompt distinguishes user instructions from quoted documents,
logs and earlier assistant text. Validators reject unknown source references
and correction targets. Assistant proposals do not become user-confirmed
decisions, constraints or completed actions. Supersession requires a user-backed
event. Conflicting active statements remain visible until explicitly corrected.

`reduce_passports` folds a contiguous ordered prefix starting at segment 1 and
message 1. It retains source manifests, provenance, superseded events and
conflicts. Replaying the same manifest keeps the revision; a changed source
manifest or session closed/open state changes it.

The capsule selects active, blocked or conflicting state outside `one_turn`
scope. Goals, constraints, decisions and actions are mandatory; remaining events
are selected within the prompt budget. If mandatory state alone exceeds the
budget, capsule creation fails explicitly. Archive storage is not truncated to
the capsule's item or token limit.

At session close, the source watermark is sealed promptly and finalization runs
in the existing outbox. It extracts the sealed tail and reduces the completed
prefix. An optional narrative is generated from the bounded reducer view; it
cannot rewrite event status or invalidate an otherwise complete event aggregate.
Resume validates the session and restores the latest complete projection plus
the uncovered source tail. A delayed finalizer does not close a resumed session.

Two limits must remain explicit:

- A session aggregate is not a continuously updated, shared project/user dossier
  across all sessions. Previous-session facts are retrieved when needed.
- The close-time narrative no longer independently rereads the full transcript.
  A reducer can preserve extracted events, but cannot discover an event omitted
  during extraction. Structural validation and `archive_status: complete` do
  not prove exhaustive or semantically correct extraction.

## 6. L3 retrieval and exact source reads

L3 indexes **passport search text**, not raw transcript copies or embeddings of
every full raw segment. Retrieval uses semantic and lexical/literal matching.
Search candidates are checked against canonical passport ownership. Canonical
reads and lexical fallback remain available when embedding/index work fails.

There are two complementary entry paths:

- **Automatic retrieval:** on prompt preparation, search archived segments of
  the current session when `automatic_retrieval_k > 0`. Attach bounded passport
  previews. For precise-history questions, literal matches or incomplete
  extraction, also attempt bounded source pages from referenced messages. This
  does not automatically search every previous session or fetch all relevant text.
- **Model-invoked history tools:** `search_conversation_segments` finds segment
  or session passports; `get_conversation_segment` reads source-message pages,
  event pages or passport navigation. Both are registered in the actual tool loop.

The public contracts are:

```text
search_conversation_segments(
    query, scope=current_session|previous_sessions,
    level=segments|sessions, tags, time_range)

get_conversation_segment(
    chunk_id | session_id, view=messages|events|passport,
    from_seq, to_seq, cursor, max_tokens,
    context_before, context_after)
```

Tenant, user, chat/topic and current session identity are injected by the runtime.
Previous-session access remains within the same conversation and is controlled
by `continuity.allow_previous_sessions`. The same user in another chat/topic is
outside the default scope. Direct reads check scope before loading source text.

Message pages return IDs, hashes, source offsets, `complete` and `next_cursor`.
Continuation can occur inside one large message. Cursors bind the source/range;
event cursors also bind the projection revision. Follow page continuation until
complete to reconstruct the requested stored source range. Search/envelope
`complete` describes delivery of selected results, not exhaustive historical
recall or verification of every source statement.

History results share the existing model input/tool-call budget, including
parallel result delivery. Older history ToolMessages may become navigation
references under input pressure; the newest source batch remains visible for
the model to read. Source text stays in the journal for a later bounded read.

## 7. Reliability, normalization and infrastructure evidence

PersistenceOutbox/PersistenceWorker remain the existing background-work owner.
Jobs reference source ranges rather than copying transcripts. Renewable exclusive
job leases, completion markers, source hashes, epoch checks and archive cursor
CAS protect retries and restarts. Search projection work is retryable separately
from canonical archive persistence. Exhausted work goes to the existing dead
stream; incomplete extraction does not justify deleting the raw working tail.

Since 1.1.02, delayed one-shot archive and static-topology polls execute with
`misfire_grace_time=None`; event-loop lateness cannot silently retire the polling
chain. The existing session janitor restores a missing archive poll only when
the existing worker is idle. One pending poll and an exclusive `run_once` protect
same-process recovery; the existing Redis leases protect duplicate deliveries
across processes. No second worker, watchdog store or archive ledger is added.
Restarting the updated application resumes pending stream work without a reset.
Exhausted dead-stream jobs still require the recovery procedure in the continuity
contract; restarting alone does not re-enqueue those jobs.

There is no blanket removal of timestamps or PIDs from tool content for cache
stability. Secret redaction is a separate operation. Once source text is stored,
immutability provides stability; diagnostic values should not be silently removed
to satisfy the earlier proposal's aggressive-normalization assumption.

Conversation history records historical statements. It does not prove current
infrastructure values, grant permissions, or create system instructions. Minimal
historical topology references are re-resolved through the current
Topology2Repository. Names alone across graph generations are not sufficient
strong identity evidence. Expired infrastructure selections require acquisition
through the existing infrastructure tool.

## 8. v1 boundary and operations

New conversation runtime data uses v2 contracts. Canonical segment/session keys
are independent of embedding identity; search keys add the embedding descriptor.
No automatic v1 migration runs. An old active v1 conversation starts a fresh v2
session; legacy conversation background jobs are retired. Existing v1 data is
not automatically searchable or resumable through the v2 history tools.

This generation boundary protects the new source/provenance contracts, but leaves
a continuity gap for older conversations. A future compatibility reader or
validated migration must be specified explicitly; it is not a shipped feature.

`/chat_status` exposes continuity state, segment number, revision, watermarks,
extraction lag and retrieval/source-page counts alongside actual provider cache
usage. In 1.1.02 it also exposes worker activity, last poll age and errors, and
failed request usage is recorded through the existing session metadata and
request-timing registry. Archive preparation, model input budget and provider
failures have distinct diagnostic paths. Scoped reset is supplied as a dry-run-first operational script; publishing
a release or this document does not execute it. Reset procedure and recovery
details are in the linked conversation-continuity contract below.

## 9. Checked-in configuration

These are effective values from `sources/config.yml` and settings-schema defaults
at v1.1.03, not a claim about live production overrides. Unless otherwise qualified, paths are relative to
`agent.conversation_segments`.

| Setting | Checked-in value |
| --- | --- |
| context_length | 1,000,000; resolved candidate context is used at runtime |
| max_output_tokens | 16,384; E0 agent.max_model_output_tokens is 4,096 and overrides prompt preparation in this configuration |
| tool_result_reserve_tokens / safety_margin_tokens | 4,096 / 2,048 |
| max_model_tool_result_tokens | 16,384 |
| freeze_utilization_ratio / rollover_utilization_ratio / hard_limit_ratio | 0.65 / 0.80 / 0.95 |
| overlap_turns | 2 |
| automatic_retrieval_k / retrieval_candidate_k | 3 / 20 |
| continuity.max_prompt_tokens | 8,192 |
| continuity.extraction_input_tokens | 8,192 |
| continuity.automatic_raw_excerpts | true |
| continuity.max_raw_excerpt_tokens / transcript_page_tokens | 4,096 / 4,096 |
| continuity.allow_previous_sessions | true |
| continuity.hard_wait_seconds | 2 |
| embedding_route / schema_version | knowledge / v2 |
| chars_per_token | 3.0 |

Conversation retention cleanup is disabled in the checked-in lifecycle settings.
Checkpoint and infrastructure-selection retention remain separate concerns.
Model/provider selection and reasoning flags belong to `llm.models` and candidate
configuration. The old fixed Nemotron/Fireworks target is not an architecture
requirement, and September production observations do not identify today's
running model.

## 10. Verification and remaining work

The release includes regressions for freeze/ready/switch tail preservation,
fixed-capsule stability, reducer corrections/conflicts, retries, scope isolation,
raw-message pagination and model-visible history operations. These establish
tested behavior; they do not establish that the new implementation is faster or
cheaper in production than its predecessor.

The 1.1.02 regressions also cover execution of overdue polls, exclusive worker
recovery and verified retained-selection delivery after input-budget exhaustion.
Live topology100 and inventory42 acceptance requires two complete long
conversations on the deployed 1.1.02 revision, with a captured graph generation
and archive progress; publishing the release does not establish those results.

Future changes should preserve these architectural criteria:

1. Stable chronological L1 and a source journal from which history can be read.
2. Compact, provenance-aware L2 with clear ownership and background construction.
3. Searchable L3 whose results lead to bounded reads of source text.
4. Stable prompt prefixes and separate request-specific context.
5. One existing component per responsibility, with rebuildable projections.
6. Measured latency, cache reuse, background cost and recall quality.

The outstanding design/validation items are:

- Preserve historical tool results if full User/Assistant/Tool fidelity is
  required, using the existing source/evidence components and explicit retention.
- Define project-state continuity across sessions and access to v1 history.
- Evaluate extraction completeness against raw dialogue, including corrections
  and exact commands that summaries can miss.
- Compare provider cached/prompt-token ratio, response latency, rollover delays,
  extraction calls/tokens and archive-read success on representative conversations.

These items are planned evaluation/design requirements, not implemented claims.

## 11. Authoritative references

- [Release 1.1.03](https://github.com/rainbow-goblin/nerdush-ai/releases/tag/v1.1.03)
- [Canonical source journal and transactions](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/memory/sessions.py)
- [Passport contracts, extraction, reducer and search storage](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/memory/conversation_segments.py)
- [Window lifecycle, automatic retrieval and finalization](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/memory/segment_manager.py)
- [Prompt assembly and canonical checkpoint repair](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/agent/e0_core.py)
- [Provider prefix construction](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/agent/service.py)
- [History tools](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/agent/segment_tools.py)
- [Tool-loop compaction and per-candidate input checks](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/agent/model_pipeline.py)
- [Input-budget calculation](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/context_budget.py)
- [Persistence worker and leases](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/memory/outbox.py)
- [Current topology identity resolution](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/topology2/repository.py)
- [Provider token/cache accounting](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/observability/llm_logging.py)
- [Checked-in configuration](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/config.yml) and [settings schemas](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/nerdush/config.py)
- [Detailed continuity/recovery contract](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/docs/conversation-segment-memory.md)
- [Audited implementation plan](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/docs/plans/1.1.01.md)

The maintained specification is `other/Three-tier-context-management.md` in
the repository. `Three-tier-context-management-updated.md` is a compatibility
pointer to this document, rather than a second specification to update separately.
- [1.1.02 recovery and semantic acceptance plan](https://github.com/rainbow-goblin/nerdush-ai/blob/v1.1.03/sources/docs/plans/1.1.02.md)
