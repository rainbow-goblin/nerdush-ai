"""Collector audits follow the installed adapters without resurrecting old tools."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from audit_collection_paths import _summarize, live, offline  # noqa: E402
from nerdush.infrastructure_query.collectors import FixedCollectorAdapter  # noqa: E402


def test_offline_audit_covers_the_real_catalogue_without_credentials():
    result = offline()
    assert result["ok"], result["errors"]
    assert "ssh.hosts" in result["paths"]
    assert "hardware.cpu.model" in result["paths"]["ssh.hosts"]["fields"]
    assert all(spec["supported"] for spec in result["paths"].values())


def test_audit_distinguishes_complete_empty_data_from_a_failed_collection():
    assert _summarize({"rows": [], "query_complete": True})["status"] == "returned"
    assert _summarize({"rows": [], "query_complete": False,
        "issues": [{"code": "unsupported_collector_options"}]})["status"] == "failed"
    assert _summarize({"rows": [{"value": 1}], "query_complete": False})["status"] == "partial"


@pytest.mark.parametrize("defect", ["backend", "operation"])
def test_offline_audit_detects_invalid_catalogue_bindings(tmp_path, defect):
    root = Path(__file__).parents[1]
    catalog = yaml.safe_load((root / "YAML/standards/collectors.yml").read_text())
    if defect == "backend":
        catalog["sources"]["ssh"]["operations"]["hardware"]["backend"] = "absent"
    else:
        catalog["sources"]["ssh"]["collections"]["hosts"]["fields"]["hardware.cpu.model"]["operation"] = "absent"
    (tmp_path / "collectors.yml").write_text(yaml.safe_dump(catalog))
    config = tmp_path / "config.yml"
    config.write_text(yaml.safe_dump({"agent": {"infrastructure_query": {"collector_catalog_file": "collectors.yml"}}}))
    assert not offline(config)["ok"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_live_audit_reuses_registered_adapters_and_source_policy(monkeypatch, enabled):
    declaration = {
        "operations": {"system": {"backend": "linux", "operation": "system", "platforms": ["linux"]}},
        "collections": {"hosts": {"fields": {"os.product": {"operation": "system"}}}},
    }
    adapter = FixedCollectorAdapter("ssh", declaration, {"linux": object()},
        topology_settings=SimpleNamespace(), query_settings=SimpleNamespace(), observations=SimpleNamespace())
    adapter.read = AsyncMock(return_value={"rows": [{"name": "node"}], "query_complete": True})
    identity = {"status": "verified", "canonical_name": "node", "platform_family": "linux"}
    container = SimpleNamespace(
        topology2=SimpleNamespace(initialize=AsyncMock(), resolve_host_identity=AsyncMock(return_value=identity)),
        agent=SimpleNamespace(infrastructure_service=SimpleNamespace(adapters={"ssh": adapter}, enabled=lambda name: enabled)),
        redis=SimpleNamespace(close=AsyncMock()),
    )
    monkeypatch.setattr("nerdush.bootstrap.build_container", lambda settings: container)
    monkeypatch.setattr("nerdush.config.load_settings", lambda config: SimpleNamespace(organizations={}))
    result = await live(["alias"], Path("unused.yml"), {"ssh.hosts": '{"field":"value"}'})
    if enabled:
        assert result["checks"] == [{"host": "node", "path": "ssh.hosts", "status": "returned",
            "row_count": 1, "complete": True, "selection_limited": False, "issue_codes": []}]
        assert adapter.read.await_args.kwargs["identities"] == [identity]
        assert adapter.read.await_args.kwargs["options"] == {"Selector": '{"field":"value"}'}
    else:
        adapter.read.assert_not_awaited()
        assert result["checks"][0]["status"] == "source_disabled"
    container.redis.close.assert_awaited_once()
