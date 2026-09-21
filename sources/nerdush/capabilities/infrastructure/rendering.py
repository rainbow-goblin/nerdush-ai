"""Complete deterministic reports. Raw payloads stay in scoped evidence storage."""

import json
import time

LABELS = {
    'en': ('Records', 'Host', 'State', 'Group', 'Service', 'Details', 'unavailable', 'Monitoring'),
    'ru': ('Записи', 'Хост', 'Состояние', 'Группа', 'Сервис', 'Подробности', 'нет данных', 'Мониторинг'),
    'es': ('Registros', 'Host', 'Estado', 'Grupo', 'Servicio', 'Detalles', 'no disponible', 'Monitorización'),
    'pt': ('Registos', 'Host', 'Estado', 'Grupo', 'Serviço', 'Detalhes', 'indisponível', 'Monitorização'),
    'he': ('רשומות', 'מארח', 'מצב', 'קבוצה', 'שירות', 'פרטים', 'לא זמין', 'ניטור'),
}

CRITICAL_LABELS = {
    'en': ('Critical Check_MK problems', 'Filters: HARD, unacknowledged, outside scheduled downtime',
           'Services', 'Hosts', '✅ No actionable CRIT services.', '✅ No actionable host outages.',
           'Specify one verified host.', 'Check_MK Livestatus query failed.'),
    'ru': ('Критические проблемы Check_MK', 'Фильтры: HARD, без подтверждения, вне планового downtime',
           'Сервисы', 'Хосты', '✅ Нет сервисов CRIT, требующих реакции.', '✅ Нет недоступных хостов, требующих реакции.',
           'Укажите один известный хост.', 'Запрос Check_MK Livestatus не выполнен.'),
    'es': ('Problemas críticos de Check_MK', 'Filtros: HARD, sin confirmar, fuera del tiempo de inactividad programado',
           'Servicios', 'Hosts', '✅ No hay servicios CRIT que requieran acción.', '✅ No hay hosts caídos que requieran acción.',
           'Especifica un host verificado.', 'Falló la consulta a Check_MK Livestatus.'),
    'pt': ('Problemas críticos do Check_MK', 'Filtros: HARD, não reconhecidos, fora da indisponibilidade programada',
           'Serviços', 'Hosts', '✅ Nenhum serviço CRIT requer ação.', '✅ Nenhum host indisponível requer ação.',
           'Indique um host verificado.', 'A consulta ao Check_MK Livestatus falhou.'),
    'he': ('בעיות קריטיות ב-Check_MK', 'מסננים: HARD, ללא אישור, מחוץ להשבתה מתוזמנת',
           'שירותים', 'מארחים', '✅ אין שירותי CRIT הדורשים טיפול.', '✅ אין מארחים מושבתים הדורשים טיפול.',
           'יש לציין מארח מאומת אחד.', 'שאילתת Check_MK Livestatus נכשלה.'),
}


def _age_text(last_state_change):
    try:
        seconds = max(0, int(time.time()) - int(last_state_change))
    except (TypeError, ValueError):
        return 'n/a'
    if seconds < 60:
        return f'{seconds}s'
    if seconds < 3600:
        return f'{seconds // 60}m'
    if seconds < 86_400:
        return f'{seconds // 3600}h'
    return f'{seconds // 86_400}d'


def critical_notice(data, language, *, problem=None):
    """Preserve the direct V1 /live_crit report without model composition."""
    labels = CRITICAL_LABELS.get(language, CRITICAL_LABELS['en'])
    title, filters, services_label, hosts_label, no_services, no_hosts, target_error, source_error = labels
    if problem is not None:
        return target_error if problem == 'target' else source_error
    services, hosts = data.get('services', []), data.get('hosts', [])
    service_lines = [f'{services_label} ({len(services)}):']
    service_lines.extend(f'❗ CRIT {item.get("host_name", "?")} — {item.get("description", "?")} '
        f'({_age_text(item.get("last_state_change"))}): '
        f'{str(item.get("plugin_output") or item.get("long_plugin_output") or "").replace(chr(13), "").replace(chr(10), " / ")}'
        for item in services)
    if not services:
        service_lines.append(no_services)
    host_lines = [f'{hosts_label} ({len(hosts)}):']
    host_lines.extend(f'🚨 {item.get("state_name", item.get("state", "?"))} {item.get("name", "?")} '
        f'({_age_text(item.get("last_state_change"))}): '
        f'{str(item.get("plugin_output") or "").replace(chr(13), "").replace(chr(10), " / ")}'
        for item in hosts)
    if not hosts:
        host_lines.append(no_hosts)
    blocks = [*service_lines, '', *host_lines]
    lines = [title, filters, '']
    omitted = 0
    for index, block in enumerate(blocks):
        if len('\n'.join((*lines, block))) > 3600:
            omitted = len(blocks) - index
            break
        lines.append(block)
    if omitted:
        lines.append(f'… {omitted} more entries omitted')
    return '\n'.join(lines)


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
        problem_states = (1, 2) if section == 'overview' else (2,)
        problems = [service for service in services
                    if service['state'] in problem_states]
        problem_label = 'WARN/CRIT' if section == 'overview' else 'CRIT'
        state_names = {0:'OK',1:'WARN',2:'CRIT',3:'UNKNOWN'}
        result += f'\n\n{problem_label}: {len(problems)}\n' + table(
            [host_label, service_label, state_label, details],
            [[service['host_name'], service['description'],
              state_names.get(service['state'], str(service['state'])),
              service['plugin_output']] for service in problems])
        missing = data.get('missing_hosts', [])
        if missing:
            result += f'\n\n{unavailable}: {len(missing)}\n' + '\n'.join(
                f'- {cell(host)}' for host in missing)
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
