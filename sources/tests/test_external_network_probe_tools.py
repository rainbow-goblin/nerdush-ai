import shlex
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from nerdush.config import (
    ExternalNetworkDiagnosticTarget,
    NetworkDiscoverySettings,
    TopologySettings,
)
from nerdush.discovery.linux_openssh import SSHCommandResult
from nerdush.discovery.network_probe_tools import (
    NetworkProbeService,
    _external_https_result,
    _external_port_result,
)


class ExternalProbeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = NetworkProbeService(None, TopologySettings(), NetworkDiscoverySettings())
        self.service._execute = AsyncMock(return_value={})
        self.targets = {
            "health.example.com": ExternalNetworkDiagnosticTarget(
                address="93.184.216.34", ports=[443, 8443], path="/health"
            ),
        }

    async def test_https_uses_only_configured_address_port_and_path(self):
        await self.service.query_external("Health.Example.Com.", "http", targets=self.targets, port=8443)

        arguments, command = self.service._execute.call_args.args
        argv = shlex.split(command)
        self.assertEqual(arguments["address"], "93.184.216.34")
        self.assertEqual(arguments["source"], "monitoring")
        self.assertEqual(argv[:2], ["curl", "--disable"])
        self.assertEqual(argv[argv.index("--resolve") + 1], "health.example.com:8443:93.184.216.34")
        self.assertEqual(argv[argv.index("--noproxy") + 1], "*")
        self.assertEqual(argv[argv.index("--output") + 1], "/dev/null")
        self.assertEqual(argv[-1], "https://health.example.com:8443/health")
        self.assertTrue({"-k", "--insecure", "-L", "--location"}.isdisjoint(argv))

    async def test_unregistered_destination_and_port_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "external_probe_target_not_allowed"):
            await self.service.query_external("93.184.216.34", "ping", targets=self.targets)
        with self.assertRaisesRegex(ValueError, "external_probe_port_not_allowed"):
            await self.service.query_external("health.example.com", "http", targets=self.targets, port=80)
        with self.assertRaisesRegex(ValueError, "external_probe_port_not_allowed"):
            await self.service.query_external("health.example.com", "nmap", targets=self.targets, port=80)
        self.service._execute.assert_not_awaited()

    async def test_port_check_uses_exact_configured_destination_and_ports(self):
        await self.service.query_external("health.example.com", "nmap", targets=self.targets)

        arguments, command = self.service._execute.call_args.args
        argv = shlex.split(command)
        self.assertEqual(arguments["ports"], [443, 8443])
        self.assertEqual(argv[:4], ["nmap", "-sT", "-n", "-Pn"])
        self.assertEqual(argv[argv.index("-p") + 1], "443,8443")
        self.assertEqual(argv[-1], "93.184.216.34")

    async def test_route_probe_uses_address_without_resolving_hostname(self):
        await self.service.query_external("health.example.com", "mtr", targets=self.targets)
        _, command = self.service._execute.call_args.args
        self.assertEqual(shlex.split(command)[-1], "93.184.216.34")

    def test_http_status_and_certificate_are_independent(self):
        http = _external_https_result(SSHCommandResult(
            0, '{"http_status":"404","connect_seconds":0.01,"tls_ready_seconds":0.05,"total_seconds":0.06}', ""
        ))
        self.assertEqual(http["http_status"], 404)
        self.assertTrue(http["certificate_verified"])
        self.assertFalse(http["success"])

        untrusted = _external_https_result(SSHCommandResult(
            60, '{"http_status":"000","connect_seconds":0.02,"tls_ready_seconds":0,"total_seconds":0.03}',
            "certificate verification failed",
        ))
        self.assertIsNone(untrusted["http_status"])
        self.assertFalse(untrusted["certificate_verified"])
        self.assertFalse(untrusted["success"])
        self.assertEqual(untrusted["output"], "certificate verification failed")

    def test_missing_port_observations_remain_unknown(self):
        partial = (
            '<nmaprun><host><ports><port protocol="tcp" portid="443"><state state="open"/></port>'
            '</ports></host></nmaprun>'
        )
        result = _external_port_result([443, 8443], SSHCommandResult(0, partial, ""))
        self.assertEqual(result["port_states"], [{"port": 443, "state": "open"}, {"port": 8443, "state": "unknown"}])
        self.assertFalse(result["success"])
