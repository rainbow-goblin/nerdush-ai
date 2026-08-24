# TECHNICAL SPECIFICATION: THREE-TIER CONTEXT MANAGEMENT (L1/L2/L3)
## TARGET MODEL: nvidia/nemotron-3.5-lightning-30b-a3b (via Fireworks AI)

## 1. TERMINOLOGY & SYSTEM CORE

*   **L1 (Operational Cached Buffer / "Hot" Memory):** Chronological, flat array of raw dialogue messages (User, Assistant, Tool). In the application database, L1 is stored as sequential, immutable, and frozen logical fragments ("segments" or "chunks").
*   **L2 (Structured Fact Profile / "Summary" Memory):** A compact, stateful JSON object representing a synthesized "dossier" of the project, user role, established environment, and active tech stack. It is updated asynchronously via Structured Output.
*   **L3 (Vector Archive / "Cold" Memory):** An external vector database (e.g., Chroma, PGVector) containing historical L1 segments that have been evicted from the active context window, converted into semantic embeddings.
*   **Evidence Cache (Prompt Caching):** A Fireworks AI server-side architecture that automatically caches the longest matching static prefix of a prompt. For Nemotron-3.5-Lightning, reading from cache grants an 80% cost reduction (\$0.01/M tokens vs \$0.05/M uncached).

***

## 2. PROMPT ARCHITECTURE (TOP-TO-BOTTOM)

To guarantee a 100% Evidence Cache hit rate on Fireworks AI, the final prompt string dispatched to the LLM must enforce a strict immutability hierarchy. Dynamic components must never sit above static components.

```text
┌────────────────────────────────────────────────────────┐
│ 1. STATIC SYSTEM INSTRUCTIONS & TOOL DEFINITIONS       │ ──► Absolute Prefix (Always Cached)
├────────────────────────────────────────────────────────┤
│ 2. RECONSTRUCTED FLAT LOG OF HOT SEGMENTS (L1)         │ ──► Append-Only Block (Cached)
│    - Segment_003 (Frozen)                              │     Old segments remain identical;
│    - Segment_004 (Frozen)                              │     new messages append strictly 
│    - Segment_005 (Active / Open Segment)               │     to the bottom.
├────────────────────────────────────────────────────────┤
╞═════════════════ EVIDENCE CACHE BOUNDARY ══════════════╡ ──► Automatic Server-Side Cutoff
├────────────────────────────────────────────────────────┤
│ 3. DYNAMIC STRUCTURED OBJECT (L2 FACT PROFILE)         │ ──► Dynamic Insertion (Uncached)
│    { "user_role": "...", "tech_stack": "..." }         │     Changes here do NOT invalidate 
├────────────────────────────────────────────────────────┤     the massive L1 prefix cache.
│ 4. NEW USER QUERY & CURRENT SESSION METADATA           │ ──► Dynamic Payload (Uncached)
└────────────────────────────────────────────────────────┘
```

***

## 3. CORE RUNTIME ALGORITHM STEP-BY-STEP

### PHASE 1: EXECUTION LAYER (L1 CHUNK COMPILATION & ROUTING)
1. **Segment Fetching:** The system requests conversation segments tied to the `dialogue_id` from the database, sorted ascending by `segment_sequence_number`.
2. **Token Budget Enforcement:** Starting from the most recent segment, the system dynamically calculates the token count. The maximum L1 payload is capped at **80,000 to 100,000 tokens** (leveraging Nemotron's Mamba-linear scaling for low Time-to-First-Token). Segments beyond this budget are excluded from compilation (they reside safely in L3).
3. **Flat Log Flattening:** Messages inside the allowed segments are flattened chronologically into a raw array. No segment boundaries or system structural overhead are passed to the model, ensuring a seamless historical string.
4. **LLM Invocation:** The prompt is dispatched to `nemotron-3.5-lightning-30b-a3b` with **Reasoning Trace ENABLED**. 
   * **Cache Match:** Fireworks AI detects the prefix (System Prompt + L1 Log). The 80k tokens are read via **Evidence Cache** instantly.
   * **In-Context Routing:** If the User asks about active tasks, Nemotron responds immediately (Scenario A). If the User asks about deeply historical data missing from L1, Nemotron triggers the tool `search_chat_archive(query: str)` (Scenario B).
5. **L3 Retrieval Loop (If triggered):** The tool executes a vector search over the L3 database filtered by `dialogue_id`. The exact historical segment matches are extracted and injected as a `ToolMessage` payload back into the context, allowing Nemotron to form its final response.

### PHASE 2: BACKGROUND STORAGE LAYER (CHUNKING & ASYNC UPDATE)
Once the final assistant response is streamed to the user, an asynchronous orchestration cycle triggers:

1. **Deterministic Normalization:** If the interaction involved heavy Tool Outputs (e.g., system logs), the application strips out runtime noise (dynamic timestamps, changing PIDs, ephemeral auth tokens). This guarantees that once a segment is frozen, its text remains identical for future prefix matching.
2. **L1 Segment Appending:** The new User Message and normalized Assistant Response are written into the active database segment (e.g., `Segment_005`).
3. **Segment Freezing Logic:** 
   * If `Segment_005` token size exceeds **15,000 tokens**, it is marked as `is_frozen = true`. It is now a permanently static block, ensuring future cache stability.
   * A blank `Segment_006` is initialized (`segment_sequence_number: 6`) for subsequent turns.
4. **L3 Eviction:** If the cumulative size of hot segments exceeds the 100,000-token allocation, the oldest segment (`Segment_003`) is purged from the active L1 runtime pool, embedded using an external embedding model, and indexed into the **Vector Database (L3)**.

### PHASE 3: ASYNC L2 SUMMARY UPDATER
1. A separate background worker calls a lightweight LLM execution thread (e.g., `deepseek-v4-flash` or `gpt-4o-mini`) using **Structured Output** bound to a strict Pydantic Schema.
2. It receives the previous L2 JSON profile and the latest message exchange.
3. The model utilizes its reasoning capabilities (`thinking` field) to deduce latent changes (e.g., if the user stated *"We ditched FastAPI, migrate everything to Go"*, it deduces that the old environment must be wiped and replaced with Go).
4. The updated JSON state overwrites the `state["facts"]` object in the application database, ready to be cleanly injected *below* the cache boundary on the next turn.

***

## 4. NEMOTRON-3.5-LIGHTNING OPERATIONAL RULES

*   **Enforce Tool Call Reasoning:** Never disable the model's reasoning behavior in the main chat node. Nemotron relies on its hidden `reasoning_trace` to compute accurate tool execution structures.
*   **Aggressive Normalization:** Because Nemotron is built on a Mamba-Transformer MoE architecture, it is highly sensitive to semantic noise. Strict string-cleaning rules must be declared in `budget_middleware.py` for all third-party tool responses prior to L1 insertion.
*   **Metadata Isolation:** Never inject ticking timestamps (`datetime.now()`) or dynamic runtime values in the global system instruction block. Place all session metadata inside the dynamically generated L2 block or at the very bottom of the user payload.
