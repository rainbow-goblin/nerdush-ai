from tests.redis_support import redis_backend
from datetime import timedelta
from pathlib import Path

from nerdush.app.knowledge import connect_knowledge, prepare_knowledge
from nerdush.app.configuration import read_configuration
from nerdush.capabilities.registration import HandlerBinding, SchemaBinding
from nerdush.contracts.base import digest
from nerdush.contracts.catalog_resources import HandlerSpec
from nerdush.contracts.knowledge import (DocumentAccess, EmbeddingProfile, IndexedChunk, IndexedDocument,
    KnowledgeDocument, KnowledgePassage, KnowledgeQuery, KnowledgeSearchRequest, KnowledgeSearchResult, TermCount)
from nerdush.contracts.policy import KnowledgePolicy
from tests.acquisition.fixtures import fixture as acquisition_fixture, wire
from tests.contracts.fixtures import NOW
from tests.engines.fixtures import rebuild, replan
from tests.planning.fixtures import fixture as planning_fixture, with_engine_policy


def policy(**changes):
    result = read_configuration(Path(__file__).resolve().parents[2] / "sources/config.yml").knowledge
    result = result.model_copy(update={'search': result.search.model_copy(update={'mode':'lexical', 'semantic_weight':0.0, 'embedding':None})})
    return result.model_copy(update=changes)


def hybrid_policy(**changes):
    base = policy(**changes)
    return base.model_copy(update={"search": base.search.model_copy(update={"mode": "hybrid",
        "semantic_weight": .7, "embedding": EmbeddingProfile(profile_id="controlled", revision="1", dimensions=3)})})


def document(h=None, **changes):
    doc = KnowledgeDocument(tenant_id=h.turn.scope.tenant_id if h else "tenant",
        source_id="monitoring.runbooks", document_id="runbook:zfs", revision="1", title="ZFS recovery",
        uri="https://example.test/runbooks/zfs", language="en", text="ZFS recovery: inspect pool status before changing a device.",
        authority="documentation", access=DocumentAccess(audience="collection"), updated_at=NOW, checked_at=NOW)
    return doc.model_copy(update=changes)


class Embeddings:
    def __init__(self):
        self.calls, self.hook = [], None

    async def embed(self, profile, texts):
        self.calls.append((profile, texts))
        vectors = tuple((1.0, 0.0, 0.0) if any(word in t.lower() for word in ("disk", "storage", "drive"))
                        else (0.0, 1.0, 0.0) for t in texts)
        if self.hook:
            result = self.hook(profile, texts, vectors)
            return await result if hasattr(result, "__await__") else result
        return vectors


def attach(h, directory, *, mode="optional", sources=(("monitoring.runbooks", "documentation"),),
           runtime_policy=None, embeddings=None):
    h.knowledge = prepare_knowledge(storage=redis_backend(Path(directory)), policy=runtime_policy or policy(),
        embeddings=embeddings, clock=lambda: h.now[0])
    input_schema, output_schema = "nerdush.knowledge-query/v1", "nerdush.knowledge-search-result/v1"
    old = h.f.registration.resources.rag_collections[0]
    spec = HandlerSpec(handler_id=old.handler_id, kind="retrieval", input_schema=input_schema,
                       output_schema=output_schema, revision="stage11-test")
    handlers = tuple(HandlerBinding(spec, h.knowledge.source) if b.spec.handler_id == old.handler_id else b
                     for b in h.f.registration.handlers)
    schemas = (*h.f.registration.schemas, SchemaBinding(input_schema, KnowledgeQuery),
               SchemaBinding(output_schema, KnowledgeSearchResult))
    resources = h.f.registration.resources.model_copy(update={"schemas": (), "handlers": (),
        "rag_collections": tuple(old.model_copy(update={"collection_id": name, "authority": authority,
            "input_schema": input_schema, "output_schema": output_schema}) for name, authority in sources)})
    rebuild(h, resources=resources, schemas=schemas, handlers=handlers)
    replan(h, intent=h.intent.model_copy(update={"objective": "ZFS recovery"}),
        policy=with_engine_policy(h.f.policy, h.plan.engine, h.plan.requested_consultation,
            knowledge=KnowledgePolicy(mode=mode, sources=tuple(name for name, _ in sources) if mode != "disabled" else ())))
    wire(h, directory)
    h.retrieval = connect_knowledge(h.catalog, acquisition=h.services, clock=lambda: h.now[0])
    h.f.turn, h.f.intent = h.turn, h.intent
    return h


def fixture(directory, *, engine="conversation", **options):
    return attach(acquisition_fixture(directory, engine), directory, **options)


def knowledge_roots():
    doc = document()
    chunk = IndexedChunk(ordinal=0, start=0, end=len(doc.text), text=doc.text, terms=(TermCount(term="zfs", count=1),))
    indexed = IndexedDocument(document=doc, index_policy_digest=policy().fingerprint(), embedding=None, chunks=(chunk,))
    query = KnowledgeQuery(query="ZFS recovery")
    request = KnowledgeSearchRequest(retrieval_digest=digest("retrieval"), source_id=doc.source_id,
        authority="documentation", grant=planning_fixture().authority, query=query, as_of=NOW,
        deadline_at=NOW+timedelta(seconds=60), max_age_seconds=86400)
    passage = KnowledgePassage(source_id=doc.source_id, document_id=doc.document_id, revision=doc.revision,
        document_digest=doc.fingerprint(), title=doc.title, uri=doc.uri, language=doc.language, authority=doc.authority,
        ordinal=0, start=0, end=len(doc.text), text=doc.text, updated_at=NOW, checked_at=NOW, retrieved_at=NOW,
        query_digest=query.fingerprint(), index_digest=indexed.fingerprint(), search_policy_digest=policy().search.fingerprint(), score=.5)
    result = KnowledgeSearchResult(request_digest=request.fingerprint(), index_digest=indexed.fingerprint(),
                                  status="completed", passages=(passage,))
    return policy(), doc, query, indexed, request, passage, result
