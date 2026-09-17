# TECHNICAL SPECIFICATION: CONTEXT & MEMORY MANAGEMENT
## STATUS: rewritten from verified source (`nerdush-ai` repo, HEAD `6c5b08f`) and production log evidence (`current.log`, session `e51037e9`, 2026-09-16/17)

> **Revision note.** The previous version of this document (single commit,
> `7653408`, never updated since) described a hypothetical L1/L2/L3 design
> targeting `nvidia/nemotron-3.5-lightning-30b-a3b` via Fireworks AI. That
> target model is not what runs in production and several described
> mechanisms (a single continuously-updated L2 "dossier", raw-segment L3
> vector recall via a `search_chat_archive` tool call, a fixed 15,000-token
> freeze threshold) do not match the current implementation. This revision
> replaces the earlier design with what is actually in `sources/nerdush/`.
> Anything not directly traced to code or logs is marked **unverified**
> rather than asserted.

## 1. TERMINOLOGY & SYSTEM CORE (as implemented)

The codebase does not use "L1/L2/L3" naming internally; the terms below map
the old document's vocabulary onto the real components so the mental model
carries over.

* **Working window ("L1" equivalent).** A chronological, flat list of
  `HumanMessage`/`AIMessage`/`ToolMessage` objects for the *current, unfrozen*
  conversation segment. Loaded per turn by
  `ConversationSegmentManager.working_messages(thread_id)` from
  `SessionRepository` (`sources/nerdush/memory/segment_manager.py`), or via
  `sessions.load()` when no segment manager is wired. Rebuilt from the
  canonical transcript only when it actually diverges from the checkpoint —
  not on every turn (`agent/service.py::_load_context`, `_canonical_transcript`
  diff check).
* **Dynamic conversation hint ("L2", part A).** `ConversationContext`
  (`agent/context.py`) — a small dataclass: `active_topic`, `context_scope`,
  `open_threads` (last 8, paused-topic breadcrumbs), `turns_since_guiding_question`,
  `guiding_question_in_last_reply`, `last_execution_manifest`,
  `active_investigation`. Rebuilt every turn from the raw stored dict plus the
  new user text; rendered as a short `[Dynamic conversation state]` block via
  `prompt_context()`. This is *not* a project/tech-stack dossier — it only
  carries conversational-flow metadata (topic drift, whether a clarifying
  question is due).
* **Segment passport ("L2", part B).** A factual structured summary produced
  once per segment, on rollover or close, by `SegmentSummarizer`
  (`memory/conversation_segments.py`, schema via `build_summary_schema`):
  `title`, `summary`, `topics`, `entities`, `exact_literals`, `open_questions`.
  The prompt explicitly forbids inferring resolution, root cause, or
  confirmed facts — passports stay factual, unlike a free-form dossier.
* **Passport archive ("L3" equivalent).** Closed segment passports (and, once
  per session, a `SessionPassport` — a single full-transcript synthesis built
  at session close, never chained from segment passports, so it can correct
  an earlier in-session hypothesis) are embedded and stored in
  `ConversationSegmentStore`, a RedisSearch-backed index (HNSW: `hnsw_m=16`,
  `hnsw_ef_construction=200`, `hnsw_ef_runtime=50`, namespaced by
  `schema_version`). Embeddings go through `EmbeddingRegistry` on the
  `knowledge` route — production logs confirm this route resolves to Fireworks
  AI (`POST https://api.fireworks.ai/inference/v1/embeddings`). If embedding
  fails, the segment is still archived with `embedding_status: "unavailable"`
  (degrades to non-retrievable storage, not a hard failure).
* **Prompt cache.** Native provider prompt caching (OpenAI, for the observed
  `openai_primary` connection) — confirmed via `cache_creation`/`cache_read`
  token fields on `llm_end` events and a `prefix_hash`/`prefix_message_count`
  recorded per request in the `ORCHESTRATION_BASELINE.cache` block. This is
  *not* the Fireworks-specific "Evidence Cache" the previous draft described;
  Fireworks is only in the embeddings path above.
* **Target model.** Config-driven, not hardcoded — an ordered candidate list
  resolved by `ModelCallPipelineMiddleware` (failover, retries, per LangGraph
  topology doc). Production traffic in the analyzed session resolved to
  `openai_gpt56_luna` on connection `openai_primary`, `context_length: 1000000`
  per `MODEL_SELECTED` log lines. **Do not hardcode a model name in this
  document** — verify the active candidate list in `config.yml` (`llm.models`)
  before quoting one elsewhere.

## 2. PROMPT ARCHITECTURE (as assembled per turn)

```text
┌────────────────────────────────────────────────────────┐
│ 1. STATIC SYSTEM INSTRUCTIONS & TOOL SCHEMAS            │ ──► Cached prefix
├────────────────────────────────────────────────────────┤
│ 2. WORKING-WINDOW MESSAGES                              │ ──► Cached prefix,
│    - prior turns kept by rollover overlap (below)       │     stable while
│    - current open segment, chronological                │     unchanged
├────────────────────────────────────────────────────────┤
╞═══════════ PROVIDER PROMPT-CACHE BOUNDARY (native) ═════╡
├────────────────────────────────────────────────────────┤
│ 3a. ConversationContext.prompt_context()                │ ──► Dynamic,
│     ("[Dynamic conversation state] ...")                 │     uncached
│ 3b. Automatic retrieval_context (top-k passports)        │
│ 3c. catalog_context (compiled action-catalog excerpt,    │
│     budget-capped, see §3)                               │
├────────────────────────────────────────────────────────┤
│ 4. NEW USER MESSAGE                                      │ ──► Dynamic payload
└────────────────────────────────────────────────────────┘
```

Unlike the previous draft, the cache boundary here is the provider's own
native prompt-cache matching (longest-matching prefix), not an
application-level "Evidence Cache" abstraction — the system's job is to keep
blocks 1–2 byte-stable across turns, which it does by never rewriting
frozen/closed segments and by only touching the checkpoint when the canonical
transcript actually changed.

## 3. CORE RUNTIME ALGORITHM

### Phase 1 — `load_context` node (per turn, synchronous)
1. Load working-window messages for `thread_id` (segment manager if wired,
   else plain session load).
2. Load the raw `ConversationContext` dict; call `.update(user_text)` (topic
   drift tracking, paused-topic bookkeeping, guiding-question counter).
3. Canonicalize the transcript; only emit a full `RemoveMessage(REMOVE_ALL)` +
   rebuild if the canonical form differs from the current checkpoint — a
   deliberate optimization over rewriting on every turn.
4. Reset a batch of per-turn state fields (`route_decision`, `context_plan`,
   `evidence_bundle`, `validation`, etc.) so nothing leaks across turns.

### Phase 2 — input budget & proactive rollover
Implemented in `context_budget.py` / `ConversationSegmentSettings`:

* `effective_input_budget = model_context_length − system_prompt_tokens −
  tool_schema_tokens − max_output_tokens − tool_result_reserve_tokens −
  safety_margin_tokens`. `model_context_length` is per-model (default
  `24_576`, but set from the actual selected model's window — `1,000,000`
  observed for the production model); `tool_result_reserve_tokens` defaults
  to 4096, `safety_margin_tokens` to 2048. **There is no fixed 80k–100k token
  cap** — the previous draft's number does not correspond to any constant in
  the code.
* `input_budget_utilization()` is checked against the working window; once it
  reaches `rollover_utilization_ratio` (default **0.80**, config field,
  *not* a fixed 15,000-token segment-size cutoff), the segment is closed and
  a new one opened.
* `complete_turn_overlap(messages, overlap_turns)` (default **2** turns) keeps
  the last N complete human/assistant(+tool) turns spanning the rollover
  boundary, so a rollover never hard-cuts mid-exchange. This continuity
  mechanism is not present at all in the previous draft.

### Phase 3 — segment close → passport synthesis (background)
On rollover or session end, `SegmentSummarizer` runs one low-effort,
temperature-0 structured-output call over the closed segment's raw
transcript, producing the passport described in §1. The raw transcript and
passport are written to `ConversationSegmentStore` (RedisSearch, HNSW,
`schema_version`-namespaced keys). Embedding is attempted via the `knowledge`
route (Fireworks); on embedding failure the segment is still stored, just
without semantic recall (`embedding_status: "unavailable"`).

### Phase 4 — session close → one SessionPassport
Once, at session end (not incrementally per turn): a single full-transcript
synthesis, independent of the per-segment passports so it can revise an
earlier in-session hypothesis rather than inherit it. Uses its own model list
and token ceiling (`SessionPassportSettings`), optionally a stronger/
thinking-enabled model. Embedded and stored for **cross-session** semantic
search (`cross_session_retrieval_enabled`, default true) — a separate
retrieval path from the per-turn automatic retrieval below; the exact trigger
for cross-session search was **not traced in this pass** and should be
confirmed before being documented further.

### Phase 5 — automatic retrieval (per turn, not tool-triggered)
`ConversationSegmentManager._automatic_retrieval()` runs on **every** turn
(when `automatic_retrieval_k > 0`, default 3 of `retrieval_candidate_k=20`
candidates) — a semantic search over the *current session's own* closed
segment passports, scoped by tenant/user/session id. Results are rendered as:

```
RETRIEVED CONVERSATION SEGMENTS (derived context; verify against transcript when material)
```

This is a structurally different mechanism from the old draft's model-invoked
`search_chat_archive(query)` tool: retrieval here is automatic and
unconditional per turn, always attached below the cache boundary, and
explicitly labeled to the model as derived/unverified context rather than
ground truth.

## 4. WHAT THE PREVIOUS DRAFT GOT WRONG (for the record)

* Target model / provider: Nemotron-3.5-Lightning via Fireworks — actual
  production model is config-selected, observed as `openai_gpt56_luna` via
  `openai_primary`; Fireworks is embeddings-only.
* Fixed 80,000–100,000-token L1 cap — no such constant exists; budget is
  derived per-model, minus reserved overhead, with an 80%-utilization
  proactive rollover, not a hard token ceiling.
* Fixed 15,000-token segment-freeze threshold — replaced by the utilization
  ratio above; there is no literal token-count freeze trigger in code.
* Single continuously-updated L2 "dossier" JSON with inferred latent changes
  (e.g. "deduces the old environment must be wiped") — the real per-segment
  passport is explicitly barred from inferring resolutions or confirmed
  facts; only the small `ConversationContext` hint object updates every turn,
  and it carries no project/tech-stack state.
* L3 as raw evicted segments recalled via a model-triggered tool call — real
  recall is of *summarized passports*, not raw transcript, and runs
  automatically every turn rather than being conditionally invoked.
* "Aggressive normalization" of tool outputs (stripping timestamps/PIDs/
  tokens) before freezing, for cache stability — **no such normalization was
  found** in `transcript_content_hash` or the tool-execution path in this
  pass; tool-call *arguments* are redacted in logs for privacy
  (`logged_arguments`), which is a different mechanism from normalizing
  *content* for prefix-cache stability. Flag as unconfirmed/likely absent
  until checked directly against a wider code search.

## 5. OPEN ITEMS / NOT VERIFIED IN THIS PASS

* Exact trigger path for cross-session passport search (which node/tool calls
  it, and under what memory scope — `session` vs `long_term` per the project's
  documented memory scopes).
* Whether `catalog_budget_ratio` (10% of effective budget reserved for
  compiled action-catalog context) is enforced identically across all
  destinations, or only for `infra`-routed turns.
* Whether tool *content* (not just arguments) is normalized anywhere before
  being folded into a frozen segment.

Both the GitHub copy (`sources/Three-tier-context-management.md`) and the
project knowledge copy should be replaced with this version once reviewed;
GitHub remains the source of truth per project convention.
