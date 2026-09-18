# Nerdush AI V2 — Runtime Catalog and capability registration

Status: implemented Stage 3, on `v2-rebuild`. Not connected to a bot entry point.
Source baseline: Stage 2, commit `73aacfa4d3fd849fa2b276d64593ca40a425453a`.

## 1. Purpose and scope

The catalog is the validated inventory of what the application can do. It does
not decide what a user meant, select an execution route, call a model, fetch
infrastructure data, or execute an action. Those responsibilities stay in the
owners established by the architecture and contract stages.

This stage gives those future consumers one coherent generation of declarations,
schema validators and explicitly registered executable bindings. A capability
can contribute another tool, data path, collector, function, action, NLP dataset
or RAG collection without modifying a top-level turn graph.

Registration is explicit monorepo composition, not a Python plugin ecosystem.
There is no entry-point scanning, import string, dynamic module loader, automatic
directory scan or remote schema resolver. Capability code is trusted repository
code, not an isolated security sandbox.

## 2. Source map

All paths below are relative to the repository root.

| File | Component and responsibility |
|---|---|
| `src/nerdush/contracts/catalog_resources.py` | Portable, strict, immutable resource declarations and local invariants. |
| `src/nerdush/contracts/runtime_catalog.py` | Full manifest, generation identity and derived planning snapshot. |
| `src/nerdush/contracts/catalog.py` | Existing compact Stage 2 planning projection; its wire schema is unchanged. |
| `src/nerdush/contracts/codec.py` | Closed wire dispatch, including the full manifest. |
| `src/nerdush/capabilities/registration.py` | Explicit capability/schema/handler bindings, discovery and JSON dataset decoding. |
| `src/nerdush/capabilities/compiler.py` | Global names, dependencies, policies, action recipes and NLP authoring checks. |
| `src/nerdush/capabilities/runtime.py` | Immutable metadata indexes, payload validation, model surface and permission lookups. |
| `src/nerdush/capabilities/publication.py` | Process-local atomic generation publication with compare-and-swap. |
| `src/nerdush/app/catalog.py` | Composition seam: prepare a complete candidate and then publish it. |
| `tests/catalog/fixtures.py` | Complete synthetic registration, with five-language datasets and handlers that fail if called. |
| `tests/catalog/test_registration.py` | Explicit registration, schema binding and payload validation tests. |
| `tests/catalog/test_validation.py` | Invalid references, policies, cycles, actions and NLP resources. |
| `tests/catalog/test_runtime.py` | Immutability, identities, visibility and extension without base-capability edits. |
| `tests/catalog/test_publication.py` | Failed builds, stale publishers, retained readers and concurrent publication. |

The generic compiler lives in `capabilities`, where domain contributions are
assembled and validated. Action recipes are declarations here; the eventual
generic **execution** machinery still belongs in `actions`. Dependency rules
and third-party allowlists were not expanded. Only contracts import Pydantic.

## 3. What a capability declares

`CapabilityRegistration` contains a `CapabilityResources`, a tuple of
`SchemaBinding` values and a tuple of `HandlerBinding` values. Each capability
has an ID, revision, supported engine families and explicit direct `requires`
dependencies. Dependency cycles are rejected.

| Resource | Required meaning and checks |
|---|---|
| Schema | Stable reference and a concrete strict/frozen/closed `FrozenValue` model. JSON Schema is derived from the supplied model; payload validation uses that same model. |
| Handler | Explicit Python callable plus ID, kind (`tool`, `function`, `retrieval`), input/output schema references and revision. No handler is invoked during compilation. |
| Permission | Named permission and declared read/mutate effect. This is a policy declaration, not an actor grant. |
| Retry policy | Positive attempt limit, ordered backoff bounds and explicit retryable error codes. Non-idempotent tools cannot use a multi-attempt policy. |
| Freshness policy | Positive maximum age and cacheability; no refresh task runs in this stage. |
| Tool | Handler and schema references, effect, idempotency, permissions, retry/timeout/lane metadata, model visibility and internal tool dependencies. |
| Data type | A type ID bound to a registered payload schema. |
| Data path | Canonical path ID, type, freshness policy and entity/collection scope. |
| Collector | Hidden read-only tool and the canonical paths it can supply. Every declared data path must have at least one registered provider. |
| Function | Named ordinary function, reducer or renderer with a matching function handler and input/output schemas. Functions are intended for local deterministic transformations, not concealed service calls. |
| Action | Typed, topologically ordered deterministic recipe; explicit input/output schemas, result step, data paths and NLP eligibility. |
| NLP dataset | Group/language/kind, phrases, action or evidence outputs and optional evidence slot schema. |
| RAG collection | Read-only retrieval handler, input/output schemas, explicit access/freshness/retry/timeout policies, knowledge authority and `untrusted_data` trust. |

Each resource category has its own global ID namespace and one declaring owner.
The same string may name different categories; duplicate IDs within one category
are rejected, even if the duplicate declarations are identical. Cross-capability
references require an explicit direct dependency on the referenced owner.

Schema and handler metadata cannot claim a different signature from their
supplied bindings. Mutable schema fields and mutable nested Pydantic models
are rejected. Schema registration does not import classes named by a document.
Custom validators and callable implementations remain trusted monorepo code.

## 4. Actual build and publication sequence

1. The composition root explicitly imports capability modules and supplies a
   nonempty tuple of registrations plus `CatalogBuildPolicy`. At this checkpoint,
   only synthetic test composition exists; there is no startup-wide registry.
2. `discover()` checks registration types and capability ID uniqueness, then
   orders registrations by ID. It does not scan the filesystem or import code.
3. `declaration()` derives schema and handler metadata from their bindings.
   The compiler sorts resource collections by resource ID and normalizes
   capability engine/dependency ordering. Action step order and phrase order
   remain meaningful authoring inputs.
4. The compiler builds candidate-local indexes. It rejects duplicate resource
   IDs, unknown capability dependencies, unknown resource references and
   cross-owner references missing an explicit dependency.
5. It validates handler signatures, permissions/effects, retry safety, hidden
   collectors, data providers, model engine surfaces and read-only retrieval.
   Capability, internal-tool and nested-action cycles are rejected.
6. It checks action recipes and NLP declarations as detailed below. No tool,
   model, retriever or parser runs, and no runtime store is changed.
7. A `RuntimeCatalogManifest` and its derived planning snapshot are created.
   The snapshot revision hashes the complete normalized metadata and build
   policy. `RuntimeCatalog` pairs that manifest with immutable indexes and the
   explicit schema/handler bindings from the same candidate.
8. `CatalogStore.publish(candidate, expected_digest=...)` acquires a short
   process-local lock and compares the caller's expected previous generation.
   It replaces a single catalog reference only on a match. Candidate compilation
   happens outside this lock, through `prepare_catalog()`.

At first startup the expected digest is `None`; reading before publication raises
`CatalogNotReady`. On replacement the caller provides the previous fingerprint.
A stale publisher receives `CatalogConflict`; it does not overwrite newer work.
An identical fingerprint is idempotent and retains the current object.

Existing readers keep their immutable generation after a new one is published.
A future turn must capture one catalog at intake and retain it throughout that
turn, not call `store.read()` independently at every phase. That lifecycle is
not implemented here. Publication is process-local, not a distributed transaction
or a persistent catalog cache. Process restart requires constructing a generation.

## 5. Data providers and extension without core edits

A path is declared once by its owning capability. Collectors independently
declare the paths they provide. There is no reverse list of collector IDs inside
the path declaration. `collectors_for(path_id)` returns all registered providers
in deterministic ID order.

For example, an `extension` capability can depend on `monitoring`, register
another hidden collector for `monitoring.host_state`, and leave the monitoring
capability byte-for-byte unchanged. The compiler verifies both the dependency
and the referenced path. It does not require a circular dependency from
monitoring back to extension. The test suite exercises this exact case.

Several providers for one path are permitted. Choosing the preferred provider,
merging observations, deduplication, target coverage and per-source failures
remain acquisition/evidence responsibilities. The catalog does not silently pick
the first provider or equate declared availability with successful collection.
Runtime extraction/projectors must still validate observations against the data
type schema; registration alone cannot prove that a collector returns true data.

## 6. Deterministic action recipe checks

An `ActionSpec` has input/output schema IDs, ordered `ActionStepSpec` declarations
and one result step. Supported operations reference a tool, collector, ordinary
function, reducer, renderer or another action. There is no Python expression,
arbitrary template evaluator or hidden model step in this recipe format.

Arguments identify exactly one source: an input slot, an earlier step output,
or canonical JSON literal. A step-output reference must also declare that step
as an explicit dependency. Duplicate IDs, forward dependencies, self-dependencies
and a missing result step are rejected. Nested action dependency cycles are
checked across the entire catalog.

Compilation verifies each referenced binding, function kind, target schema,
required/unknown argument names, slot names and nested field/index addressability
in generated schemas. The result step's schema must equal the declared action
output schema. If all arguments of a step are literals, the complete input is
validated immediately with the registered model.

This is structural recipe validation, not execution or a complete static type
system. Optional fields may be absent at runtime, arrays may be shorter than an
addressed index, and mixed/dynamic argument values still need full schema
validation immediately before invocation. Custom validators and semantic data
compatibility cannot be proved from a schema path. The future action/tool
executor must enforce these checks and the plan's permissions; this stage does
not claim a callable implementation is pure just because it is registered as a
reducer or renderer.

## 7. NLP registration and the UD boundary

`CatalogBuildPolicy` explicitly lists required languages and a linguistic revision.
The grammar schema remains `nerdush-ud-grammar-frame/v5`. The five-language fixture
uses en/es/he/pt/ru. Required languages are policy, not hard-coded by the generic
registry. Each dataset group must cover exactly the configured set, with consistent
action/evidence outputs across translations. Every NLP-enabled action needs a
dataset for every required language; internal actions may opt out explicitly.

Action dataset placeholders are checked against the action input schema. Evidence
datasets can declare an explicit slot schema but cannot select an action.
Required slots must be present in every phrase; unknown names, format expressions
and conversion syntax are rejected. Duplicate action/language datasets and an
identical phrase assigned to different actions in one language are rejected.
These checks concern authoring structure, not grammatical equivalence or recall.

`dataset_from_json()` decodes explicitly supplied resource content using strict
JSON. It does not discover arbitrary files, execute templates or perform language
matching. Dataset decoding is not the NLP detector.

**This stage does not compile Stanza UD frames, provision models or warm pipelines.**
Its `nlp_catalog_digest` fingerprints the linguistic inputs for that later build:
linguistic revision, grammar schema, languages, schemas, actions, types, paths,
freshness and datasets. It is not proof of a ready compiled grammar artifact.
When the NLP stage is authorized, action and evidence rules must use the one
normative Stanza UD pipeline and shared GrammarFrameMatcher. A separate raw-text
or raw-lemma evidence mechanism must not be introduced.

## 8. Model tool surface, internal collection and RAG

`visible_tools(engine, granted_permissions)` returns a stable ID-sorted tuple of
model-visible tools allowed by the declared engine and supplied immutable grant
set. Conversation, clarification and provenance cannot have infrastructure tools
in their model surface. Each tool's model engine set must be supported by its owner.

Internal collectors remain in the full catalog even when absent from the model
surface. Visibility filtering does not truncate raw data, remove providers,
limit internal fan-out or spend a model tool-call budget. No collection is
performed in this stage, so concurrency, deadlines and cancellation are metadata
for future executors, not working scheduling behavior.

High-level tools declare internal tool dependencies. Their permissions must cover
their dependencies and their declared effect cannot conceal a mutation.
`required_permissions()` computes the transitive declaration closure for tools,
collectors and nested actions. This is not authorization: the future planner and
executor must bind actor grants, plan permissions and any approval requirements.
Looking up a handler is never itself permission to invoke it.

RAG collections are registered read-only knowledge sources with explicit trust
and authority. Retrieval stays optional and plan-driven; no collection is queried
merely because it is registered. Documentation, historical records and style data
remain distinct from fresh live evidence. The registry does not create a vector
database, index documents, enforce backend ACLs or pack model context yet.

## 9. Fingerprint and wire semantics

The full portable manifest has schema ID `nerdush.runtime-catalog/v2`. It carries
metadata, not Python callables. The original `nerdush.runtime-catalog/v1` snapshot
is retained as a derived compact planning view, avoiding changes to Stage 2 ports.
Its revision hashes **all** full resources and build policy. Its fingerprint is
the one `RuntimeCatalog.fingerprint` returns for future `TurnInput.catalog_digest`,
`TurnPlan.catalog_digest` and publication compare-and-swap.

The manifest has its own ordinary wire fingerprint; do not confuse that with
the planning/catalog generation fingerprint. Consumers should use the runtime
property or `manifest.summary.fingerprint()` when identifying a generation.
The constructor rejects a summary that does not match full metadata.

Input changes affecting tools, policies, handlers, schemas, actions, datasets or
retrieval invalidate the full identity. Capability/resource registration order is
normalized; changing meaningful ordered fields still changes identity.

`code_revision`, capability revisions, handler revisions and `linguistic_revision`
are explicit version inputs. Python bytecode, closures, client connections and
validator implementation bodies are not introspected or hashed. The composition
root must supply a revision identifying the actual code/model resources and bump
it when semantics change. Reusing metadata revisions for different code is not
a supported hot-swap mechanism; an identical generation intentionally preserves
existing bindings. Digests are consistency identities, not signatures or ACLs.

Wire decoding checks contract shape and projection coherence, but does not create
an executable runtime registry from received metadata. Only explicit local
bindings and full `RuntimeCatalog` compilation can produce a publishable candidate.

## 10. How to add an extension

1. Place domain code/resources under `src/nerdush/capabilities/<domain>/` when the
   corresponding implementation stage is authorized. Do not import V1 packages.
2. Define strict/frozen payload models and bind explicit schema references.
3. Supply explicit callable handler bindings with accurate kind, schema and revision.
4. Declare resources, permissions, retry/freshness policy and direct capability
   dependencies. Add every required NLP translation for NLP-enabled actions.
5. Register the capability explicitly in composition. Do not modify a turn graph
   or add routing logic to registration.
6. Compile in isolated tests. Include invalid-reference, permissions, schema,
   language coverage and extension tests before any runtime wiring.
7. Publish only a fully compiled candidate using the previous expected identity.

`tests/catalog/fixtures.py` is a complete working example for this API, including
schemas, handlers, an internal collector, a model-visible aggregator, a reducer,
renderer, deterministic action, action/evidence datasets and a RAG collection.
It is deliberately synthetic and must not be mistaken for a migrated V1 domain.

## 11. Verification and stop boundary

The existing architecture gate and contract gates apply. Catalog tests additionally
prove startup rejection, unused/unknown handlers, ID uniqueness, declared
dependencies, cycles, permission/retry policies, dataset completeness, schema
validation, model/internal surface separation, immutable generations and atomic
publication under concurrent readers/writers.

No model or handler executes during compilation. No Stanza, network service,
Redis, credentials, runtime data or container is needed by these tests.
There are no new dependencies beyond the pinned Stage 2 Pydantic stack.

Stop after the Stage 3 report. Do not prepare Stage 4, switch runtime, merge to
main, deploy or implement additional owners without explicit user permission.
