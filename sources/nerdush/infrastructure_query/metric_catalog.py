"""Generate public numeric capabilities from the existing component declarations."""
from __future__ import annotations

from types import SimpleNamespace

from nerdush.semantic_catalog import PerformanceBinding, metric_definitions
from nerdush.topology2.catalogue import default_catalogue


class ComponentPerformance(PerformanceBinding):
    component: str
    property: str
    output_key: str
    commands: list[str]
    item_pattern: str


def definitions(catalogue=None):
    """Keep legacy IDs and generate component IDs without another field list."""
    result = dict(metric_definitions())
    catalogue = catalogue or default_catalogue()
    legacy = {definition.performance.metric for definition in result.values()}
    for name, spec in catalogue.components.items():
        shape = catalogue.declaration.kinds[spec['record']]['fields']
        for prop, rule in spec['fields'].items():
            if 'metric' not in rule or shape[prop]['type'] not in {'int', 'float'}:
                continue
            if name == 'cpu' and rule['metric'] in legacy:
                continue
            result[name + '.' + prop] = SimpleNamespace(
                description=shape[prop]['description'], unit=shape[prop].get('unit', 'checkmk_native'),
                performance=ComponentPerformance(metric=rule['metric'], family=name,
                    component=name, property=prop, output_key=name + '_' + prop,
                    commands=rule.get('commands', spec['commands']),
                    item_pattern=spec.get('item', r'^(?P<item>.+)$'),
                    source_units={unit: float(rule.get('multiplier', 1)) for unit in rule.get('units', [''])}))
    return result


def document(catalogue=None):
    """Describe exact IDs, columns, source selectors, units and time windows."""
    return {key: {'description': value.description, 'unit': value.unit,
                  'column': getattr(value.performance, 'output_key', value.performance.metric),
                  **value.performance.model_dump()}
            for key, value in definitions(catalogue).items()}
