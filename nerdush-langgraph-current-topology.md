# Nerdush AI — current LangGraph topology

State after the 0.9.43 release wave: version `0.9.43`, `main` at commit
`38cfa37e32b548e195a973b48f34c78c607354ae` (7 commits past the release tag, no
version bump yet).

These diagrams describe the implementation as it is, not the target-state
decomposition.

## 1. Main conversational graph

The graph has grown from 14 to 19 nodes. Five are new since 0.7.61:
`detect_language`, `understand_request`, `plan_context`, `clarify_request` and
`execute_action`.

```mermaid
flowchart TD
    S([START]) --> LC[load_context]
    LC --> DL[detect_language]
    DL --> RR{route_request}

    RR -->|conversation| PR[plan_response]
    RR -->|tools / legacy| PF[prefetch]
    RR -->|infra| RT[resolve_target]
    RR -->|delegation E2/E3/E4| RT
    RR -->|provenance| RP[report_provenance]
    RR -->|clarification| CQ[clarify_request]
    RR -->|deterministic_action| EA[execute_action]
    RR -->|unsettled / fallback| UR{understand_request}

    UR -->|conversation| PR
    UR -->|tools| PC[plan_context]
    UR -->|infra| RT
    UR -->|clarification| CQ

    PC --> PR
    PF --> PR
    PR --> PP[prepare_prompt]
    PP --> R[respond]

    EA -->|completed / clarification| V[validate_result]
    EA -->|failed| FC[fail_closed]

    RT -->|verified| CE[collect_evidence]
    RT -->|not found / unavailable| FC

    CE -->|evidence ok| PR
    CE -->|explicit delegation| D[delegate]
    CE -->|evidence incomplete| FC

    R --> V
    D --> V
    RP --> V
    CQ --> V

    V -->|valid| P[persist]
    V -->|repairable, first attempt| RF[repair_final]
    V -->|hard failure| FC

    RF --> V
    FC --> P
    P --> E([END])
```

### Nodes

| Node | Responsibility |
|---|---|
| `load_context` | Loads L1/L2/session context, normalizes the checkpoint and canonicalizes the transcript. |
| `detect_language` | Detects the input language through the Stanza router before compiled NLP rules are evaluated. Falls back to `xx` without failing the turn. |
| `route_request` | Applies hard overrides and the compiled deterministic catalog as a fast path. |
| `understand_request` | Tool-free LLM stage for free-form requests the catalog did not settle. Produces a typed `RequestUnderstanding` (objective, request type, complexity, seed entities, symptoms, information needs). Opens an investigation workspace for investigative requests. |
| `clarify_request` | Returns a deterministic, language-matched request for the missing routing scope. No model inference. |
| `execute_action` | Runs the reviewed multilingual Action DSL plan without model inference. |
| `resolve_target` | Validates the target host through Check_MK. |
| `plan_context` | Maps information needs onto host passports and installed collectors, then runs the mandatory collection wave before the model/tool loop. |
| `collect_evidence` | Collects the mandatory Check_MK baseline in parallel. When a request understanding is present and delegation is not explicit, it delegates to the `plan_context` implementation instead. |
| `delegate` | Runs E2/E3/E4 consultations. |
| `prefetch` | Executes read-only suggestion and cache prefetch. |
| `plan_response` | Selects model, mode and budget. |
| `prepare_prompt` | Assembles the provider-specific prompt. |
| `respond` | Main model/tool loop. |
| `report_provenance` | Builds an execution-manifest answer without an LLM. |
| `validate_result` | Checks the final answer and the evidence contract. |
| `repair_final` | Performs a single text-only regeneration on a repairable failure. |
| `fail_closed` | Returns a controlled refusal when data is insufficient or a hard error occurred. |
| `persist` | Stores the canonical turn and schedules background jobs. |

### Edges and transition conditions

- `START → load_context → detect_language → route_request` — common entry.
- `route_request` dispatches on `route_decision.destination`, falling back to
  `path_id`. Any decision whose `decision_status` is not `selected` — and whose
  `path_id` is not a `fallback_*` id — goes to `understand_request`.
  `fallback_conversation` and `fallback_investigation` also go there; they no
  longer terminate in plain conversation.
- When NLP routing is disabled entirely, `route_request` returns `legacy` and
  the turn goes through `prefetch`.
- `understand_request → plan_context` for tool-agent destinations,
  `→ resolve_target` for single-entity infrastructure queries,
  `→ plan_response` for conversation, `→ clarify_request` for clarification.
- `plan_context → plan_response` unconditionally. A failed mandatory collection
  is carried in `context_plan`, not routed to `fail_closed`.
- `execute_action → validate_result` on `completed` or `clarification`;
  `→ fail_closed` on `failed`.
- `resolve_target → collect_evidence` only on a verified target; otherwise
  `fail_closed`.
- `collect_evidence → plan_response` on usable evidence, `→ delegate` on
  explicit delegation, `→ fail_closed` when required data paths stay unresolved.
- `respond`, `delegate`, `report_provenance` and `clarify_request` converge on
  `validate_result`.
- `validate_result → persist` when valid, `→ repair_final` on the first
  repairable failure, `→ fail_closed` on a hard failure.
- `repair_final → validate_result` — one re-check after the single regeneration.
- `fail_closed → persist → END` — a refusal is recorded in the transcript too.

### Mandatory collection wave

`plan_context` is the runtime half of the host passport contract:

1. Load the host passport (`topology_repository.host_card`) for every seed
   entity. An unavailable passport is logged and reported as a gap, not
   silently dropped.
2. `CollectorRegistry.plan()` maps requested data paths to passport `fetch`
   branches and installed read-only collectors.
3. Calls are grouped into lanes — one lane per resource (`host`/`device`/
   `asset`/`target`) or per probe source — executed serially inside a lane and
   in parallel across lanes. This preserves fan-out while preventing a broad
   investigation from producing its own `linux_host_busy` collisions.
4. Identical invocations inside a lane are executed once and their result is
   reused across every data path that requested it; path coverage is preserved.
5. The outcome is a `context_plan` carrying `unresolved_data_paths`,
   `failed_required_data_paths`, `failed_required_calls`, `unavailable_tools`,
   `host_cards_used` and the two booleans `mandatory_collection_attempted` and
   `mandatory_evidence_available`.

The same implementation is reached along two routes: as the `plan_context`
graph node, and as a direct call from `_collect_evidence_node`. Only the graph
node is visible as a node in LangGraph traces.

## 2. Nested tool-agent graph

```mermaid
flowchart TD
    S([START]) --> BM[before_model: call limit]
    BM --> M[model]
    M --> AM[after_model: call accounting]
    AM --> Q{tool calls?}

    Q -->|no final answer| E([END])
    Q -->|yes| T[tools / ToolNode]
    T -->|ordinary tools| BM
    T -->|return_direct tool| E
```

The agent is built with `create_agent` and cached per candidate pipeline.
`ModelCallLimitMiddleware` enforces the run limit with `exit_behavior="error"`.
`ModelCallPipelineMiddleware` wraps calls over an ordered list of model
candidates — it handles failover, prompt budget and retries — but it is not a
separate LangGraph node. An ordinary tool returns control to the model;
`consult_model`, declared with `return_direct=True`, terminates the nested
graph.

Progress instrumentation wraps the real `_execute_tool` boundaries, including
calls issued from this nested graph.

## 3. HITL action graph

```mermaid
flowchart TD
    S([START]) --> A[authorize_and_execute]
    A --> I{{interrupt}}
    I -->|reject / expired| F[record audit and finish]
    I -->|approve| R[revalidate identity, scope, evidence]
    R --> C[atomic execution claim]
    C --> X[execute idempotent action]
    X --> F
    F --> E([END])
```

LangGraph sees a single production node, `authorize_and_execute`. Its body
performs the Telegram user/chat check, TTL and evidence freshness checks,
validation, interrupt/resume, the idempotency claim and audit. No production
write-tool or `ActionDefinition` is registered today, so the graph exists as a
safe contour but does not itself change infrastructure.

## 4. Not separate nodes

- `init_request` runs outside the graph, at the Telegram/runtime boundary.
- `primary_model` is not a separate node.
- The evidence subgraph is still a single `collect_evidence` node using
  `asyncio.gather` internally.
- `respond` still concentrates a noticeable share of orchestration logic.
- `plan_context` is reachable as a plain function call from `collect_evidence`,
  so part of the mandatory collection wave executes outside its own node.

## 5. Known gaps in this topology

- `_NODE_PHASES` in `agent/progress.py` maps only the fourteen original nodes.
  `detect_language`, `understand_request`, `plan_context`, `clarify_request`
  and `execute_action` emit no progress phase, so the user sees no signal
  during the LLM understanding stage and the mandatory collection wave — the
  two slowest new stages of a turn.
- Deterministic data-path detection is duplicated:
  `_MANDATORY_INSPECTION_HINTS` in `agent/tools.py` and
  `explicit_dynamic_data_paths` in `agent/context_broker.py` implement the same
  intent, already disagree on at least one term, and both cover only English
  and Russian. Item 5 of the host passport migration plan calls for the first to
  be retired.

## 6. Sources

- [service.py](https://github.com/rainbow-goblin/nerdush-ai/blob/main/sources/nerdush/agent/service.py)
- [context_broker.py](https://github.com/rainbow-goblin/nerdush-ai/blob/main/sources/nerdush/agent/context_broker.py)
- [card.py](https://github.com/rainbow-goblin/nerdush-ai/blob/main/sources/nerdush/topology/card.py)
- [progress.py](https://github.com/rainbow-goblin/nerdush-ai/blob/main/sources/nerdush/agent/progress.py)
- [hitl.py](https://github.com/rainbow-goblin/nerdush-ai/blob/main/sources/nerdush/hitl.py)
- [host-passport-live-evidence.md](https://github.com/rainbow-goblin/nerdush-ai/blob/main/sources/docs/host-passport-live-evidence.md)
