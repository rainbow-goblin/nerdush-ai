# Nerdush AI V2 — knowledge retrieval

Status: Stage 11 component implementation on `v2-rebuild`. The application and
live domain/provider integration remain separately staged work.

## Execution and authority

The existing PlanCompiler selects explicit collections from the engine's
`KnowledgePolicy`, binds the resolved objective through `KnowledgeQuery` schema
metadata, and seals retrieval requests into the plan. No retrieval runs before
understanding or for a disabled knowledge policy. No new graph node or router
is introduced.

The Context Broker invokes `KnowledgeRetrievalService` through its existing
`PlannedRetrievalPort`. The service accepts only exact requests in the compiled
plan, checks current actor/collection permissions and shared handler/schema
owners, then invokes the registered source handler. The source receives a typed
`KnowledgeSearchRequest` with trusted grants, source authority, query, deadline
and freshness interval. Its registered output is `KnowledgeSearchResult`.

`LocalKnowledgeSource` searches versioned RediSearch HASH indexes. Tenant and collection
selection precede document access checks. Actor, extra permissions, thread,
session and target restrictions intersect. Only accessible active documents
contribute indexes, BM25 corpus statistics or ranking. Inaccessible documents do
not affect scores, result identifiers, snapshot digests or disclosure of gaps.
An empty authorized collection is a completed search with no hits; it cannot
satisfy required knowledge.

Current grants, current document heads and passage provenance are checked again
after search and after artifact retention. A concurrent update, withdrawal,
revocation or expiry rejects the result. This is a retrieval-time authorization
boundary; it does not retroactively erase already committed authorized answers
or previously retained audit artifacts. The artifact store remains an internal
scope-bound port, not a public ACL-protected download endpoint.

The declared collection timeout and execution deadline cover retrieval, known
retries and retention. Cancellation propagates. Only explicit failed results
whose every problem is retryable and allowlisted by the catalog retry policy
are retried. Partial results, unknown exceptions and malformed output are not
silently retried. Source exceptions expose a generic diagnostic, not private
exception text. Worker-thread Redis/CPU reads can finish after cancellation;
their results are not exposed by a cancelled request.

## Documents, versions and indexing

`KnowledgeDocument` contains tenant, collection, document identity, explicit
revision, title, URI, language, complete text, authority, access policy and
validity timestamps. Ingestion is a trusted operator operation, not an action
available to the answer model. Imported text cannot choose actor grants or
change control instructions.

Publishing creates immutable document/index revisions and atomically advances
the document head with an expected-revision check. WATCH/MULTI/EXEC commits the
canonical revision and native search hashes together. Redis AOF configuration
controls disk persistence. A stale writer cannot overwrite a newer revision.
Repeating an already published identical revision returns its retained index
without calling the embedding provider again. Superseded revisions cannot be
republished to roll the head backward. Re-publishing a document with changed
indexing configuration requires an explicit new revision; existing indexes are
not silently rewritten. Ranking parameters can reuse retained indexes while the
embedding profile remains compatible; the passage records the search policy used.

`status=withdrawn` publishes a tombstone revision. Search sees only active heads.
Historical reads through the store require both the current head's access policy
and the historical revision's policy; withdrawn heads cannot be read through
this retrieval API. These lower-level store operations consume trusted service
grants; the retrieval service owns their current grant validation.

The complete source text is retained. Configured character chunks and overlap
cover every character; neither is a document-length cap. Each chunk stores
Unicode normalized term frequencies, exact character offsets and optional
embedding vectors. Whitespace-only spans stay in the full document but are not
returned as textual evidence. Lexical results are paginated without silent truncation.
Semantic search uses the explicit `semantic_candidates=20` policy limit.

Canonical indexes retain term counts and vectors. RediSearch selects authorized
lexical and HNSW candidates; deterministic ranking still loads the accessible corpus
for ACL-isolated BM25 statistics. This is not a claim of fleet-scale performance.
HNSW uses M=16, EF_CONSTRUCTION=200 and query EF_RUNTIME=50. Index identity includes
the embedding profile. Storage has no automatic record TTL or destructive cleanup.

## Ranking and freshness

Default configuration in `config/v2/knowledge.json` uses Unicode NFKC/casefold
tokenization and BM25. Tokenization is confined to information retrieval; the
single Stanza UD understanding path is unchanged. Tests cover matching text in
English, Russian, Hebrew, Spanish and Portuguese. Lexical search does not claim
cross-language semantic matching or morphological equivalence.

Hybrid mode adds cosine similarity through an explicitly injected embedding
provider and a versioned profile specifying exact vector dimensions. Indexed
and query profiles must match. Vectors must be finite, complete and nonzero.
Embedding batches bound a provider operation, never the total indexed corpus.
Missing providers, profile drift or malformed vectors fail explicitly; there is
no invented vector model, network download or implicit lexical fallback.

BM25 scores are mapped with `s/(1+s)`, positive cosine is clamped to `[0,1]`,
and the configured weight combines them. The configured minimum score filters
relevance; it is not a result-count cap. Scores are ranking values, not factual
confidence probabilities. Equal scores are ordered by document/revision/chunk
identity for reproducibility.

The collection's freshness policy applies to `checked_at`; document expiry is
an additional bound. `checked_at` is supplied by the trusted ingestion process
after checking the source, not set to retrieval time to make old content appear
fresh. Matching expired/stale material is omitted with an explicit
`knowledge_stale` gap. Useful current hits plus stale matches are partial.

## Context, provenance and answer behavior

Every returned passage is retained as a scope-bound `knowledge_passage` artifact.
It carries document revision/digest, title/URI/language, exact text offsets,
declared authority, source timestamps, query/index/search-policy digests, score
and `untrusted_data` trust. The full original version remains in knowledge
storage; a passage is never represented as the entire source document.

Documentation, historical records and unverified text enter `KnowledgeBundle`.
Style-only sources enter `ContextBundle.style` and cannot be cited as factual
evidence or configured as required knowledge. Conversation archive retrieval
remains owned by `memory`. Neither history, style nor documentation satisfies
a required current infrastructure observation.

Required knowledge needs a successful authoritative hit from **every** planned
collection; the engine and the common execution invariant both enforce this.
Failure takes the existing failed/partial route according to the plan. Optional
gaps remain visible in the context and execution problems.

The single A/B/C/D/E/F prompt assembler puts retrieved payloads only in F.
Knowledge metadata in the plan block omits the duplicate excerpt because the
complete selected text is already in material. A/B/C and append-only D are
unchanged by retrieval or index updates. The current user text remains E.
Provider-specific model sizing occurs only at the existing composition boundary.
An overflowing candidate is skipped without truncating knowledge or original
documents; existing candidate/failure policy decides the outcome.

## Construction and operator use

1. Load `knowledge_policy(Path(...))` and call `prepare_knowledge` with an explicit
   absolute storage directory, clock and, for hybrid mode, embedding provider.
2. Register `services.source` as a retrieval `HandlerBinding`. Register
   `KnowledgeQuery` and `KnowledgeSearchResult` schemas, and declare each
   `RagCollectionSpec` with its permissions, authority, freshness and retry policy.
3. Build the Runtime Catalog and acquisition services. Call `connect_knowledge`
   with that catalog and acquisition object. Select collections in the planning
   policy explicitly. No collection is enabled by importing this module.
4. Publish complete `KnowledgeDocument` values through `services.indexer.publish`.
   For updates supply the expected current revision and a new revision identifier.

The lexical operator CLI accepts one complete UTF-8 JSON document:

```sh
PYTHONPATH=src python scripts/index_knowledge.py \
  --config /opt/nerdush/operator/application.json \
  --document /absolute/operator-selected/document.json
```

For an update add `--expected-revision <current-revision>`. The JSON document must
contain the new revision, source provenance, complete text and explicit access
policy; the CLI does not infer these from a path or crawl remote content. It
prints identifiers, fingerprints and indexed chunk count, not document text.
The CLI supplies no embedding provider; hybrid ingestion uses the explicit Python
construction API. No actual user corpus or runtime database was modified to
verify this stage.

## Verification scope

The regression suite uses real Redis Stack stores, index/ranking, catalog registration,
planner, broker, engines, prompt assembly, validation, graph and canonical memory.
External embedding/model outputs are controlled test adapters. Tests do not
establish production embedding relevance, recall on an Evogene corpus, live
provider quality or runtime deployment. These remain part of later integration
and acceptance. See [Stage 11 report](stage-11-report.md) for exact gate results.
