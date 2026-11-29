"""Compact discoverable indexes generated from the executable registries."""
import json

from nerdush.topology2.cypher_parser import AGGREGATES
from nerdush.topology2.cypher_runtime import FUNCTION_ARITIES

from .procedures import document as procedure_document


def function_catalog():
    """Expose the executable arities to both discovery and the base model index."""
    return {name: {'min_arguments': bounds[0], 'max_arguments': bounds[1],
                   'aggregate': name in AGGREGATES}
            for name, bounds in sorted(FUNCTION_ARITIES.items())}


def document(service, schema):
    """Describe installed/configured sources without acquiring infrastructure."""
    diagnostics = getattr(service, "external_network", None)
    return {
        'procedures': procedure_document(),
        'external_network': {
            'rdap_enabled': bool(diagnostics and diagnostics.rdap is not None),
            'probes_enabled': bool(diagnostics and diagnostics.probe_service is not None and diagnostics.settings.targets),
        },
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
        'functions': sorted(FUNCTION_ARITIES),
        'aggregates': sorted(AGGREGATES),
        'predicate_pushdown_enabled': getattr(service.settings, 'predicate_pushdown_enabled', False),
        'discovery': discovery_index(service),
    }


def discovery_index(service):
    """Keep registry namespaces explicit; equal names do not imply equal APIs."""
    profiles = getattr(getattr(service, 'presentation', None), 'profile_catalog', None)
    return {
        'guides': {'kind': 'query_guide',
                   'lookup': "CALL infrastructure.guide('<topic>') YIELD row RETURN row.catalog AS catalog",
                   'entries': sorted(getattr(service.declaration, 'query_guides', {}))},
        'presentation_profiles': {'kind': 'presentation_profile',
            'lookup': "CALL infrastructure.schema('presentation.<profile_id>') YIELD row RETURN row.catalog AS catalog",
            'entries': profiles.index() if profiles is not None else {}},
        'collections': {'kind': 'source_collection',
            'lookup': "CALL infrastructure.schema('<collection>') YIELD row RETURN row.catalog AS catalog",
            'entries': {name: {source: {'enabled': service.enabled(source),
                'requires_target': adapter.requires_target,
                'description': spec.get('description', ''),
                **{key: spec[key] for key in ('platforms', 'operation', 'backend') if key in spec}}
                for source, adapter in service.adapters.items()
                for collection, spec in getattr(adapter, 'collections', {}).items()
                if collection == name and adapter.supports(name)}
                for name in sorted({collection for adapter in service.adapters.values()
                                    for collection in getattr(adapter, 'collections', {})
                                    if adapter.supports(collection)})}},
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
    meanings = {kind + '.' + name: {key: spec[key] for key in ('description', 'unit') if spec.get(key)}
                for kind, definition in sorted(schema.kinds.items())
                for name, spec in sorted(definition['fields'].items())
                if spec.get('description') or spec.get('unit')}
    paths = '\n'.join(name + ': ' + '; '.join(owner + '->' + child +
        (' via ' + '.'.join(path) if path else '') for owner, path, child in entries)
        for name, entries in sorted(schema.relationships.items()))
    procedures = '\n'.join(name + '(' + ','.join(spec['arguments']) + ') YIELD row' +
        ('; options={' + ','.join(spec['options']) + '}' if spec.get('options') else '') +
        ('; row.catalog contains the catalogue' if spec.get('catalog') else '')
        for name, spec in procedure_document().items())
    functions = []
    for name, spec in function_catalog().items():
        minimum, maximum = spec['min_arguments'], spec['max_arguments']
        arguments = [f'arg{i + 1}' + ('?' if i >= minimum else '')
                     for i in range(minimum if maximum is None else maximum)]
        if maximum is None:
            arguments.append('...')
        functions.append(name + '(' + ','.join(arguments) + ')' + (' aggregate' if spec['aggregate'] else ''))
    address_policy = 'IPv4 + IPv6' if getattr(schema.schema, 'ipv6_enabled', True) else 'IPv4 only; ipv6=false (IPv6 processing disabled)'
    display_index = '\nDISCOVERY NAMESPACES (use each entry only with its declared lookup):\n' + json.dumps(
        discovery_index(service), ensure_ascii=False, separators=(',', ':'))
    inventory_scope = json.dumps(service.graph.schema.inventory_scope(), ensure_ascii=False, separators=(',', ':'))
    return ('ADDRESS POLICY: ' + address_policy + '\nRESIDENT INVENTORY SCOPE: ' + inventory_scope
        + '\nCALL SIGNATURES (one query per call; optional arguments end in ?):\n' + procedures
        + '\nFUNCTION SIGNATURES (positional placeholders; ? optional; ... repeated; case-insensitive):\n'
        + '\n'.join(functions)
        + '\nTYPED RECORD FIELDS (map entries are lists; .key is owner-local, never global):\n' + fields
        + '\nFIELD MEANINGS AND UNITS (from the active YAML schema):\n'
        + json.dumps(meanings, ensure_ascii=False, separators=(',', ':'))
        + '\nDIRECTED RELATIONSHIPS (start->end):\n' + paths + '\nINSTALLED COLLECTOR COLLECTIONS: '
        + ', '.join(sorted({name for adapter in service.adapters.values()
                           for name in getattr(adapter, 'collections', {}) if adapter.supports(name)}))
        + '\nGUIDE TOPICS: ' + ', '.join(sorted(getattr(service.declaration, 'query_guides', {}))) + display_index)
