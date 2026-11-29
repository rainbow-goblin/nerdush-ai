"""RDAP registration lookup tests using only mocked registry responses."""

import unittest

import httpx

from nerdush.discovery.rdap import RdapService


_IP = "8.8.8.8"
_IANA = "https://data.iana.org/rdap/ipv4.json"
_REGISTRY = "https://registry.example/rdap/ip/8.8.8.8"
_TRANSFER = "https://transfer.example/rdap/ip/8.8.8.8"
_BOOTSTRAP = {
    "services": [
        [["8.0.0.0/8"], ["https://fallback.example/"]],
        [["8.8.0.0/16"], ["http://registry.example/rdap/", "https://registry.example/rdap/"]],
        [["1.0.0.0/8"], ["https://transfer.example/rdap/"]],
    ],
}
_REGISTRATION = {
    "objectClassName": "ip network",
    "name": "Example allocation",
    "handle": "EXAMPLE-NET",
    "startAddress": "8.8.8.0",
    "endAddress": "8.8.8.255",
    "country": "US",
    "entities": [
        {"roles": ["abuse"], "vcardArray": ["vcard", [["org", {}, "text", "Contact"]]]},
        {"roles": ["registrant"], "vcardArray": ["vcard", [["org", {}, "text", "Example ISP"]]]},
    ],
}


class _Redis:
    def __init__(self):
        self.values = {}
        self.ttls = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, *, ex):
        self.values[key] = value
        self.ttls[key] = ex


class RdapServiceTest(unittest.IsolatedAsyncioTestCase):
    def make_service(self, responses, *, ipv6=False, max_response_bytes=4096):
        calls = []

        def request(req):
            url = str(req.url)
            calls.append(url)
            self.assertIn(url, responses)
            self.assertIn("application/rdap+json", req.headers["accept"])
            return responses[url]()

        client = httpx.AsyncClient(transport=httpx.MockTransport(request))
        self.addAsyncCleanup(client.aclose)
        redis = _Redis()
        service = RdapService(
            redis, cache_prefix="network", timeout_seconds=1, cache_ttl_seconds=60,
            max_response_bytes=max_response_bytes, ipv6=ipv6, client=client,
        )
        return service, calls, redis

    async def test_https_longest_prefix_and_cached_observation(self):
        service, calls, redis = self.make_service({
            _IANA: lambda: httpx.Response(200, json=_BOOTSTRAP),
            _REGISTRY: lambda: httpx.Response(200, json=_REGISTRATION),
        })

        result = await service.lookup(_IP)
        self.assertEqual(result["address"], _IP)
        self.assertEqual(result["registrar"], "registry.example")
        self.assertEqual(result["source_url"], _REGISTRY)
        self.assertEqual(result["organization"], "Example ISP")
        self.assertEqual(result["start_address"], "8.8.8.0")
        self.assertEqual(result["end_address"], "8.8.8.255")
        self.assertTrue(result["observed_at"])
        self.assertEqual(await service.lookup(_IP), {**result, "cache_hit": True})
        self.assertEqual(calls, [_IANA, _REGISTRY])
        self.assertEqual(list(redis.ttls.values()), [60])

        await service.lookup(_IP, force_refresh=True)
        self.assertEqual(calls, [_IANA, _REGISTRY, _REGISTRY])

    async def test_public_ipv6_registration_uses_the_ipv6_bootstrap(self):
        ip = "2606:4700:4700::1111"
        iana = "https://data.iana.org/rdap/ipv6.json"
        endpoint = f"https://registry.example/rdap/ip/{ip}"
        service, calls, _ = self.make_service({
            iana: lambda: httpx.Response(200, json={
                "services": [[["2606:4700::/32"], ["https://registry.example/rdap/"]]],
            }),
            endpoint: lambda: httpx.Response(200, json={
                "objectClassName": "ip network",
                "startAddress": "2606:4700::",
                "endAddress": "2606:4700:ffff:ffff:ffff:ffff:ffff:ffff",
            }),
        }, ipv6=True)

        result = await service.lookup("2606:4700:4700:0:0:0:0:1111")
        self.assertEqual(result["address"], ip)
        self.assertIsNone(result["organization"])
        self.assertEqual(calls, [iana, endpoint])

    async def test_invalid_and_disabled_addresses_never_reach_a_registry(self):
        service, calls, _ = self.make_service({})

        for value, error in [
            ("192.168.0.1", "public_ip_required"),
            ("224.0.0.1", "public_ip_required"),
            ("https://example.org", "public_ip_required"),
            ("2606:4700:4700::1111", "ipv6_disabled"),
        ]:
            with self.subTest(value=value):
                self.assertEqual((await service.lookup(value))["error"], error)
        self.assertEqual(calls, [])

    async def test_redirect_to_bootstrap_registry_preserves_source(self):
        service, calls, _ = self.make_service({
            _IANA: lambda: httpx.Response(200, json=_BOOTSTRAP),
            _REGISTRY: lambda: httpx.Response(302, headers={"Location": _TRANSFER}),
            _TRANSFER: lambda: httpx.Response(200, json=_REGISTRATION),
        })

        result = await service.lookup(_IP)
        self.assertEqual(result["source_url"], _TRANSFER)
        self.assertEqual(calls, [_IANA, _REGISTRY, _TRANSFER])

    async def test_redirect_requires_a_bootstrap_url_for_same_ip(self):
        for location in [
            "https://untrusted.example/rdap/ip/8.8.8.8",
            "https://transfer.example/rdap/ip/1.1.1.1",
            "http://transfer.example/rdap/ip/8.8.8.8",
        ]:
            with self.subTest(location=location):
                service, calls, _ = self.make_service({
                    _IANA: lambda: httpx.Response(200, json=_BOOTSTRAP),
                    _REGISTRY: lambda: httpx.Response(302, headers={"Location": location}),
                })
                self.assertEqual((await service.lookup(_IP))["error"], "rdap_invalid_redirect")
                self.assertEqual(calls, [_IANA, _REGISTRY])

    async def test_record_range_and_response_size_are_verified(self):
        for outcome, error in [
            (lambda: httpx.Response(404), "rdap_record_not_found"),
            (lambda: httpx.Response(200, json={**_REGISTRATION, "endAddress": "8.8.8.7"}),
             "rdap_invalid_registration"),
            (lambda: httpx.Response(200, content=b"x" * 4097), "rdap_response_too_large"),
        ]:
            with self.subTest(error=error):
                service, _, redis = self.make_service({
                    _IANA: lambda: httpx.Response(200, json=_BOOTSTRAP),
                    _REGISTRY: outcome,
                })
                result = await service.lookup(_IP)
                self.assertEqual(result["error"], error)
                self.assertEqual(result["source_url"], _REGISTRY)
                self.assertEqual(redis.values, {})
