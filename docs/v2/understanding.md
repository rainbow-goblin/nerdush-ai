# Nerdush AI V2 — Understanding Plane

Stage 4 of the implementation plan. This is **meaning resolution**, not a running
bot, an execution graph or a PlanCompiler. V1 entry points remain unchanged.

## 1. Authority and result

The public service is `turn/understanding.py::UnderstandingService`.
`resolve()` implements the existing UnderstandingPort shape and returns one
`IntentResolution`. `understand()` additionally exposes the referenced
`UDAnalysis` and whether adaptive understanding was used. `analyze()` is
available when an upstream caller already needs the canonical analysis;
passing that analysis to `resolve()` never parses again.

Both deterministic and adaptive paths produce the same canonical intent
contract. Neither can execute an action, call a collector, fetch evidence,
invoke Context Broker, choose an executor/model profile, authorize a mutation,
assemble an answer prompt or persist a turn.

Runtime Catalog remains the one resource authority. This stage reads its
registered schemas, actions, datasets, data paths and freshness policies.
Compiled grammar is a derived artifact, not a second action registry.

## 2. Startup and readiness

The explicit composition seam is
`app/understanding.py::prepare_understanding()`:

1. Compare the catalog's linguistic-policy revision with LinguisticSettings.
2. Construct a StanzaPool with an explicit, caller-owned model directory.
3. Prepare the pool in a worker thread. Check the installed Stanza version;
   fingerprint resources.json and model bytes; open every required processor
   for every configured language; run representative warm-up phrases.
4. Load and verify a compiled catalog, or compile and self-match every source
   phrase before replacing the cache file.
5. Construct each language's combined action/evidence GrammarFrameMatcher.
6. Return the service only after all of these steps succeed.

There is no partial-ready service. A failed candidate does not mutate a
previously returned service. This is a preparation seam, **not** a new
publication store, health endpoint, hot-reload loop or graph lifecycle.

`StanzaPool.prepare()` is locked and idempotent. Pipelines stay in that Python
process; requests reuse them. Each language pipeline has an inference lock.
Different languages have separate pipeline objects. A fresh Python process
must prepare again; a disk compilation cache is not an in-memory model cache.

`config/v2/linguistics.json` pins Stanza/resources 1.14.0, five language
packages/processors, reviewed RU/HE lemma corrections, representative preheat,
language/adaptive confidence floors and the adaptive timeout.
PyTorch remains **4 intra-op / 1 inter-op** threads, configured once before
parallel work. A conflicting or late thread policy fails explicitly.

Downloads are never attempted by request handling or pool preparation.
`scripts/prepare_v2_nlp_models.py` is an explicit development/CI provisioning
command. It is not called from a bot startup entry point in this stage.

## 3. Per-turn order and conditions

### Input binding and canonical identities

1. Reject a TurnInput whose catalog fingerprint differs from the service's
   immutable catalog generation.
2. Verify the MemorySnapshot scope and digest against TurnInput.
3. Obtain a scope-bound EntitySnapshot through the injected identity port.
   No infrastructure source, credential or live client is accessed here.
4. Normalize bidi/format controls, and Hebrew diacritics where applicable,
   identically to the parser. Exact bounded aliases are resolved against the
   snapshot. Longest overlapping aliases win; ambiguous aliases remain
   ambiguous and are never arbitrarily chosen.
5. Protect uniquely resolved entities with stable parser markers. Keep the
   canonical TargetRef separately. A real hostname is not treated as a free
   language-model-generated string.
6. Validate explicit intake directives and any supplied prior intent.
   A prior intent must be in the same scope and identify the last canonical
   memory turn. Stage 10 typed snapshots validate its exact digest against the
   persisted `MemoryDynamics.last_intent`, including after zero-overlap rollover.
   The graph supplies this canonical parent and rejects a conflicting caller parent. Output/delegation directives are typed inputs; this stage
   does not invent a second regex command parser.

Mentioned identities are candidate references, not automatically requested
execution scope. The accepted intent keeps targets selected by reviewed UD,
explicit requirements or validated adaptive meaning. Removed or changed
parent identities are not silently renewed by a follow-up.

Only `TurnInput.user_text` is NLP input. `quoted_context` remains separate
untrusted data; it cannot become a deterministic command.

Unsupported languages and low-confidence language selection return explicit
clarification states before parsing or model classification.

### One UD analysis and one matcher

7. Perform one parse of the protected text, off the event loop. Convert the
   parser document to immutable UDAnalysis with sentence-local token indices,
   dependency heads, morphology and offsets into the **normalized/protected**
   text. The original input is separately bound by its digest.
8. If an analysis was supplied, verify turn ID, input digest, language,
   parser revision and analyzed-text digest. Do not reparse it.
9. Build fixed-slot bindings only from verified canonical identities, matching
   the slot's entity type and entity/collection kind. Reject split/colliding
   protected markers.
10. Invoke one combined GrammarFrameMatcher for the language. Both action and
    evidence datasets consume this same UD document.

Action rules use full-utterance coverage, reviewed polarity and extra-content/
predicate guards. A matched substring of “show A and reboot it” is not enough.
Multiple source variants producing the same action and arguments deduplicate.
Multi-asset placeholder order remains bound to its authored surface roles.

Evidence rules are compiled dependency subgraphs. Their root may be embedded
in a larger sentence, but internal UD relations must hold. Mapped evidence
nodes must belong to the same original UD clause/sentence. Polarity is checked
within that clause, not by scanning an unrelated neighboring clause.
This is **not** the old independent raw-text/raw-lemma topic detector.

### Evidence obligations and deterministic resolution

11. Validate extracted action arguments with the actual registered input
    model, not only its descriptive JSON Schema.
12. Convert registered action/evidence paths into obligations keyed by
    **canonical target + data path + window**. Registered freshness policy
    supplies the live-data TTL. Existing stronger explicit requirements are
    retained. An entity path cannot silently bind to a collection target.
13. An evidence match with one verified target in its UD clause binds to
    that target. Without a unique scope, retain the path as unresolved;
    do not guess a Cartesian product of all mentioned hosts and paths.
14. Return clarification on an ambiguous alias or recognized but unverified
    asset. Do not ask a classifier to guess a canonical identity.
15. A unique fully matched action without pending evidence scope resolves
    deterministically. No adaptive call is made. Explicit E2/E3/E4 changes
    the meaning to consultation while retaining evidence obligations.

The result is only an ActionRequest, not Action DSL execution. Evidence
requirements are not claims that observations have already been collected.

### Structured adaptive fallback

16. If meaning remains insufficient, call the injected AdaptiveUnderstandingPort
    once, under the configured timeout. When absent, return an explicit
    unsupported/ambiguous clarification rather than silently using conversation.
17. Supply the current turn, memory/prior intent, canonical UDAnalysis, action
    candidates, mandatory obligations, pending paths, allowed canonical target
    IDs, descriptive action input schemas and registered data paths.
18. `models/understanding.py::StructuredUnderstanding` constructs a typed
    prompt with an **empty-only tool surface** and requires strict JSON with
    the explicit supported schema ID. Its client port returns text; no
    provider SDK, model-profile selection or tool execution is introduced here.
19. Validate model output before accepting it:

    - Unknown fields, tool calls, executor choices and unsupported schemas fail.
    - Unresolved meaning or low confidence becomes clarification.
    - Unknown target IDs, data paths, actions, input schemas or asset types fail.
    - An action rejected by normative UD guards cannot be restored by a guess.
    - UD/explicit evidence cannot be erased or downgraded to conversation.
    - Every pending path needs an explicit canonical target binding.
    - A follow-up needs a verified parent. A standalone turn cannot silently
      inherit an unmentioned target from an old turn.
    - Explicit output/consultation directives override model suggestions.

20. Accept model-derived additions atomically. A later validation failure
    cannot leave partially added model obligations in the returned intent.
    Errors become explicit failed/clarification outcomes. Cancellation
    propagates; it is not converted into another model attempt.

The structured fallback receives enough metadata to describe meaning, not
handler bindings, tool surfaces or execution recipes. The eventual PlanCompiler
must still enforce plan authority and all execution invariants.

## 4. Extending NLP without another router

Register an action and its strict FrozenValue argument schema through the
Stage 3 capability framework. Add all required language datasets, or add an
evidence group with data paths. No top-level switch/case or raw-keyword
evidence side channel is required.

Guarded properties have a schema annotation:

```python
host: Identifier = Field(json_schema_extra={
    "x-nerdush-slot": {
        "kind": "asset_ref",
        "entity_type": "host",
        "max_tokens": 1,
    },
})
```

Kinds are `asset_ref`, `asset_selector` and `text`.
Identity slots must have string schemas; they are never filled without a
verified fixed binding. Generic text placeholders are validated by the input
model; arbitrary strings are not implicitly coerced into numbers or dates.
Adaptive output can supply other types only through the same strict schema.

Stage 7 aligns identity argument serialization with planning and Action DSL.
When a string identity field explicitly declares `x-nerdush-bind.source` as
`target_id`, a verified UD target is serialized as that target ID. With
`canonical_name` or no explicit identity binding, its canonical name is used.
The adaptive path checks the identical schema-declared form against its already
allowed canonical targets. This happens after the shared UD match and adds no
text/lemma detector or second parse. Object selector bindings remain outside
the NLP string identity-slot contract.

Slot names are dataset-qualified inside the combined matcher. An unrelated
dataset's slot cannot borrow another dataset's identity binding by sharing a
short name such as `host`.

Compilation uses the same parser configuration, normalizations and lemma
corrections as requests. Every compiled rule must match the analysis of its
source phrase or the entire candidate fails.

## 5. Cache and source identity

The compilation fingerprint binds compiler revision, parser/model/settings
revision, catalog NLP input digest and explicit code revision. The catalog's
NLP digest includes datasets, schemas, actions, data paths, data types and
freshness policies. Parser revision includes actual model-file hashes.

The JSON cache contains a complete typed catalog and checksum. Loading checks
checksum, inputs, language coverage, rule inventory, source phrases, protected
templates and frame structure. Failed or obsolete caches rebuild. A failed
compile leaves the previous complete file untouched; publication uses a
same-directory temporary file and atomic replacement.

This is corruption/version protection, not authentication of a file written
by an attacker with the same filesystem access. No pickle is loaded.
Logs expose cache hit/miss/readiness and language readiness, not credentials.

## 6. Files and ownership

All source paths below are relative to `src/nerdush/`.

| File | Responsibility |
|---|---|
| `contracts/understanding.py` | Typed configuration, scoped identities, explicit directives, adaptive request/response, compiled catalog and ports. |
| `nlp/linguistic_backend.py` | Reviewed Stanza adapter, normalization, lemma corrections and one-time PyTorch policy. |
| `nlp/stanza.py` | Retained warm pipelines, model-byte fingerprinting and language inference locks. |
| `nlp/analysis.py` | Parser document → canonical UDAnalysis → shared matcher token view. |
| `nlp/entities.py` | Exact scoped aliases, ambiguity and protected identity markers. |
| `nlp/grammar_frames.py` | V5 frame compilation and indexed UD matching. |
| `nlp/catalog.py` | Dataset/schema inputs, compilation, self-match, cache verification and atomic write. |
| `turn/understanding.py` | One understanding decision, evidence bindings and fallback validation. |
| `models/understanding.py` | Provider-neutral tool-free structured classification adapter. |
| `app/understanding.py` | Explicit preparation/composition seam; no runtime entry-point switch. |

The Stanza backend and v5 matcher originate in the reviewed V1 baseline.
They are owned V2 modules now, with **no V1 imports**. Changes include explicit
sentence metadata, shared canonical UD conversion, guarded role order,
embedded relational evidence matching and clause-bound evidence polarity.
The old NlpRouter, graph and raw-lemma evidence detector were not copied.

## 7. Verification

Fast tests use controlled UD documents and spy-only capability handlers.
They cover all five languages at the service boundary, one-analysis/one-matcher
behavior, identity ambiguity, evidence preservation, scope guards, follow-ups,
timeouts, schema closure, warm-up and cache atomicity. They do not impersonate
real Stanza accuracy.

The separate `V2 real Stanza understanding` workflow installs pinned CPU NLP
dependencies and provisions five real models on an ephemeral GitHub runner.
It has no “missing models → skip” path. Its report includes:

- 1,946 reviewed V1 action phrases plus 10 UD evidence phrases;
- compile-time self-match and independent reparse/self-match of all rules;
- six actions × five languages, additional EN/RU/HE/ES/PT regressions and
  adversarial requests;
- verified cache hit with zero compilation parses;
- one parse per service request;
- post-warm-up end-to-end median and nearest-rank p95 over 60 samples each
  for EN and RU, with gates of 250 ms median and 350 ms p95.

Timing is wall-clock latency on the runner, not a claim of deterministic
scheduling. The gate does not include model load/catalog build or silently
raise limits to accommodate a failure. CI measurements are evidence for that
runner, not a promise for every deployment.

The replay catalog's recipes and handlers are deliberately inert test
fixtures. Passing their NLP tests does not establish real monitoring action
execution. Source commit and Git blob hashes accompany the frozen phrase
corpus in `tests/fixtures/nlp/reviewed-actions.json`.

## 8. Boundaries still reserved for later stages

- No PlanCompiler or lifecycle graph (Stages 5/6).
- No engines, provider-specific chat adapter or real model call.
- No domain capability/executor migration, internal fan-out or collector calls.
- No L1/L2/L3 persistence, model-prefix assembly or RAG retrieval.
- No Telegram wiring, approval execution, Docker build, deploy or restart.
- No language detection service: intake supplies language and confidence.
- No free-form inventory discovery: canonical aliases come from an injected
  scoped snapshot. Inventory-backed adapters are a later integration concern.
- No automatic interpretation of arbitrary temporal language. An explicit
  evidence window is preserved; new temporal slot semantics need registered
  schemas/datasets and regression tests.

These are delivery boundaries, not silent fallback to V1. Stop after Stage 4
verification and report; Stage 5 requires the user's next authorization.
