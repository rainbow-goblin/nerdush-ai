"""Typed, complete table projections alongside the unchanged safe raw document."""

from nerdush.contracts.base import FrozenValue
from nerdush.contracts.composition import TableColumn, TableOutputBinding
from .rendering import leaf


class Row(FrozenValue):
    host: str
    status: str | None = None
    groups: tuple[str, ...] = ()
    cpu: str | None = None
    ram: str | None = None
    storage: str | None = None
    gpu: str | None = None
    system_vendor: str | None = None
    product_name: str | None = None
    processor_models: tuple[str, ...] = ()
    processor_cores: int | None = None
    memory_mb: int | None = None
    storage_devices: int | None = None
    physical: bool | None = None


HARDWARE_COLUMNS = ('host', 'system_vendor', 'product_name', 'processor_models',
                    'processor_cores', 'memory_mb', 'storage_devices', 'physical')
TABLE_LAYOUTS = (('host', 'status'), ('host', 'groups'), ('host', 'groups', 'status'),
                 ('host', 'status', 'cpu', 'ram', 'storage', 'gpu'), HARDWARE_COLUMNS,tuple(Row.model_fields))
TABLE_BINDINGS = tuple(TableOutputBinding(schema_ref='infrastructure.payload/v1', rows_pointer='/rows',
    columns=tuple(TableColumn(name=name, pointer='/' + name) for name in columns)) for columns in TABLE_LAYOUTS)


def rows(raw):
    if raw.get('source') == 'inventory_snapshot' and 'rows' in raw:
        # Only nullable, explicitly typed projections. Unknown facts are kept in raw.
        result = []
        for value in raw['rows']:
            data = {name: value.get(name) for name in HARDWARE_COLUMNS}
            data['processor_models'] = tuple(data['processor_models'] or ())
            for name in ('processor_cores', 'memory_mb', 'storage_devices'):
                if type(data[name]) is not int:
                    data[name] = None
            result.append(Row(**data))
        return tuple(result)
    records = {r['host']: r['fields'] for r in raw.get('records', ())}
    result = []
    for host in raw.get('hosts', ()):
        fields = records.get(host['name'], {})
        resources = fields.get('checkmk.resources.summary', {}).get('value') or {}
        result.append(Row(host=host['name'], status=host.get('state_name'), groups=tuple(host.get('groups', ())),
            **{out: leaf(resources.get(key), 'unavailable') for out, key in
               (('cpu','cpu'), ('ram','memory'), ('storage','storage'), ('gpu','gpu'))}))
    return tuple(result)
