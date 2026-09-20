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
    get_cmd,
    next_cmd,
)

from dataclasses import dataclass, field

@dataclass(frozen=True)
class TopologySettings:
    snmp_community: str = field(repr=False)
    snmp_version: str = '2c'
    snmp_port: int = 161
    snmp_tool_timeout_seconds: float = 5.0
    snmp_tool_retries: int = 0
    snmp_tool_global_concurrency: int = 4
    snmp_tool_batch_size: int = 10

IF_NAME_OID = '1.3.6.1.2.1.31.1.1.1.1'
IF_HIGH_SPEED_OID = '1.3.6.1.2.1.31.1.1.1.15'
IF_HC_IN_OCTETS_OID = '1.3.6.1.2.1.31.1.1.1.6'
IF_HC_OUT_OCTETS_OID = '1.3.6.1.2.1.31.1.1.1.10'
IF_ADMIN_STATUS_OID = '1.3.6.1.2.1.2.2.1.7'
IF_OPER_STATUS_OID = '1.3.6.1.2.1.2.2.1.8'
IF_IN_DISCARDS_OID = '1.3.6.1.2.1.2.2.1.13'
IF_IN_ERRORS_OID = '1.3.6.1.2.1.2.2.1.14'
IF_OUT_DISCARDS_OID = '1.3.6.1.2.1.2.2.1.19'
IF_OUT_ERRORS_OID = '1.3.6.1.2.1.2.2.1.20'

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
    '''Bounded SNMPv2c interface counter collector for fallback use.'''

    def __init__(self, settings: TopologySettings) -> None:
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.snmp_tool_global_concurrency)

    async def probe_system(self, address):
        address = str(ipaddress.ip_address(address))
        engine = SnmpEngine()
        try:
            target_class = Udp6TransportTarget if ':' in address else UdpTransportTarget
            target = await target_class.create((address,self.settings.snmp_port),
                timeout=self.settings.snmp_tool_timeout_seconds,retries=0)
            async with self._semaphore:
                values = await asyncio.wait_for(_get(engine,target,self.settings,[ObjectType(ObjectIdentity(oid)) for oid in
                    ('1.3.6.1.2.1.1.1.0','1.3.6.1.2.1.1.2.0')]),self.settings.snmp_tool_timeout_seconds+1)
            if len(values)!=2:
                raise ValueError('snmp_system_response_incomplete')
            return {'available':True,'sys_description':_pretty(values[0]),'sys_object_id':_pretty(values[1])}
        except Exception:
            return {'available':False,'error':'snmp_probe_unavailable'}
        finally:
            engine.close_dispatcher()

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
        except Exception:  # noqa: BLE001 - bounded transport failures
            return {
                'error': 'snmp_transport_error', 'host': host,
                'address': target_address,
            }
        finally:
            engine.close_dispatcher()

        collected_epoch = time.time()
        return {
            'host': host, 'address': target_address, 'source': 'snmp-v2c',
            'fallback_from': fallback_from or None, 'operation': 'interfaces',
            'collected_at': datetime.fromtimestamp(
                collected_epoch, tz=timezone.utc
            ).isoformat(),
            'collected_epoch': collected_epoch, 'interface_count': len(interfaces),
            'interfaces': interfaces,
        }

    async def _collect_interfaces(
        self, engine: SnmpEngine, target: Any
    ) -> list[dict[str, Any]]:
        names = await self._walk_if_names(engine, target)
        selected = list(names.items())
        values: dict[int, dict[str, int | None]] = {index: {} for index, _ in selected}
        for offset in range(0, len(selected), self.settings.snmp_tool_batch_size):
            batch = selected[offset : offset + self.settings.snmp_tool_batch_size]
            var_binds: list[ObjectType] = []
            references: list[tuple[int, str]] = []
            for index, _ in batch:
                for counter_name, oid in _COUNTERS:
                    var_binds.append(ObjectType(ObjectIdentity(f'{oid}.{index}')))
                    references.append((index, counter_name))
            if not var_binds:
                continue
            response = await _get(engine, target, self.settings, var_binds)
            for (index, counter_name), value in zip(references, response, strict=True):
                values[index][counter_name] = _integer(value)

        return [
            {'index': index, 'name': name, **values[index]}
            for index, name in selected
        ]

    async def _walk_if_names(
        self, engine: SnmpEngine, target: Any
    ) -> dict[int, str]:
        result: dict[int, str] = {}
        cursor = IF_NAME_OID
        while True:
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
            prefix = IF_NAME_OID + '.'
            if not identifier.startswith(prefix):
                break
            try:
                index = int(identifier.rsplit('.', 1)[1])
            except ValueError:
                break
            if index in result or tuple(map(int, identifier.split('.'))) <= tuple(map(int, cursor.split('.'))):
                raise ValueError('snmp_walk_did_not_advance')
            result[index] = _pretty(value)
            cursor = identifier
        return result


def _community(settings: TopologySettings) -> CommunityData:
    return CommunityData(
        settings.snmp_community, mpModel=0 if settings.snmp_version == '1' else 1
    )


async def _get(
    engine: SnmpEngine, target: Any, settings: TopologySettings,
    var_binds: list[ObjectType],
) -> list[Any]:
    error_indication, error_status, error_index, response = await get_cmd(
        engine, _community(settings), target, ContextData(), *var_binds, lookupMib=False
    )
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
