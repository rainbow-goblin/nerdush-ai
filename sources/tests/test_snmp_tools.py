import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from nerdush.config import TopologySettings
from nerdush.discovery.snmp_tools import (
    ENTITY_DESCRIPTION_OID, IF_OUT_ERRORS_OID, SnmpInterfaceService,
    _walk_entity_descriptions, _validated_subtree,
)


# Regression case: subtree rejects invalid or outside cursor.
def test_subtree_rejects_invalid_or_outside_cursor() -> None:
    import pytest

    assert _validated_subtree('1.3.6.1.2.1.4', '1.3.6.1.2.1.4.1.0') == (
        '1.3.6.1.2.1.4', '1.3.6.1.2.1.4.1.0',
    )
    for root, cursor in (
        ('1.3.6.1.2.1.4', '1.3.6.1.2.1.5.1'),
        ('1.3.6.1.2.1.4><set', ''),
        ('1.3.6.1.6.3.18', ''),
    ):
        with pytest.raises(ValueError):
            _validated_subtree(root, cursor)


# Regression case: subtree pages resume without skipping rows.
def test_subtree_pages_resume_without_skipping_rows() -> None:
    # Run the requested value.
    async def run() -> None:
        service = SnmpInterfaceService(TopologySettings())
        engine = MagicMock()
        root = '1.3.6.1.2.1.4'
        entries = [(f'{root}.{i}', str(i)) for i in range(1, 6)]

        # Set up the test scenario for walk.
        async def walk(_engine, _target, _settings, _root, limit, *, start_oid):
            following = entries if start_oid == root else [
                item for item in entries if int(item[0].split('.')[-1]) > int(start_oid.split('.')[-1])
            ]
            for item in following[:limit]:
                yield item

        with (
            patch('nerdush.discovery.snmp_tools.SnmpEngine', return_value=engine),
            patch('nerdush.discovery.snmp_tools.UdpTransportTarget.create', new=AsyncMock(return_value=object())),
            patch('nerdush.discovery.snmp_tools._walk_column', new=walk),
        ):
            first = await service.query_subtree(host='node1', address='192.0.2.1', profile='ip', limit=2)
            second = await service.query_subtree(host='node1', address='192.0.2.1', profile='ip', cursor=first['next_cursor'], limit=2)
            third = await service.query_subtree(host='node1', address='192.0.2.1', profile='ip', cursor=second['next_cursor'], limit=2)
        assert [row['value'] for page in (first, second, third) for row in page['rows']] == list('12345')
        assert first['coverage']['complete'] is False
        assert second['next_cursor'] == f'{root}.4'
        assert third['next_cursor'] is None
        assert third['coverage']['complete'] is True

    asyncio.run(run())


# Regression case: snmp interface fallback returns live counter shape without secret.
def test_snmp_interface_fallback_returns_live_counter_shape_without_secret() -> None:
    # Run the requested value.
    async def run() -> None:
        service = SnmpInterfaceService(TopologySettings(snmp_tool_timeout_seconds=3))
        engine = MagicMock()
        target = object()
        with (
            patch("nerdush.discovery.snmp_tools.SnmpEngine", return_value=engine),
            patch(
                "nerdush.discovery.snmp_tools.UdpTransportTarget.create",
                new=AsyncMock(return_value=target),
            ),
            patch.object(
                service,
                "_collect_interfaces",
                new=AsyncMock(
                    return_value=[
                        {
                            "index": 17,
                            "name": "xe-0/0/17",
                            "in_errors": 2,
                            "out_errors": 0,
                        }
                    ]
                ),
            ),
        ):
            result = await service.query_interfaces(
                host="ex4550-01",
                address="192.168.22.244",
                fallback_from="netconf_host_busy",
            )
        assert result["source"] == "snmp-v2c"
        assert result["fallback_from"] == "netconf_host_busy"
        assert result["interface_count"] == 1
        assert result["interfaces"][0]["in_errors"] == 2
        assert "community" not in result
        engine.close_dispatcher.assert_called_once()

    asyncio.run(run())


# Regression case: outgoing errors use if mib interface entry.
def test_outgoing_errors_use_if_mib_interface_entry() -> None:
    # Missing the .2 here returns the wrong subtree and silently loses errors.
    assert IF_OUT_ERRORS_OID == '1.3.6.1.2.1.2.2.1.20'


# Regression case: snmp inventory preserves more than 128 components.
def test_snmp_inventory_preserves_more_than_128_components() -> None:
    # Run the requested value.
    async def run() -> None:
        service = SnmpInterfaceService(TopologySettings())

        # Set up the test scenario for walk.
        async def walk(*_args):
            for index in range(1, 131):
                yield f'1.3.6.1.2.1.47.1.1.1.1.2.{index}', f'Component {index}'

        # Retrieve the requested value.
        async def get(_engine, _target, _settings, var_binds):
            if len(var_binds) == 4:
                return ['Supermicro switch', '1.3.6.1.4.1.10876', '9', 'sm-55-310']
            # ENTITY-MIB field order: containedIn, class, name, revisions,
            # serial number, manufacturer, model, isFRU.
            return (
                ['0', '3', 'Chassis', '', '', '', 'ABC123', 'Supermicro', 'SSE', '1']
                * (len(var_binds) // 10)
            )

        with (
            patch('nerdush.discovery.snmp_tools._walk_entity_descriptions', new=walk),
            patch('nerdush.discovery.snmp_tools._get', new=get),
        ):
            system, components = await service._collect_inventory(
                MagicMock(), object()
            )
        assert system['name'] == 'sm-55-310'
        assert len(components) == 130
        assert components[0] == {
            'index': 1, 'description': 'Component 1', 'contained_in': '0',
            'class': '3', 'name': 'Chassis', 'serial_number': 'ABC123',
            'manufacturer': 'Supermicro', 'model': 'SSE', 'is_fru': '1',
        }
        assert components[-1]['index'] == 130

    asyncio.run(run())


# Regression case: entity walk has no row limit.
def test_entity_walk_has_no_row_limit() -> None:
    # Run the requested value.
    async def run() -> None:
        # Set up the test scenario for bulk.
        async def bulk(*_args, **kwargs):
            assert kwargs['maxRows'] == 0
            yield None, 0, 0, [(f'{ENTITY_DESCRIPTION_OID}.1', 'Chassis')]

        with (
            patch('nerdush.discovery.snmp_tools.bulk_walk_cmd', new=bulk),
            patch('nerdush.discovery.snmp_tools._community', return_value=object()),
        ):
            rows = [
                row async for row in _walk_entity_descriptions(
                    MagicMock(), object(), TopologySettings()
                )
            ]
        assert rows == [(f'{ENTITY_DESCRIPTION_OID}.1', 'Chassis')]

    asyncio.run(run())


# Regression case: standard snmp tables preserve units and lldp port index.
def test_standard_snmp_tables_preserve_units_and_lldp_port_index() -> None:
    # Run the requested value.
    async def run() -> None:
        from nerdush.discovery.snmp_tools import LLDP_CHASSIS_OID, STORAGE_DESCRIPTION_OID

        service = SnmpInterfaceService(TopologySettings())

        # Set up the test scenario for walk.
        async def walk(_engine, _target, _settings, root, _limit):
            if root.startswith(LLDP_CHASSIS_OID.rsplit('.', 1)[0]):
                value = {
                    '5': 'switch-id', '7': 'xe-0/0/7',
                    '9': 'next-switch', '10': 'uplink',
                }[root.rsplit('.', 1)[-1]]
                yield f'{root}.44.7.2', value
            else:
                value = {
                    '2': 'ram', '3': 'RAM', '4': '1024',
                    '5': '4096', '6': '2048',
                }[root.rsplit('.', 1)[-1]]
                yield f'{root}.12', value

        with patch('nerdush.discovery.snmp_tools._walk_column', new=walk):
            neighbors, limited = await service._collect_table(
                MagicMock(), object(), LLDP_CHASSIS_OID,
                {'remote_port': '7', 'remote_system': '9', 'remote_description': '10'},
            )
            storage, _ = await service._collect_table(
                MagicMock(), object(), STORAGE_DESCRIPTION_OID,
                {'type_oid': '2', 'allocation_units': '4', 'size_units': '5', 'used_units': '6'},
            )
        assert neighbors[0]['local_port_number'] == '7'
        assert neighbors[0]['remote_system'] == 'next-switch'
        assert storage[0]['allocation_units'] == '1024'
        assert storage[0]['used_units'] == '2048'
        assert limited is False

    asyncio.run(run())


# Regression case: host resources storage handles observed pf01 table size.
def test_host_resources_storage_handles_observed_pf01_table_size() -> None:
    # Run the requested value.
    async def run() -> None:
        from nerdush.discovery.snmp_tools import STORAGE_DESCRIPTION_OID, STORAGE_FIELDS

        service = SnmpInterfaceService(TopologySettings())

        # Set up the test scenario for walk.
        async def walk(_engine, _target, _settings, root, limit):
            for index in range(1, min(751, limit) + 1):
                yield f'{root}.{index}', str(index)

        with patch('nerdush.discovery.snmp_tools._walk_column', new=walk):
            rows, limited = await service._collect_table(
                MagicMock(), object(), STORAGE_DESCRIPTION_OID, STORAGE_FIELDS
            )
        assert len(rows) == 751
        assert rows[750]['used_units'] == '751'
        assert limited is False

    asyncio.run(run())
