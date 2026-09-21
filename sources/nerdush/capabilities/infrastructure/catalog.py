"""Infrastructure contributes schemas, collectors, six actions and reviewed UD data.

No imports from the graph, providers, generic tool executor or legacy runtime.
"""

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from pydantic import Field

from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding, SchemaBinding
from nerdush.contracts.acquisition import SourcePage, SourceFact
from nerdush.contracts.base import FrozenValue, Identifier, JsonObject, Text
from nerdush.contracts.catalog_resources import (ActionArgument, ActionSpec, ActionStepSpec, CapabilityResources,
    CollectorSpec, DataPathSpec, DataTypeSpec, FreshnessPolicySpec, FunctionSpec, HandlerSpec,
    PermissionSpec, RetryPolicySpec, ToolSpec)
from nerdush.contracts.identity import Problem, TargetRef
from nerdush.contracts.understanding import EntityAlias, EntitySnapshot
from nerdush.nlp.sources import load_nlp_sources
from nerdush.observability.logging import diagnostics, safe_diagnostic_payload
from .extractors import PathRegistry, NORMALIZERS, HANDLERS
from .rendering import report
from .inventory import hardware_rows, topology, physical_kind
from .views import Row, rows
from .query import Query

HOST = {'x-nerdush-slot': {'kind': 'asset_ref', 'entity_type': 'host', 'max_tokens': 1},
        'x-nerdush-bind': {'source': 'canonical_name'}}
SELECTOR = {'x-nerdush-slot': {'kind': 'asset_selector', 'entity_type': 'fleet', 'max_tokens': 1},
            'x-nerdush-bind': {'source': 'target_id'}}


class Empty(FrozenValue):
    pass


class Host(FrozenValue):
    host: Identifier = Field(json_schema_extra=HOST)


class Pair(FrozenValue):
    host_a: Identifier = Field(json_schema_extra=HOST)
    host_b: Identifier = Field(json_schema_extra=HOST)


class Selector(FrozenValue):
    selector: Text = Field(json_schema_extra=SELECTOR)


class Payload(FrozenValue):
    data: JsonObject
    rows: tuple[Row, ...] = ()


class PairPayload(FrozenValue):
    left: JsonObject
    right: JsonObject


class Report(FrozenValue):
    en: Text
    es: Text
    he: Text
    pt: Text
    ru: Text


logger = logging.getLogger(__name__)

LANGUAGES = ('en', 'es', 'he', 'pt', 'ru')
PATHS = {
    'network.interfaces': ('snmp', 'interfaces', False),
    'inventory.hardware': ('inventory', 'hardware', False),
    'inventory.fleet_hardware': ('inventory', 'hardware', True),
    'topology.graph': ('topology', 'graph', True),
    'topology.network': ('topology', 'network', True),
    'monitoring.host_state': ('checkmk', 'status', False),
    'monitoring.memory': ('checkmk', 'memory', False),
    'monitoring.resources': ('checkmk', 'resources', False),
    'monitoring.fleet': ('checkmk', 'resources', True),
    'monitoring.overview': ('checkmk', 'overview', True),
    'monitoring.groups': ('checkmk', 'groups', True),
    'monitoring.critical': ('checkmk', 'critical', True),
    'monitoring.host_critical': ('checkmk', 'critical', False),
    'monitoring.logs': ('linux', 'logs', False),
    **{'linux.' + name: ('linux', name, False) for name in ('system', 'hardware', 'interfaces', 'storage', 'zfs', 'diagnostics')},
    **{'junos.' + name: ('junos', name, False) for name in ('system', 'chassis', 'interfaces', 'diagnostics', 'committed_config')},
    'pfsense.config': ('pfsense', 'config', False),
    **{'network.' + name: ('network', name, False) for name in ('ping', 'trace', 'ports')},
    **{'topology.' + name: ('views', name, collection) for name,collection in (
        ('history',True),('changes',True),('unaccounted',True),('identity',False),('neighborhood',False),('impact',False))},
    'inventory.query': ('query', 'query', True),
    'network.discovery': ('views', 'discover', True),
}
MEMORY_PATHS = ('checkmk.services[Memory].metrics[mem_used_percent].value',
    'checkmk.services[Memory].metrics[mem_available].value', 'checkmk.services[Memory].metrics[mem_total].value',
    'checkmk.services[Memory].metrics[swap_total].value')


def project(raw, section):
    paths = MEMORY_PATHS if section == 'memory' else ('checkmk.host.state', 'checkmk.resources.summary')
    registry = PathRegistry()
    result = []
    for host in raw['hosts']:
        data = {'found': True, 'host': host, 'services': [s for s in raw['services'] if s['host_name'] == host['name']]}
        fields = {}
        for path in paths:
            bound = registry.bind(path)
            normalized, _ = NORMALIZERS[bound.spec.normalizer](data, (bound,))
            extracted = HANDLERS[bound.spec.extractor](normalized, bound.instances, path.rsplit('.', 1)[-1])
            fields[path] = {'status': str(extracted.status), 'value': extracted.value,
                            'unit': extracted.unit, 'reason': extracted.reason}
        result.append({'host': host['name'], 'fields': fields})
    return result


class Infrastructure:
    def __init__(self, assets, *, checkmk, ssh, network, clock=lambda: datetime.now(timezone.utc), tenant_id, snmp=None):
        self.snmp = snmp
        self.checkmk, self.ssh, self.network, self.clock, self.tenant_id = checkmk, ssh, network, clock, tenant_id
        self.queries = self.discovery = None
        self.replace_assets(assets)

    def replace_assets(self, assets):
        self.assets = {a.name: a for a in assets}
        if len(self.assets) != len(assets) or not assets:
            raise ValueError('inventory_empty_or_duplicate')
        self.hosts = tuple(TargetRef(target_id='host:' + a.name, entity_type='host', canonical_name=a.name,
            identity_source='configured_inventory') for a in assets)
        self.fleet = TargetRef(target_id='fleet:all', entity_type='fleet', kind='collection',
            canonical_name='monitoring.host_state', identity_source='configured_inventory',
            selector=JsonObject.from_value('infrastructure.selection/v1', {'names': list(self.assets)}))
        physical_names = [a.name for a in assets if physical_kind(json.loads(a.hardware)) is True]
        self.physical = TargetRef(target_id='fleet:physical', entity_type='fleet', kind='collection',
            canonical_name='inventory.physical', identity_source='configured_inventory',
            selector=JsonObject.from_value('infrastructure.selection/v1', {'names': physical_names, 'physical': True}))
        self.targets = (*self.hosts, self.fleet, self.physical)

    def entities(self, scope):
        if scope.tenant_id != self.tenant_id:
            raise ValueError('inventory_tenant_mismatch')
        aliases = [EntityAlias(alias=alias, target=target) for target in self.hosts
                   for alias in dict.fromkeys((target.canonical_name, *self.assets[target.canonical_name].aliases))]
        aliases += [EntityAlias(alias=alias, target=self.fleet) for alias in
                    ('monitoring.host_state', 'all hosts', 'Check_MK groups', 'все хосты')]
        aliases += [EntityAlias(alias=alias, target=self.physical) for alias in
                    ('inventory.physical', 'physical servers', 'физические серверы')]
        from nerdush.contracts.base import digest
        return EntitySnapshot(scope=scope, revision=digest([t.model_dump(mode='json') for t in self.targets]), aliases=tuple(aliases))

    def handler(self, path):
        family, section, collection = PATHS[path]
        async def collect(request):
            if request.invocation.scope.tenant_id != self.tenant_id:
                raise ValueError('domain_tenant_mismatch')
            arguments = request.invocation.arguments.unpack()
            if collection:
                selected = next((t for t in (self.fleet, self.physical) if request.targets == (t,)), None)
                if selected is None or arguments.get('selector') not in (selected.target_id, selected.canonical_name):
                    raise ValueError('domain_collection_identity_mismatch')
                if selected == self.physical and family != 'inventory':
                    raise ValueError('physical_selection_requires_inventory_evidence')
                names = tuple(self.assets)
            else:
                host = arguments['host']
                targets = tuple(t for t in self.hosts if t.canonical_name == host)
                if len(targets) != 1 or request.targets != targets:
                    raise ValueError('domain_target_identity_mismatch')
                names = (host,)
            try:
                observed, ttl = self.clock(), 60
                if family == 'inventory':
                    raw, observed = hardware_rows(tuple(self.assets[name] for name in names))
                    if collection and selected == self.physical:
                        raw['all_rows'] = raw['rows']
                        raw['excluded_unknown'] = [r['host'] for r in raw['rows'] if r['physical'] is None]
                        raw['rows'] = [r for r in raw['rows'] if r['physical'] is True]
                        raw['count'] = len(raw['rows'])
                    ttl = 86400
                elif family in {'query','views'}:
                    if self.queries is None:
                        raise ValueError('infrastructure_queries_not_configured')
                    options = arguments if family == 'query' else {'selector':self.fleet.target_id,
                        'operation':'resolve' if section=='identity' else section,
                        'query':'' if collection else names[0], 'depth':3 if section=='impact' else 1}
                    raw = await self.queries.run(self.tenant_id,options)
                elif family == 'topology':
                    stored = self.queries.store.read(self.tenant_id) if self.queries else None
                    raw = {'source':'topology_snapshot','graph':stored['graph'],'observed_at':stored['observed_at'],
                        'snapshot_status':stored['status'],'source_errors':stored['errors']} if stored else topology(await self.checkmk.read('overview', names))
                elif family == 'checkmk':
                    read_section = 'monitoring_overview' if path == 'monitoring.overview' else section
                    raw = await self.checkmk.read(read_section, names)
                    if section in {'memory', 'resources', 'status'}:
                        raw['records'] = project(raw, section)
                elif family == 'snmp':
                    if self.snmp is None:
                        raise ValueError('snmp_not_configured')
                    raw = await self.snmp.query_interfaces(host=names[0], address=self.assets[names[0]].address)
                    if raw.get('error'):
                        raise ValueError('snmp_source_failed')
                elif family == 'network':
                    raw = await self.network.read(self.assets[names[0]], section)
                else:
                    if self.assets[names[0]].platform != family:
                        raise ValueError('source_platform_not_supported')
                    raw = await self.ssh.read(self.assets[names[0]], section)
                raw['section'] = section
                if family in {'topology','views'} and raw.get('source')=='topology_snapshot':
                    observed, ttl = datetime.fromisoformat(raw['observed_at']), 604800
                value = JsonObject.from_value('infrastructure.payload/v1', Payload(
                    data=JsonObject.from_value('infrastructure.raw/v1', raw), rows=rows(raw)).model_dump(mode='json'))
                return SourcePage(request_digest=request.fingerprint(), status='ok', value=value,
                    facts=tuple(SourceFact(key=r.key, status='present', value=value, observed_at=observed,
                        fresh_until=observed + timedelta(seconds=ttl)) for r in request.requirements))
            except (ValueError, KeyError, OSError, TimeoutError) as error:
                # Per-target source failure; no empty success and no cross-target substitution.
                log_policy = diagnostics()
                logger.error(
                    'INFRASTRUCTURE_SOURCE_FAILED path=%s section=%s targets=%s '
                    'error_type=%s details=%s',
                    path, section, ','.join(names), type(error).__name__,
                    safe_diagnostic_payload({
                        'message': str(error).strip(),
                        'error_type': type(error).__name__,
                    }),
                    exc_info=log_policy.exception_tracebacks,
                )
                problem = Problem(code='domain_source_failed', message='Requested source is unavailable or did not prove the requested identity.')
                return SourcePage(request_digest=request.fingerprint(), status='error', problem=problem)
        return collect


def render(payload):
    data = payload.data.unpack()
    return Report(**{lang: report(data, lang) for lang in LANGUAGES})


def render_pair(payload):
    values = [payload.left.unpack(), payload.right.unpack()]
    combined = {'section': 'compare', 'paths': list(MEMORY_PATHS), 'records': [r for value in values for r in value.get('records', [])], 'sources': values}
    return render(Payload(data=JsonObject.from_value('infrastructure.raw/v1', combined)))


def registration(domain, *, actions_directory: Path, datasets_directory: Path,
                 evidence_directory: Path, tool_catalog_file: Path):
    schemas = tuple(SchemaBinding('infrastructure.' + name + '/v1', model) for name, model in
        (('empty', Empty), ('host', Host), ('pair', Pair), ('selector', Selector), ('query', Query), ('payload', Payload), ('pair-payload', PairPayload), ('report', Report)))
    handlers, tools, collectors, paths = [], [], [], []
    for path, (_, _, collection) in PATHS.items():
        schema = 'infrastructure.selector/v1' if collection else 'infrastructure.host/v1'
        if path == 'inventory.query':
            schema = 'infrastructure.query/v1'
        spec = HandlerSpec(handler_id=path + '.handler', kind='tool', input_schema=schema,
            output_schema='infrastructure.payload/v1', revision='v2-domain-1')
        handlers.append(HandlerBinding(spec, domain.handler(path)))
        tool = ToolSpec(tool_id=path + '.read', description='Read complete ' + path,
            handler_id=spec.handler_id, input_schema=schema, output_schema=spec.output_schema,
            permission_ids=('infrastructure.read',), effect='read', idempotent=True,
            retry_policy_id='infrastructure.once', timeout_ms=90000, resource_lane=path.split('.')[0])
        tools.append(tool)
        collectors.append(CollectorSpec(collector_id=path + '.collector', tool_id=tool.tool_id, data_paths=(path,)))
        freshness = 'infrastructure.topology' if path.startswith('topology.') and path not in {'topology.history','topology.changes'} else 'infrastructure.inventory' if path.startswith('inventory.') else 'infrastructure.live'
        paths.append(DataPathSpec(path_id=path, type_id='infrastructure.data', freshness_policy_id=freshness,
            scope='collection' if collection else 'entity'))
    functions = []
    for name, schema, implementation in (('render', 'payload', render), ('render_pair', 'pair-payload', render_pair)):
        spec = HandlerSpec(handler_id='infrastructure.' + name + '.handler', kind='function',
            input_schema='infrastructure.' + schema + '/v1', output_schema='infrastructure.report/v1', revision='v2-domain-1')
        handlers.append(HandlerBinding(spec, implementation))
        functions.append(FunctionSpec(function_id='infrastructure.' + name, kind='renderer', handler_id=spec.handler_id,
            input_schema=spec.input_schema, output_schema=spec.output_schema))
    actions = []
    steps = (ActionStepSpec(step_id='collect',kind='collector',binding_id='inventory.query.collector',
        arguments=tuple(ActionArgument(argument=name,source='slot',slot=name) for name in Query.model_fields)),
        ActionStepSpec(step_id='render',kind='renderer',binding_id='infrastructure.render',depends_on=('collect',),
            arguments=(ActionArgument(argument='data',source='step',step_id='collect',path=('data',)),)))
    actions.append(ActionSpec(action_id='infrastructure.query',description='Explicit scoped infrastructure query',
        input_schema='infrastructure.query/v1',output_schema='infrastructure.report/v1',steps=steps,
        result_step='render',data_paths=('inventory.query',),nlp_enabled=False))
    action_paths = {'host_status': 'monitoring.host_state', 'host_logs_today': 'monitoring.logs',
        'fleet_resources': 'monitoring.fleet', 'host_group_report': 'monitoring.groups', 'monitoring_summary': 'monitoring.overview',
        'critical_report': 'monitoring.critical', 'host_critical_report': 'monitoring.host_critical'}
    for name, path in action_paths.items():
        collection = PATHS[path][2]
        arg = 'selector' if collection else 'host'
        input_kind = 'selector' if name == 'host_group_report' else 'empty' if collection else 'host'
        binding = (ActionArgument(argument=arg, source='literal', literal_json=json.dumps(domain.fleet.target_id))
                   if input_kind == 'empty' else ActionArgument(argument=arg, source='slot', slot=arg))
        steps = (ActionStepSpec(step_id='collect', kind='collector', binding_id=path + '.collector', arguments=(binding,)),
            ActionStepSpec(step_id='render', kind='renderer', binding_id='infrastructure.render', depends_on=('collect',),
                arguments=(ActionArgument(argument='data', source='step', step_id='collect', path=('data',)),)))
        actions.append(ActionSpec(action_id='monitoring.' + name, description=name.replace('_', ' '),
            input_schema='infrastructure.' + input_kind + '/v1', output_schema='infrastructure.report/v1', steps=steps,
            result_step='render', data_paths=(path,), nlp_enabled=name not in {'critical_report', 'host_critical_report'}))
    steps = tuple(ActionStepSpec(step_id=side, kind='collector', binding_id='monitoring.memory.collector',
        arguments=(ActionArgument(argument='host', source='slot', slot='host_' + slot),)) for side, slot in (('left','a'), ('right','b')))
    steps += (ActionStepSpec(step_id='render', kind='renderer', binding_id='infrastructure.render_pair', depends_on=('left','right'),
        arguments=tuple(ActionArgument(argument=side, source='step', step_id=side, path=('data',)) for side in ('left','right'))),)
    actions.append(ActionSpec(action_id='monitoring.compare_hosts', description='Compare verified host memory',
        input_schema='infrastructure.pair/v1', output_schema='infrastructure.report/v1', steps=steps, result_step='render',
        data_paths=('monitoring.memory',)))
    schema_documents = {binding.schema_ref: binding.describe().document.unpack() for binding in schemas}
    nlp = load_nlp_sources(actions_directory=actions_directory,
        datasets_directory=datasets_directory, evidence_directory=evidence_directory,
        tool_catalog_file=tool_catalog_file, languages=LANGUAGES,
        actions=tuple(actions), schemas=schema_documents)
    actions = [action.model_copy(update={"description":
        nlp.actions[action.action_id.removeprefix('monitoring.')]['description']})
        if action.nlp_enabled else action for action in actions]
    resources = CapabilityResources(capability_id='infrastructure',
        revision='v2-domain-' + nlp.fingerprint[:12],
        engines=('action','evidence_query','investigation','consultation'),
        permissions=(PermissionSpec(permission_id='infrastructure.read', effect='read', description='Read authorized infrastructure'),),
        retries=(RetryPolicySpec(policy_id='infrastructure.once', max_attempts=1, initial_backoff_ms=0, max_backoff_ms=0),),
        freshness=(FreshnessPolicySpec(policy_id='infrastructure.live', max_age_seconds=60, cacheable=False),
                   FreshnessPolicySpec(policy_id='infrastructure.topology', max_age_seconds=604800, cacheable=False),
                   FreshnessPolicySpec(policy_id='infrastructure.inventory', max_age_seconds=86400, cacheable=False)),
        tools=tuple(tools), collectors=tuple(collectors), data_paths=tuple(paths),
        data_types=(DataTypeSpec(type_id='infrastructure.data', schema_ref='infrastructure.payload/v1'),),
        functions=tuple(functions), actions=tuple(actions), datasets=nlp.datasets)
    return CapabilityRegistration(resources, schemas, tuple(handlers))
