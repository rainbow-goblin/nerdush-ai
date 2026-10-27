"""Compact discoverable indexes generated from the executable registries."""
import json

from nerdush.topology2.cypher_parser import AGGREGATES
from nerdush.topology2.cypher_runtime import FUNCTIONS

from .procedures import document as procedure_document


def document(service, schema):
    """Describe installed/configured sources without acquiring infrastructure."""
    return {
        'procedures': procedure_document(),
        'inventory_scope': service.graph.schema.inventory_scope(),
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
        'presentation_profiles': (service.presentation.profile_catalog.index()
                                 if getattr(service, 'presentation', None) is not None
                                 and service.presentation.profile_catalog is not None else {}),
        'functions': sorted(FUNCTIONS),
        'aggregates': sorted(AGGREGATES),
        'predicate_pushdown_enabled': getattr(service.settings, 'predicate_pushdown_enabled', False),
    }


def compact_index(service, schema):
    """Keep every declared type discoverable without repeating all its fields."""
    def field_type(kind, name):
        spec = schema.kinds[kind]['fields'].get(name, {})
        choices = spec.get('values')
        return schema.field(kind, name) + ('=' + repr(choices) if choices else '')
    fields = '\n'.join(kind + '(' + ','.join(name + ':' + field_type(kind, name)
        for name in sorted({*spec['fields'], 'key'})) + ')'
        for kind, spec in sorted(schema.kinds.items()))
    paths = '\n'.join(name + ': ' + '; '.join(owner + '->' + child +
        (' via ' + '.'.join(path) if path else '') for owner, path, child in entries)
        for name, entries in sorted(schema.relationships.items()))
    procedures = '\n'.join(name + '(' + ','.join(spec['arguments']) + ') YIELD row' +
        ('; row.catalog contains the catalogue' if spec.get('catalog') else '')
        for name, spec in procedure_document().items())
    address_policy = 'IPv4 + IPv6' if getattr(schema.schema, 'ipv6_enabled', True) else 'IPv4 only; ipv6=false (IPv6 processing disabled)'
    profiles = getattr(getattr(service, 'presentation', None), 'profile_catalog', None)
    display_index = ('\n' + json.dumps({'presentation_profiles': {
        **{key: profile.labels.get('ru', profile.labels['en']) for key, profile in profiles.profiles.items()},
        profiles.selection.custom_profile: profiles.custom_guidance}},
        ensure_ascii=False, separators=(',', ':')) if profiles is not None else '')
    inventory_scope = json.dumps(service.graph.schema.inventory_scope(), ensure_ascii=False, separators=(',', ':'))
    return ('ADDRESS POLICY: ' + address_policy + '\nRESIDENT INVENTORY SCOPE: ' + inventory_scope
        + '\nCALL SIGNATURES (one query per call; optional arguments end in ?):\n' + procedures
        + '\nTYPED RECORD FIELDS (map entries are lists; .key is owner-local, never global):\n' + fields
        + '\nDIRECTED RELATIONSHIPS (start->end):\n' + paths + '\nINSTALLED COLLECTOR COLLECTIONS: '
        + ', '.join(sorted({name for adapter in service.adapters.values()
                           for name in getattr(adapter, 'collections', {}) if adapter.supports(name)}))
        + '\nGUIDE TOPICS: ' + ', '.join(sorted(getattr(service.declaration, 'query_guides', {}))) + display_index)
