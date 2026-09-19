"""Optional local operational knowledge contributes through the normal catalog."""
from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding, SchemaBinding
from nerdush.contracts.catalog_resources import (CapabilityResources, FreshnessPolicySpec, HandlerSpec,
    PermissionSpec, RagCollectionSpec, RetryPolicySpec)
from nerdush.contracts.knowledge import KnowledgeQuery, KnowledgeSearchResult


def registration(source):
    input_schema, output_schema = 'nerdush.knowledge-query/v1', 'nerdush.knowledge-search-result/v1'
    handler = HandlerSpec(handler_id='knowledge.local', kind='retrieval', input_schema=input_schema,
        output_schema=output_schema, revision='v2-knowledge-1')
    resources = CapabilityResources(capability_id='knowledge', revision='v2-knowledge-1',
        engines=('conversation','evidence_query','investigation','consultation'),
        permissions=(PermissionSpec(permission_id='knowledge.read', effect='read', description='Read scoped operational knowledge'),),
        freshness=(FreshnessPolicySpec(policy_id='knowledge.current', max_age_seconds=86400, cacheable=False),),
        retries=(RetryPolicySpec(policy_id='knowledge.once', max_attempts=1, initial_backoff_ms=0, max_backoff_ms=0),),
        rag_collections=tuple(RagCollectionSpec(collection_id='knowledge.' + name, description=name,
            handler_id=handler.handler_id, input_schema=input_schema, output_schema=output_schema,
            authority=authority, permission_ids=('knowledge.read',), freshness_policy_id='knowledge.current',
            retry_policy_id='knowledge.once', timeout_ms=30000) for name,authority in
            (('runbooks','documentation'), ('incidents','historical_record'))))
    return CapabilityRegistration(resources, (SchemaBinding(input_schema,KnowledgeQuery), SchemaBinding(output_schema,KnowledgeSearchResult)),
        (HandlerBinding(handler,source),))
