"""Compact discoverable indexes generated from the executable registries."""
from nerdush.topology2.cypher_runtime import FUNCTIONS
from nerdush.topology2.cypher_parser import AGGREGATES


def document(service, schema):
    """Describe installed/configured sources without acquiring infrastructure."""
    return {
        'types': {name: {'fields': len(spec['fields']), 'description': spec.get('description', '')}
                  for name, spec in schema.kinds.items()},
        'relationships': sorted(schema.relationships),
        'sources': {name: {'enabled': service.enabled(name), 'requires_target': adapter.requires_target,
            'collections': {key: {'description': spec.get('description', ''),
                'installed': adapter.supports(key), 'request_options': spec.get('request_options', {})}
                for key, spec in getattr(adapter, 'collections', {}).items()},
            **({'native_tables': 'Discover actual columns with infrastructure.schema(table).',
                'time_windows': adapter.capability.get('time_windows', {}),
                'predicate_pushdown': adapter.capability.get('predicate_pushdown', {})}
               if hasattr(adapter, 'capability') else {})}
            for name, adapter in service.adapters.items()},
        'guides': sorted(getattr(service.declaration, 'query_guides', {})),
        'functions': sorted(FUNCTIONS),
        'aggregates': sorted(AGGREGATES),
        'predicate_pushdown_enabled': getattr(service.settings, 'predicate_pushdown_enabled', False),
    }


def compact_index(service, schema):
    """Keep every declared type discoverable without repeating all its fields."""
    return ('DECLARED TYPES (complete fields via topology.schema(type) or list of types): '
        + ', '.join(sorted(schema.kinds)) + '\nRELATIONSHIP TYPES (paths via topology.schema): '
        + ', '.join(sorted(schema.relationships)) + '\nINSTALLED COLLECTOR COLLECTIONS: '
        + ', '.join(sorted({name for adapter in service.adapters.values()
                           for name in getattr(adapter, 'collections', {}) if adapter.supports(name)}))
        + '\nGUIDE TOPICS: ' + ', '.join(sorted(getattr(service.declaration, 'query_guides', {}))))
