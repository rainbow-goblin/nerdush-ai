from __future__ import annotations

import asyncio
import ipaddress
import time
from datetime import datetime, timezone
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    Udp6TransportTarget,
    UdpTransportTarget,
    bulk_walk_cmd,
    get_cmd,
    next_cmd,
)

from nerdush.config import TopologySettings

IF_NAME_OID = '1.3.6.1.2.1.31.1.1.1.1'
IF_DESCRIPTION_OID = '1.3.6.1.2.1.2.2.1.2'
IF_HIGH_SPEED_OID = '1.3.6.1.2.1.31.1.1.1.15'
IF_HC_IN_OCTETS_OID = '1.3.6.1.2.1.31.1.1.1.6'
IF_HC_OUT_OCTETS_OID = '1.3.6.1.2.1.31.1.1.1.10'
IF_ADMIN_STATUS_OID = '1.3.6.1.2.1.2.2.1.7'
IF_OPER_STATUS_OID = '1.3.6.1.2.1.2.2.1.8'
IF_IN_DISCARDS_OID = '1.3.6.1.2.1.2.2.1.13'
IF_IN_ERRORS_OID = '1.3.6.1.2.1.2.2.1.14'
IF_OUT_DISCARDS_OID = '1.3.6.1.2.1.2.2.1.19'
IF_OUT_ERRORS_OID = '1.3.6.1.2.1.2.2.1.20'

# SNMPv2-MIB and ENTITY-MIB (RFC 3418 / RFC 4133). Implementations may
# expose only a subset of physical components; never infer an empty chassis.
SYSTEM_OIDS = {
    'description': '1.3.6.1.2.1.1.1.0',
    'object_id': '1.3.6.1.2.1.1.2.0',
    'uptime_ticks': '1.3.6.1.2.1.1.3.0',
    'name': '1.3.6.1.2.1.1.5.0',
}
ENTITY_DESCRIPTION_OID = '1.3.6.1.2.1.47.1.1.1.1.2'
ENTITY_FIELDS = {
    'contained_in': '4', 'class': '5', 'name': '7',
    'hardware_revision': '8', 'firmware_revision': '9',
    'software_revision': '10', 'serial_number': '11',
    'manufacturer': '12', 'model': '13', 'is_fru': '16',
}
SENSOR_TYPE_OID = '1.3.6.1.2.1.99.1.1.1.1'
SENSOR_FIELDS = {
    'scale': '2', 'precision': '3', 'value': '4',
    'oper_status': '5', 'units': '6', 'value_timestamp': '7',
}
STORAGE_DESCRIPTION_OID = '1.3.6.1.2.1.25.2.3.1.3'
STORAGE_FIELDS = {
    'type_oid': '2', 'allocation_units': '4', 'size_units': '5', 'used_units': '6',
}
LLDP_CHASSIS_OID = '1.0.8802.1.1.2.1.4.1.1.5'
LLDP_FIELDS = {'remote_port': '7', 'remote_system': '9', 'remote_description': '10'}
VLAN_NAME_OID = '1.3.6.1.2.1.17.7.1.4.3.1.1'
FDB_MAC_OID = '1.3.6.1.2.1.17.4.3.1.1'
FDB_FIELDS = {'bridge_port': '2', 'status': '3'}

_COUNTERS = (
    ('speed_mbps', IF_HIGH_SPEED_OID),
    ('in_octets', IF_HC_IN_OCTETS_OID),
    ('out_octets', IF_HC_OUT_OCTETS_OID),
    ('admin_status', IF_ADMIN_STATUS_OID),
    ('oper_status', IF_OPER_STATUS_OID),
    ('in_discards', IF_IN_DISCARDS_OID),
    ('in_errors', IF_IN_ERRORS_OID),
    ('out_discards', IF_OUT_DISCARDS_OID),
    ('out_errors', IF_OUT_ERRORS_OID),
)


class SnmpInterfaceService:
    '''Bounded read-only SNMP interface and physical inventory collector.'''

    def __init__(self, settings: TopologySettings) -> None:
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.snmp_tool_global_concurrency)

    async def query_inventory(self, *, host: str, address: str) -> dict[str, Any]:
        try:
            target_address = str(ipaddress.ip_address(address))
        except ValueError:
            return {'error': 'snmp_invalid_target_address', 'host': host}
        engine = SnmpEngine()
        try:
            target_class = (
                Udp6TransportTarget if ipaddress.ip_address(target_address).version == 6
                else UdpTransportTarget
            )
            target = await target_class.create(
                (target_address, self.settings.snmp_port),
                timeout=self.settings.snmp_tool_timeout_seconds,
                retries=self.settings.snmp_tool_retries,
            )
            async with self._semaphore:
                identity, components, has_more = await self._collect_inventory(engine, target)
        except TimeoutError:
            return {'error': 'snmp_timeout', 'host': host, 'address': target_address}
        except Exception as exc:  # noqa: BLE001 - transport/agent failure
            return {
                'error': 'snmp_transport_error', 'host': host,
                'address': target_address, 'detail': str(exc)[:300],
            }
        finally:
            engine.close_dispatcher()
        collected_epoch = time.time()
        return {
            'host': host, 'address': target_address,
            'source': 'snmp-v1' if self.settings.snmp_version == '1' else 'snmp-v2c',
            'operation': 'inventory',
            'collected_at': datetime.fromtimestamp(collected_epoch, tz=timezone.utc).isoformat(),
            'collected_epoch': collected_epoch,
            'system': identity,
            'entity_mib_supported': bool(components),
            'component_count': len(components),
            'components': components,
            'coverage': {
                'complete': bool(components) and not has_more,
                'entity_mib_supported': bool(components),
                'truncated': has_more,
                'max_components': self.settings.snmp_tool_max_components,
            },
        }

    async def query_standard(
        self, *, host: str, address: str, operation: str
    ) -> dict[str, Any]:
        """Collect a bounded standards-defined SNMP table, if supported."""
        if operation not in {
            'sensors', 'storage', 'system', 'neighbors', 'vlan_names', 'mac_table'
        }:
            return {'error': 'snmp_operation_not_allowed', 'host': host}
        try:
            target_address = str(ipaddress.ip_address(address))
        except ValueError:
            return {'error': 'snmp_invalid_target_address', 'host': host}
        engine = SnmpEngine()
        try:
            target_class = (
                Udp6TransportTarget if ipaddress.ip_address(target_address).version == 6
                else UdpTransportTarget
            )
            target = await target_class.create(
                (target_address, self.settings.snmp_port),
                timeout=self.settings.snmp_tool_timeout_seconds,
                retries=self.settings.snmp_tool_retries,
            )
            async with self._semaphore:
                if operation == 'system':
                    values = await _get(
                        engine, target, self.settings,
                        [ObjectType(ObjectIdentity(oid)) for oid in SYSTEM_OIDS.values()],
                    )
                    rows: Any = {
                        field: _snmp_value(value)
                        for field, value in zip(SYSTEM_OIDS, values, strict=False)
                    }
                    limited = False
                else:
                    root, fields = {
                        'sensors': (SENSOR_TYPE_OID, SENSOR_FIELDS),
                        'storage': (STORAGE_DESCRIPTION_OID, STORAGE_FIELDS),
                        'neighbors': (LLDP_CHASSIS_OID, LLDP_FIELDS),
                        'vlan_names': (VLAN_NAME_OID, {}),
                        'mac_table': (FDB_MAC_OID, FDB_FIELDS),
                    }[operation]
                    rows, limited = await self._collect_table(engine, target, root, fields)
        except TimeoutError:
            return {'error': 'snmp_timeout', 'host': host, 'address': target_address}
        except Exception as exc:  # noqa: BLE001 - bounded transport/agent errors
            return {
                'error': 'snmp_transport_error', 'host': host,
                'address': target_address, 'detail': str(exc)[:300],
            }
        finally:
            engine.close_dispatcher()
        return {
            'host': host, 'address': target_address, 'source': 'snmp',
            'operation': operation, 'collected_epoch': time.time(),
            'data': rows, 'row_count': len(rows) if isinstance(rows, list) else None,
            'coverage': {
                'supported': (
                    any(value is not None for value in rows.values())
                    if isinstance(rows, dict) else bool(rows)
                ),
                'complete': (
                    all(value is not None for value in rows.values())
                    if isinstance(rows, dict) else (
                        bool(rows) and all(
                            all(field in row for field in fields)
                            for row in rows
                        )
                    )
                ) and not limited,
                'truncated': limited,
                'max_rows': self.settings.snmp_tool_max_table_rows,
            },
        }

    async def _collect_table(
        self, engine: SnmpEngine, target: Any, root: str,
        fields: dict[str, str],
    ) -> tuple[list[dict[str, Any]], bool]:
        limit = self.settings.snmp_tool_max_table_rows
        primary = [
            (oid[len(root) + 1:], _snmp_value(value))
            async for oid, value in _walk_column(engine, target, self.settings, root, limit + 1)
        ]
        limited = len(primary) > limit
        prefix = root.rsplit('.', 1)[0]
        label = {
            STORAGE_DESCRIPTION_OID: 'description',
            SENSOR_TYPE_OID: 'type',
            LLDP_CHASSIS_OID: 'remote_chassis',
            VLAN_NAME_OID: 'vlan_name',
            FDB_MAC_OID: 'mac_address',
        }[root]
        rows: list[dict[str, Any]] = [
            {'index': index, label: value} for index, value in primary[:limit]
        ]
        by_index = {row['index']: row for row in rows}
        for row in rows:
            if root == VLAN_NAME_OID:
                row['vlan_id'] = row['index']
            if root == FDB_MAC_OID:
                try:
                    octets = [int(item) for item in row['index'].split('.')]
                    if len(octets) == 6 and all(0 <= item <= 255 for item in octets):
                        row['mac_address'] = ':'.join(f'{item:02x}' for item in octets)
                except ValueError:
                    pass
            if root == LLDP_CHASSIS_OID:
                # LLDP remote index: timeMark.localPortNum.remoteIndex.
                index_parts = row['index'].split('.')
                if len(index_parts) == 3:
                    row['local_port_number'] = index_parts[1]
        if self.settings.snmp_version == '1' and fields:
            # GETBULK is unavailable in v1; keep GETs bounded per row.
            for row in rows:
                readings = await _get(
                    engine, target, self.settings,
                    [ObjectType(ObjectIdentity(f'{prefix}.{suffix}.{row["index"]}'))
                     for suffix in fields.values()],
                )
                for field, raw in zip(fields, readings, strict=False):
                    if (value := _snmp_value(raw)) is not None:
                        row[field] = value
        else:
            # Walk each column with GETBULK: a 751-row host-storage table no
            # longer requires 751 sequential requests or a 128-row cutoff.
            for field, suffix in fields.items():
                column = f'{prefix}.{suffix}'
                async for oid, raw in _walk_column(
                    engine, target, self.settings, column, limit + 1
                ):
                    row = by_index.get(oid[len(column) + 1:])
                    if row is not None and (value := _snmp_value(raw)) is not None:
                        row[field] = value
        return rows, limited

    async def _collect_inventory(
        self, engine: SnmpEngine, target: Any
    ) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
        identity_values = await _get(
            engine, target, self.settings,
            [ObjectType(ObjectIdentity(oid)) for oid in SYSTEM_OIDS.values()],
        )
        identity = {
            field: _snmp_value(value)
            for field, value in zip(SYSTEM_OIDS, identity_values, strict=False)
        }
        descriptions: list[tuple[int, str]] = []
        # Probe one extra entry to distinguish an exact limit from truncation.
        async for oid, value in _walk_entity_descriptions(
            engine, target, self.settings,
            self.settings.snmp_tool_max_components + 1,
        ):
            try:
                index = int(oid.rsplit('.', 1)[-1])
            except ValueError:
                continue
            descriptions.append((index, _pretty(value)))
        has_more = len(descriptions) > self.settings.snmp_tool_max_components
        descriptions = descriptions[: self.settings.snmp_tool_max_components]
        components: list[dict[str, Any]] = []
        base = ENTITY_DESCRIPTION_OID.rsplit('.', 1)[0]
        # Keep GET PDUs small: ten ENTITY-MIB columns per physical component.
        component_batch_size = min(self.settings.snmp_tool_batch_size, 2)
        for offset in range(0, len(descriptions), component_batch_size):
            batch = descriptions[offset : offset + component_batch_size]
            references = [(index, field) for index, _ in batch for field in ENTITY_FIELDS]
            values = await _get(
                engine, target, self.settings,
                [ObjectType(ObjectIdentity(f'{base}.{suffix}.{index}'))
                 for index, field in references for suffix in (ENTITY_FIELDS[field],)],
            )
            details: dict[int, dict[str, Any]] = {
                index: {'index': index, 'description': description}
                for index, description in batch
            }
            for (index, field), value in zip(references, values, strict=False):
                parsed = _snmp_value(value)
                if parsed is not None:
                    details[index][field] = parsed
            components.extend(details[index] for index, _ in batch)
        return identity, components, has_more

    async def query_interfaces(
        self, *, host: str, address: str, fallback_from: str = ''
    ) -> dict[str, Any]:
        try:
            target_address = str(ipaddress.ip_address(address))
        except ValueError:
            return {'error': 'snmp_invalid_target_address', 'host': host}

        engine = SnmpEngine()
        try:
            target_class = (
                Udp6TransportTarget
                if ipaddress.ip_address(target_address).version == 6
                else UdpTransportTarget
            )
            target = await target_class.create(
                (target_address, self.settings.snmp_port),
                timeout=self.settings.snmp_tool_timeout_seconds,
                retries=self.settings.snmp_tool_retries,
            )
            async with self._semaphore:
                interfaces = await self._collect_interfaces(engine, target)
        except TimeoutError:
            return {'error': 'snmp_timeout', 'host': host, 'address': target_address}
        except Exception as exc:  # noqa: BLE001 - bounded transport failures
            return {
                'error': 'snmp_transport_error', 'host': host,
                'address': target_address, 'detail': str(exc)[:300],
            }
        finally:
            engine.close_dispatcher()

        collected_epoch = time.time()
        return {
            'host': host, 'address': target_address,
            'source': 'snmp-v1' if self.settings.snmp_version == '1' else 'snmp-v2c',
            'fallback_from': fallback_from or None, 'operation': 'interfaces',
            'collected_at': datetime.fromtimestamp(
                collected_epoch, tz=timezone.utc
            ).isoformat(),
            'collected_epoch': collected_epoch, 'interface_count': len(interfaces),
            # If the bound is reached, more interfaces may exist. State this
            # explicitly rather than claiming the returned list is complete.
            'coverage': {
                'supported': bool(interfaces),
                'complete': bool(interfaces) and len(interfaces) < self.settings.snmp_tool_max_interfaces,
                'limit_reached': len(interfaces) >= self.settings.snmp_tool_max_interfaces,
                'max_interfaces': self.settings.snmp_tool_max_interfaces,
            },
            'interfaces': interfaces,
        }

    async def _collect_interfaces(
        self, engine: SnmpEngine, target: Any
    ) -> list[dict[str, Any]]:
        names = await self._walk_if_names(engine, target)
        if not names:
            names = await self._walk_if_names(engine, target, oid_root=IF_DESCRIPTION_OID)
        selected = list(names.items())[: self.settings.snmp_tool_max_interfaces]
        values: dict[int, dict[str, int | None]] = {index: {} for index, _ in selected}
        interface_batch_size = min(self.settings.snmp_tool_batch_size, 2)
        for offset in range(0, len(selected), interface_batch_size):
            batch = selected[offset : offset + interface_batch_size]
            var_binds: list[ObjectType] = []
            references: list[tuple[int, str]] = []
            for index, _ in batch:
                for field, oid in _COUNTERS:
                    var_binds.append(ObjectType(ObjectIdentity(f'{oid}.{index}')))
                    references.append((index, field))
            if not var_binds:
                continue
            response = await _get(engine, target, self.settings, var_binds)
            for (index, field), value in zip(references, response, strict=False):
                values[index][field] = _integer(value)

        return [
            {'index': index, 'name': name, **values[index]}
            for index, name in selected
        ]

    async def _walk_if_names(
        self, engine: SnmpEngine, target: Any, *, oid_root: str = IF_NAME_OID
    ) -> dict[int, str]:
        result: dict[int, str] = {}
        cursor = oid_root
        for _ in range(self.settings.snmp_tool_max_interfaces):
            error_indication, error_status, error_index, var_binds = await next_cmd(
                engine, _community(self.settings), target, ContextData(),
                ObjectType(ObjectIdentity(cursor)), lookupMib=False,
                lexicographicMode=False,
            )
            _raise_snmp_error(error_indication, error_status, error_index)
            if not var_binds:
                break
            oid, value = var_binds[0]
            identifier = _pretty(oid)
            prefix = oid_root + '.'
            if not identifier.startswith(prefix):
                break
            try:
                index = int(identifier.rsplit('.', 1)[1])
            except ValueError:
                break
            result[index] = _pretty(value)
            cursor = identifier
        return result


def _community(settings: TopologySettings) -> CommunityData:
    return CommunityData(
        settings.snmp_community, mpModel=0 if settings.snmp_version == '1' else 1
    )


async def _walk_entity_descriptions(
    engine: SnmpEngine, target: Any, settings: TopologySettings, limit: int
):
    async for row in _walk_column(
        engine, target, settings, ENTITY_DESCRIPTION_OID, limit
    ):
        yield row


async def _walk_column(
    engine: SnmpEngine, target: Any, settings: TopologySettings,
    root: str, limit: int,
):
    prefix = root + '.'
    if settings.snmp_version != '1':
        async for indication, status, error_index, bindings in bulk_walk_cmd(
            engine, _community(settings), target, ContextData(),
            0, min(16, limit), ObjectType(ObjectIdentity(root)),
            lookupMib=False, lexicographicMode=False,
            maxRows=limit,
        ):
            _raise_snmp_error(indication, status, error_index)
            for oid, value in bindings:
                identifier = _pretty(oid)
                if identifier.startswith(prefix):
                    yield identifier, value
        return
    cursor = root
    for _ in range(limit):
        indication, status, error_index, bindings = await next_cmd(
            engine, _community(settings), target, ContextData(),
            ObjectType(ObjectIdentity(cursor)), lookupMib=False,
            lexicographicMode=False,
        )
        _raise_snmp_error(indication, status, error_index)
        if not bindings:
            break
        oid, value = bindings[0]
        identifier = _pretty(oid)
        if not identifier.startswith(prefix):
            break
        yield identifier, value
        cursor = identifier


def _snmp_value(value: Any) -> str | None:
    if value is None:
        return None
    rendered = _pretty(value).strip()
    if not rendered or rendered.startswith(('No Such ', 'noSuch', 'endOfMib')):
        return None
    return rendered


async def _get(
    engine: SnmpEngine, target: Any, settings: TopologySettings,
    var_binds: list[ObjectType],
) -> list[Any]:
    error_indication, error_status, error_index, response = await get_cmd(
        engine, _community(settings), target, ContextData(), *var_binds, lookupMib=False
    )
    if settings.snmp_version == '1' and 'nosuchname' in _pretty(error_status).lower():
        # SNMPv1 rejects the entire multi-varbind GET when one optional MIB
        # column is absent; collect the remaining columns individually.
        values: list[Any] = []
        for var_bind in var_binds:
            indication, status, index, items = await get_cmd(
                engine, _community(settings), target, ContextData(),
                var_bind, lookupMib=False,
            )
            if 'nosuchname' in _pretty(status).lower():
                values.append(None)
                continue
            _raise_snmp_error(indication, status, index)
            values.append(items[0][1] if items else None)
        return values
    _raise_snmp_error(error_indication, error_status, error_index)
    return [value for _, value in response]


def _raise_snmp_error(error_indication: Any, error_status: Any, error_index: Any) -> None:
    if error_indication:
        raise RuntimeError(_pretty(error_indication)[:200])
    if error_status:
        detail = _pretty(error_status)
        if error_index:
            detail = f'{detail} at index {int(error_index)}'
        raise RuntimeError(detail[:200])


def _pretty(value: Any) -> str:
    pretty_print = getattr(value, 'prettyPrint', None)
    return str(pretty_print() if callable(pretty_print) else value)


def _integer(value: Any) -> int | None:
    try:
        return int(_pretty(value))
    except (TypeError, ValueError):
        return None
