import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from nerdush.config import TopologySettings
from nerdush.discovery.snmp_tools import SnmpInterfaceService


def test_snmp_interface_fallback_returns_live_counter_shape_without_secret() -> None:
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
