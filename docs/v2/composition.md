# Nerdush AI V2 — common answer composition and validation

Status: implemented in Stage 9 on `v2-rebuild`; not a running V2 bot.
All paths below are relative to the repository root. No V1 runtime is imported.

## 1. Component map

| Component / code | Responsibility |
|---|---|
| `src/nerdush/contracts/composition.py` | Immutable answer, candidate, material, receipt, model-task and validation values; provider ABI. |
| `src/nerdush/evidence/material.py` | Read complete retained provenance closure; preserve raw objects and context classes. |
| `src/nerdush/prompting/assembler.py` | The one A/B/C/D/E/F assembler; candidate-specific input preflight. |
| `src/nerdush/models/answer.py` | Configured candidates, known-failure retry, timeout, call accounting and durable scoped operation claims. |
| `src/nerdush/turn/composition.py` | Common composer, exact request checks, deterministic/model choice, retained draft receipt. |
| `src/nerdush/turn/answer_rendering.py` | Exact registered action outputs, complete table rendering, schema checks and source/coverage validation. |
| `src/nerdush/turn/validation.py` | Common integrity checks and separate semantic review invocation. |
| `src/nerdush/turn/graph.py` | Existing phase scheduling, total budgets, repair limit, plan deadline, accepted-outcome commit. |
| `src/nerdush/app/composition.py` | Explicit service construction; no implicit credentials, provider discovery or startup. |
| `config/v2/composition.json` | Stable instructions, language strings, output bindings, candidate declarations, journal timeout. |

Stage 9 changes no graph edges and creates no alternative route. Execution
engines still return `ExecutionResult`. They do not produce canonical assistant
history or invoke this composer themselves.

## 2. Exact composition sequence

1. The graph passes original input, immutable plan, completed execution, attempt,
   remaining model allowance, operation key and (only for repair) the preceding
   draft and its bound validation feedback.
2. The composer verifies turn/plan/input authority, repair identity and ceilings.
   The material loader checks execution invariants, then reads every referenced
   artifact needed by live evidence, actions, knowledge, retrieved memory and style.
3. Collection receipts lead to full pages; evidence indexes lead to projections
   and merged outputs; action receipts lead to the exact registered action result.
   Scope, schema/digest, current-plan action binding, requirement/key binding and
   cycles are checked. Historical receipts do not gain current-plan authority.
4. The full `AnswerMaterial` is retained using an immutable operation binding.
   Missing/corrupt storage fails the phase; it is not silently omitted.
5. Clarification, failed/cancelled execution, strict incomplete-evidence failure,
   provenance and action answers use deterministic code. Action output requires
   either a registered `AnswerDocument` renderer or an explicit schema/language/
   JSON-pointer text binding. No generic `payload['text']` assumption is made.
6. Other engines may call their exact plain model profile. One call is reserved
   for subsequent review. With fewer than two calls remaining, the composer
   returns an honest localized failure instead of producing unreviewed prose.
7. Every candidate gets complete authorized context and a new token preflight.
   A candidate that cannot fit is skipped without making a provider call. No
   rows, targets, strings or evidence obligations are silently clipped.
8. A structured `AnswerDocument` is rendered into an `AnswerDraft`. A malformed
   provider envelope/JSON becomes a deterministic failure. A structurally valid
   model document with an invalid shape/source/coverage remains an unaccepted
   draft for common validation and bounded repair; it is not delivery output.
9. A retained `CompositionReceipt`, attached to the draft, binds the original
   request, policy, complete material, structured document, body digest and model
   attempt receipts. It supports validation after service reconstruction.

The artifact attachment is an internal evidence handle, not permission for a
transport to send a raw receipt or an entire prompt to a user. Attachment delivery
policy remains the transport owner's responsibility.

## 3. Tables, structured output and evidence

`AnswerDocument` contains language, outcome, prose, root-source citations, exact
covered/gap requirement IDs and optional table or structured-source selections.
It does not contain arbitrary model-generated table rows.

`TableOutputBinding` declares a registered source schema, its full row-array
pointer and named column pointers. With `include_all_rows=true`, the selected
source set must equal all eligible retained datasets of the configured schema
and columns. For actions, eligibility uses final action outputs; otherwise it
uses complete tool outputs and typed knowledge datasets. Every row from each
selected array is rendered in code, including the final row. A model cannot
select a nested subset, omit a second dataset or silently remap a column.
Even when all-row output is not required, this implementation never truncates
rows within a selected array. More elaborate joins/ranking should be registered
deterministic reducers producing an explicit typed dataset.

Structured output selects a retained object and validates it through the Runtime
Catalog's schema. The final text is canonical JSON without a prose footer. Stage 9
does not generate arbitrary new domain-structured objects; a domain renderer or
reducer supplies them. Partial structured answers are rejected unless a future
explicit output contract can disclose their gaps. Text/report/table partial
answers include the configured incomplete-result notice and missing requirement IDs.

Source citations must refer to available execution/history/knowledge roots.
Style references are not factual citations. Covered live obligations require
their actual raw observation references; historical data or RAG cannot substitute
for those obligations. Exact references remain in the draft and receipt; ordinary
text shows a source count rather than exposing artifact hashes.

Coverage uses the plan's exact target/path/window requirements and acceptable
statuses. Freshness follows the existing plan policy **at execution completion**
(`EvidenceBundle.as_of`), not a newly invented validation-time deadline. A future
policy requiring a fresh recheck must be implemented in planning/execution, not
silently introduced by the answer renderer. Complete answers cannot conceal a
failed mandatory step or an incomplete execution result.

## 4. One prompt assembler and the Stage 10 boundary

| Block | Implemented representation |
|---|---|
| A | Configured static instructions; lineage includes both version and actual content digest. |
| B | Empty tool surface for final composition/review. |
| C | Full canonical JSON of the retained frozen stable catalog. |
| D | Exact canonical memory pairs; no repair drafts or tool transcripts. |
| E | Exact current user text. |
| F | Typed untrusted live/knowledge/memory/style data, evidence and output contract, purpose, draft/repair feedback. |

The stable-catalog check now compares the actual `JsonObject.fingerprint()` to
the retained reference, matching Stage 8 storage semantics. The former comparison
of a plain string hash with a typed-object hash could never validate that stored C.

The full retained closure is read before model packing. Duplicate page/wrapper
envelopes are omitted from the model view when their complete merged output exists;
full typed outputs and all projection fragments remain. Original evidence is
unchanged and always retrievable. This is structural deduplication, not semantic
summarization or a collection cap. If that representation is still too large,
candidate overflow produces a truthful failure; automatic summarization is not
implemented in this checkpoint.

Candidate token counters must cover the actual provider wire request plus response
schema, or return a documented conservative upper bound. There is no assumed
characters-per-token approximation. Input and output ceilings are rechecked for
each candidate. A candidate cannot silently reduce the plan's output allowance.

Stage 10 implements the [memory producer](memory.md): L1/L2/L3 persistence, rollover,
archive completion, transactional commit/outbox and cache metrics. It feeds
this assembler; no second one is introduced. The same logical A–D prefix
is preserved across composition and review with the same candidate; actual
provider wire caching is adapter-specific and no cache-hit percentage is promised.

## 5. Candidate selection, budgets and restart behavior

Profiles are keyed by `(profile_class, consultation_level)`. Candidates are an
explicit ordered list with provider/model identity, context/input/output ceilings,
timeout and known-failure attempt count. E2/E3/E4 remain separate exact profiles;
there is no committee invented by this implementation and no hidden downgrade.

Every attempted provider call consumes one call, including failed/invalid/unknown
responses. Provider-reported token/cache usage is retained; absent measurements
stay `None`. Infrastructure tool proposals, wrong provider identity, free-text
alternate envelopes, wrong response schema and reported over-budget token usage
are rejected. The final-answer ABI has no infrastructure tool execution port.
Current shipped planning policies use plain profiles. Tool-enabled answer-phase
profiles are not supported and fail closed; adding agentic execution belongs to
its authorized engine, not the final composer.

Only an explicit adapter `RetryableModelFailure` permits another configured attempt
or candidate. A timeout/network uncertainty does not trigger blind failover.
Cancellation/crash leaves a durable unknown claim requiring reconciliation.
Completed results replay without another provider call, including after service
reconstruction. Replayed usage is the same logical debit so an uncommitted graph
transition can account it correctly. Conflicting policy/input on the same key is
rejected. This is a local SQLite journal, not a distributed lease or a claim of
exactly-once provider execution/billing. Provider SDK retries must be disabled.

No real provider is selected implicitly. The shipped `profiles` list is empty;
composition therefore returns a controlled unavailable-profile failure until
explicit candidates and `AnswerProviderPort` clients are wired. Concrete provider
SDK clients, credentials and live capability migration remain integration work.

## 6. Common validation and repair

The graph now awaits `ValidationPort.validate(OutcomeValidationRequest)` and
accounts `OutcomeValidationResponse.used` in the same per-turn budget as execution
and composition. The seven graph nodes and all prior 52 wire schemas are unchanged.
There is no compatibility path retaining the old synchronous validator signature.

Validation proceeds in this order:

1. Exact turn/scope/plan/execution/language and composition-receipt identity.
2. Original request, current policy, attempt, material digest and retained-reference
   integrity; reload the material closure to detect missing/corrupted artifacts.
3. Current plan coverage, evidence time, actual root citations and document binding.
4. Re-render the document and compare exact text, shape, registered schema/columns,
   source set, full rows, gap disclosure and configured internal-envelope markers.
5. For deterministic output, recompute the expected action/provenance/clarification/
   failure document. No model is called for deterministic validation.
6. For model output, verify the recorded response/document/task identity. Then make
   a separate review invocation using the exact authorized profile/level, complete
   material and exact draft digest. Review checks support, contradictions, scope,
   relevance, natural-language output language, missing data and misleading claims.
7. Persist a validation audit with verdict, review attempt receipts and call usage.
   Accept only the exact validated draft. Unavailable/incorrectly bound review is
   a rejection, never an implicit acceptance.

A separate invocation is not necessarily a different model/provider. Semantic
review is fallible; hashes and strict schemas establish binding/integrity, not
truth. The tests prove orchestration and rejection behavior with controlled model
adapters, not live-model factual accuracy or prompt-injection resistance.

Repair goes only to `compose_answer`. It includes the prior draft and actionable
feedback and consumes remaining total calls. It cannot reroute, recollect, repeat
actions, increase a consultation level or reset the budget. If insufficient calls
remain, an honest deterministic failure can be validated and committed. Otherwise
repair exhaustion/rejection ends without canonical commit. Only the final accepted
user/assistant pair is handed to memory.

## 7. Extensions and explicit limits

New provider integrations implement `count_input` and asynchronous `complete`,
honor cancellation and expose actual usage. New domain text/table/structured
outputs register typed schemas and renderers/bindings; they do not add route-name
branches. New tools, actions and NLP datasets continue through the Runtime Catalog.
Optional RAG retains the existing knowledge/source authority separation.

Raw artifacts, prompts and material currently reside in memory during assembly;
large-object streaming, safe semantic packing and distributed operation recovery
are not implemented. No truncation threshold was substituted for these mechanisms.
Live provider/network evaluation, user-facing attachment delivery, transport integration and V1 behavioral parity remain later gates.
Durable chat memory is implemented in Stage 10.
