"""Complete deterministic reports. Raw payloads stay in scoped evidence storage."""

import json

LABELS = {
    'en': ('Records', 'Host', 'State', 'Group', 'Service', 'Details', 'unavailable', 'Monitoring'),
    'ru': ('Записи', 'Хост', 'Состояние', 'Группа', 'Сервис', 'Подробности', 'нет данных', 'Мониторинг'),
    'es': ('Registros', 'Host', 'Estado', 'Grupo', 'Servicio', 'Detalles', 'no disponible', 'Monitorización'),
    'pt': ('Registos', 'Host', 'Estado', 'Grupo', 'Serviço', 'Detalhes', 'indisponível', 'Monitorização'),
    'he': ('רשומות', 'מארח', 'מצב', 'קבוצה', 'שירות', 'פרטים', 'לא זמין', 'ניטור'),
}


def cell(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).replace('|', '\\|').replace('\r', '').replace('\n', ' / ')


def table(headers, rows):
    return '\n'.join([' | '.join(map(cell, headers)), ' | '.join('---' for _ in headers)] +
                     [' | '.join(map(cell, row)) for row in rows])


def leaf(value, unavailable):
    if not isinstance(value, dict):
        return unavailable
    if value.get('status') != 'present':
        return unavailable + ' (' + str(value.get('status', 'unmapped')) + ')'
    if 'value' in value:
        return cell(value['value']) + (' ' + value['unit'] if value.get('unit') else '')
    return cell({k: v for k, v in value.items() if k not in {'status', 'service'}})


def report(data, language):
    count, host_label, state_label, group_label, service_label, details, unavailable, title = LABELS[language]
    records, hosts, services = data.get('records', []), data.get('hosts', []), data.get('services', [])
    section = data.get('section', 'overview')
    if section == 'compare':
        paths = data['paths']
        return f'{count}: {len(records)}\n' + table([host_label, 'RAM used %', 'RAM available', 'RAM total', 'Swap total'],
            [[r['host'], *[leaf(r['fields'].get(p), unavailable) for p in paths]] for r in records])
    if section in {'resources', 'status'}:
        rows = []
        for r in records:
            fields = r['fields']
            resources = fields['checkmk.resources.summary'].get('value') or {}
            rows.append([r['host'], leaf(fields['checkmk.host.state'], unavailable),
                         *[leaf(resources.get(key), unavailable) for key in ('cpu','memory','storage','gpu')]])
        result = f'{count}: {len(rows)}\n' + table([host_label, state_label, 'CPU', 'RAM', 'Storage', 'GPU'], rows)
        if section == 'status':
            result += '\n\n' + table([host_label, service_label, state_label, details],
                [[s['host_name'], s['description'], s['state'], s['plugin_output']] for s in services])
        return result
    if section == 'groups':
        rows = [[h['name'], ', '.join(h['groups']) or '—', h['state']] for h in hosts]
        return f'{count}: {len(rows)}\n' + table([host_label, group_label, state_label], rows)
    if section in {'overview', 'critical'}:
        summary = data.get('summary', {})
        result = f"{title}\n{host_label}: {summary.get('hosts', len(hosts))}; {service_label}: {summary.get('services', len(services))}"
        if summary:
            result += '\n' + table([state_label, host_label, service_label], [[s, summary['host_states'][s], summary['service_states'][s]] for s in ('0','1','2','3')])
        problems = [s for s in services if s['state'] == 2]
        result += f'\n\nCRIT: {len(problems)}\n' + table([host_label, service_label, details],
            [[s['host_name'], s['description'], s['plugin_output']] for s in problems])
        outages = [h for h in hosts if h['state'] in (1,2)]
        if outages:
            result += '\n\n' + table([host_label, state_label, details], [[h['name'],h['state'],h['plugin_output']] for h in outages])
        return result
    if section == 'logs':
        lines = data.get('stdout', '').splitlines()
        rows = []
        for line in lines:
            event = json.loads(line)
            rows.append([event.get('__REALTIME_TIMESTAMP',''), event.get('SYSLOG_IDENTIFIER',''), event.get('MESSAGE','')])
        return f'{host_label}: {data["host"]}\n{count}: {len(rows)}\n' + table(['Time (µs)', service_label, details], rows)
    return json.dumps(data, ensure_ascii=False, indent=2)
