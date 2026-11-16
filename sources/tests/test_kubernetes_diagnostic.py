"""Standalone diagnostics remain offline by default and never expose API payloads."""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from kubernetes import client
from kubernetes.client.rest import RESTResponse
from urllib3.response import HTTPResponse


@pytest.fixture
def diagnostic():
    path = Path(__file__).parents[1] / "scripts/check_kubernetes.py"
    spec = importlib.util.spec_from_file_location("standalone_kubernetes_diagnostic", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def inputs(tmp_path):
    config = tmp_path / "kubeconfig"
    config.write_text(yaml.safe_dump({"apiVersion": "v1", "kind": "Config", "current-context": "chosen",
        "contexts": [{"name": "chosen", "context": {"cluster": "cluster", "user": "reader"}}],
        "clusters": [{"name": "cluster", "cluster": {"server": "https://cluster.invalid"}}],
        "users": [{"name": "reader", "user": {"token": "credential-sentinel"}}]}))
    catalog = tmp_path / "enrichment.yml"
    catalog.write_text(yaml.safe_dump({"sources": {"kubernetes": {"resources": {
        "Node": {"api_version": "v1", "resource": "nodes", "namespaced": False, "fields": {"capacity": {}}},
        "Pod": {"api_version": "v1", "resource": "pods", "namespaced": True, "fields": {"phase": {}, "conditions": {}}}}}}}, sort_keys=False))
    return ["--kubeconfig", str(config), "--catalog", str(catalog)]


def metadata(*items, continuation=""):
    return {"kind": "PartialObjectMetadataList", "metadata": {"continue": continuation}, "items": list(items)}


def sdk_transport(monkeypatch, responses):
    api = client.ApiClient(configuration=client.Configuration(host="https://cluster.invalid"))
    api.configuration.api_key["authorization"] = "Bearer credential-sentinel"
    answers, calls = iter(responses), []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return RESTResponse(HTTPResponse(body=json.dumps(body).encode(), status=status,
            headers={"content-type": "application/json"}, preload_content=True))

    monkeypatch.setattr(api.rest_client, "request", request)
    return api, calls


def test_default_only_reads_local_plan_without_sdk_or_subprocess(diagnostic, inputs, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("offline plan must not invoke SDK authentication or any child process")

    monkeypatch.setattr(diagnostic, "_sdk_client", forbidden)
    monkeypatch.setattr(diagnostic.subprocess, "Popen", forbidden)
    before = {path.name for path in Path(inputs[1]).parent.iterdir()}
    assert diagnostic.main(inputs) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "offline_plan" and report["probe_requested"] is False
    assert report["api_requests_attempted"] == 0
    assert report["full_inventory_collected"] is False
    assert report["context"] == "chosen" and report["context_selection"] == "current_context"
    assert [row["planned_safe_fields"] for row in report["resources"]] == [["capacity"], ["conditions", "phase"]]
    assert "credential-sentinel" not in json.dumps(report)
    assert {path.name for path in Path(inputs[1]).parent.iterdir()} == before


@pytest.mark.parametrize("plugin", ["exec", "auth-provider"])
def test_selected_credential_plugins_need_explicit_probe_flag(diagnostic, inputs, plugin, monkeypatch, capsys):
    config = Path(inputs[1])
    value = yaml.safe_load(config.read_text())
    value["users"][0]["user"][plugin] = {"command": "credential-sentinel", "args": ["credential-sentinel"]}
    config.write_text(yaml.safe_dump(value))
    monkeypatch.setattr(diagnostic, "supervise", lambda *args: pytest.fail("blocked helper must not start a child"))
    assert diagnostic.main(inputs) == 0
    assert json.loads(capsys.readouterr().out)["credential_plugin_configured"] is True
    assert diagnostic.main([*inputs, "--probe"]) == 1
    output = capsys.readouterr().out
    assert json.loads(output)["reason"] == "credential_plugin_requires_explicit_flag"
    assert "credential-sentinel" not in output


def test_preflight_rejects_insecure_tls_and_keeps_sdk_verification_required(diagnostic, inputs, monkeypatch):
    args = diagnostic.parser().parse_args(inputs)
    config = Path(args.kubeconfig)
    value = yaml.safe_load(config.read_text())
    value["clusters"][0]["cluster"]["insecure-skip-tls-verify"] = True
    config.write_text(yaml.safe_dump(value))
    with pytest.raises(diagnostic.DiagnosticError, match="tls_verification_required"):
        diagnostic.plan(args)
    from kubernetes import config as sdk_config

    def disable(**kwargs):
        kwargs["client_configuration"].verify_ssl = False

    monkeypatch.setattr(sdk_config, "load_kube_config", disable)
    with pytest.raises(diagnostic.DiagnosticError, match="tls_verification_required"):
        diagnostic._sdk_client(args)


def test_real_sdk_metadata_headers_limit_and_no_pagination_or_payload_output(diagnostic, inputs, monkeypatch):
    args = diagnostic.parser().parse_args([*inputs, "--probe"])
    report = diagnostic.plan(args)
    api, calls = sdk_transport(monkeypatch, [{"gitVersion": "v1.32.4+distribution"},
        {"resources": [{"name": "nodes", "verbs": ["get", "list"]}, {"name": "pods", "verbs": ["get", "list"]}]},
        metadata(), metadata({"metadata": {"name": "credential-sentinel", "annotations": {"password": "credential-sentinel"}}},
                             continuation="credential-sentinel")])
    monkeypatch.setattr(diagnostic, "_sdk_client", lambda args: api)
    events = []
    diagnostic.probe(args, report, events.append)
    assert len(calls) == 4  # /version, once/core discovery, one list per kind
    assert all(method == "GET" for method, _, _ in calls)
    assert [urlsplit(url).path for _, url, _ in calls] == ["/version", "/api/v1", "/api/v1/nodes", "/api/v1/pods"]
    for _, url, kwargs in calls[2:]:
        assert kwargs["headers"]["Accept"] == diagnostic.METADATA_ACCEPT
        assert "application/json;q" not in kwargs["headers"]["Accept"]
        assert parse_qs(urlsplit(url).query) == {"limit": ["1"]}
        assert kwargs["_request_timeout"] == 5
    rows = [row for row in events if row["event"] == "resource"]
    assert rows[0]["list_access"] == "confirmed" and rows[0]["sample_nonempty"] is False
    assert rows[1]["list_access"] == "confirmed" and rows[1]["continuation_ignored"] is True
    assert "credential-sentinel" not in json.dumps(events)
    assert next(row for row in events if row["event"] == "version")["git_version_core"] == "v1.32.4"


def test_discovery_denial_does_not_replace_namespace_list_access_proof(diagnostic, inputs, monkeypatch):
    args = diagnostic.parser().parse_args([*inputs, "--probe", "--namespace", "blue", "--namespace", "green"])
    report = diagnostic.plan(args)
    api, calls = sdk_transport(monkeypatch, [{"gitVersion": "v1.32.4"}, (403, {"message": "credential-sentinel"}),
        metadata(), (403, {"message": "credential-sentinel"}), metadata()])
    monkeypatch.setattr(diagnostic, "_sdk_client", lambda args: api)
    events = []
    diagnostic.probe(args, report, events.append)
    rows = [row for row in events if row["event"] == "resource"]
    assert [(row["ordinal"], row["list_access"]) for row in rows] == [(0, "confirmed"), (1, "unconfirmed"), (2, "confirmed")]
    assert all(row["server_served"] is None for row in rows)
    assert rows[1]["outcome"] == "forbidden"
    assert [urlsplit(url).path for _, url, _ in calls][-2:] == ["/api/v1/namespaces/blue/pods", "/api/v1/namespaces/green/pods"]
    assert "credential-sentinel" not in json.dumps(events)


@pytest.mark.parametrize("response,outcome,access", [
    ((406, {"message": "credential-sentinel"}), "metadata_only_unavailable", "unconfirmed"),
    ({"kind": "Status", "message": "credential-sentinel"}, "invalid_list_response", "unconfirmed"),
    ({"kind": "PodList", "items": [{"spec": {"password": "credential-sentinel"}}]}, "unexpected_metadata_response", "confirmed")])
def test_unsupported_metadata_has_no_full_response_fallback(diagnostic, inputs, monkeypatch, response, outcome, access):
    args = diagnostic.parser().parse_args([*inputs, "--probe"])
    report = diagnostic.plan(args)
    report["resources"] = report["resources"][1:]
    api, calls = sdk_transport(monkeypatch, [{"gitVersion": "v1.32.4"},
        {"resources": [{"name": "pods", "verbs": ["list"]}]}, response])
    monkeypatch.setattr(diagnostic, "_sdk_client", lambda args: api)
    events = []
    diagnostic.probe(args, report, events.append)
    assert len(calls) == 3
    row = next(row for row in events if row["event"] == "resource")
    assert row["outcome"] == outcome and row["list_access"] == access
    assert "credential-sentinel" not in json.dumps(events)


def _successful_events(report, *, outcome="ok"):
    return [{"event": "version", "outcome": "ok"},
        *({"event": "discovery", "path": path, "outcome": "ok"} for path in dict.fromkeys(row["discovery_path"] for row in report["resources"])),
        *({"event": "resource", "ordinal": ordinal, "server_served": True, "server_advertises_list": True,
           "outcome": outcome, "list_access": "confirmed" if outcome == "ok" else "unconfirmed"}
          for ordinal in range(len(report["resources"]))), {"event": "complete"}]


def test_parent_discards_structured_payload_spoofs(diagnostic, inputs):
    report = diagnostic.plan(diagnostic.parser().parse_args(inputs))
    candidates = [{"event": "failure", "outcome": "credential-sentinel"},
        {"event": "failure", "outcome": []}, {"event": {"secret": "credential-sentinel"}},
        {"event": "version", "outcome": "ok", "git_version_core": "credential-sentinel"},
        {"event": "discovery", "outcome": "ok", "path": "/credential-sentinel"},
        {"event": "request_started", "path": "/credential-sentinel"},
        {"event": "resource", "ordinal": 999, "server_served": True, "server_advertises_list": True,
         "outcome": "ok", "list_access": "confirmed"},
        {"event": "stage", "stage": "credential-sentinel"},
        {"event": "complete", "message": "credential-sentinel"}, {"event": "complete"}]
    selected = diagnostic._events("\n".join(json.dumps(row) for row in candidates), report)
    assert selected == [{"event": "complete"}]


@pytest.mark.parametrize("outcome,expected", [("ok", 0), ("forbidden", 2)])
def test_supervision_pins_context_suppresses_stderr_and_reports_partial_exit(diagnostic, inputs, monkeypatch, outcome, expected):
    args = diagnostic.parser().parse_args([*inputs, "--probe"])
    report = diagnostic.plan(args)
    calls = []
    child = SimpleNamespace(returncode=0, poll=lambda: 0,
        communicate=lambda **kwargs: ("\n".join(json.dumps(row) for row in _successful_events(report, outcome=outcome)), None))

    def popen(command, **kwargs):
        calls.append((command, kwargs))
        return child

    monkeypatch.setattr(diagnostic.subprocess, "Popen", popen)
    assert diagnostic.supervise(args, report) == expected
    command, options = calls[0]
    assert command[command.index("--context") + 1] == "chosen"
    assert options["stdin"] == subprocess.DEVNULL and options["stderr"] == subprocess.DEVNULL
    assert options["start_new_session"] is (os.name == "posix")
    assert report["api_requests_attempted"] == 0  # never invent requests from successful-looking summary rows
    assert report["probe_state"] == ("completed" if expected == 0 else "partial")


@pytest.mark.parametrize("interruption,code", [("timeout", 124), ("keyboard", 130), ("sigterm", 143)])
def test_supervised_interruptions_kill_and_reap_process_group(diagnostic, inputs, monkeypatch, interruption, code):
    args = diagnostic.parser().parse_args([*inputs, "--probe"])
    report = diagnostic.plan(args)
    previous = signal.getsignal(signal.SIGTERM)
    child = SimpleNamespace(pid=1234567, returncode=None, poll=lambda: child.returncode)
    calls, killed = [], []

    def communicate(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            if interruption == "timeout":
                raise subprocess.TimeoutExpired("diagnostic", 60)
            if interruption == "keyboard":
                raise KeyboardInterrupt
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        child.returncode = -9
        return json.dumps({"event": "stage", "stage": "authentication"}), None

    child.communicate = communicate
    monkeypatch.setattr(diagnostic.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(diagnostic, "_kill_group", lambda process: killed.append(process.pid))
    assert diagnostic.supervise(args, report) == code
    assert killed == [child.pid] and len(calls) == 2
    assert report["api_requests_attempted"] == 0
    assert signal.getsignal(signal.SIGTERM) == previous


def test_sdk_auth_failure_never_exposes_exception_or_claims_api_requests(diagnostic, inputs, monkeypatch):
    from kubernetes import config as sdk_config

    def failure(**kwargs):
        raise RuntimeError("credential-sentinel")

    args = diagnostic.parser().parse_args(inputs)
    monkeypatch.setattr(sdk_config, "load_kube_config", failure)
    with pytest.raises(diagnostic.DiagnosticError) as exc:
        diagnostic._sdk_client(args)
    assert str(exc.value) == "kubeconfig_authentication_failed"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group deadline contract")
def test_real_credential_helper_deadline_kills_helper_without_api_requests(diagnostic, inputs, tmp_path):
    config = Path(inputs[1])
    marker = tmp_path / "helper.pid"
    document = yaml.safe_load(config.read_text())
    # The helper deliberately never returns credentials, so no API call can
    # occur. Its subprocess inherits the disposable worker's process group.
    helper = ("import os,time,sys;from pathlib import Path;"
              f"Path({str(marker)!r}).write_text(str(os.getpid()));"
              "sys.stderr.write('credential-sentinel');sys.stderr.flush();time.sleep(30)")
    document["users"][0]["user"] = {"exec": {"apiVersion": "client.authentication.k8s.io/v1beta1",
        "command": sys.executable, "args": ["-c", helper], "interactiveMode": "Never"}}
    config.write_text(yaml.safe_dump(document))
    args = diagnostic.parser().parse_args([*inputs, "--probe", "--allow-credential-plugin", "--timeout", "3"])
    report = diagnostic.plan(args)
    assert diagnostic.supervise(args, report) == 124
    assert marker.exists(), "deadline test must actually reach the credential helper"
    assert report["api_requests_attempted"] == 0 and report["probe_state"] == "deadline_exceeded"
    assert "credential-sentinel" not in json.dumps(report)
    status = Path("/proc") / marker.read_text() / "stat"
    assert not status.exists() or status.read_text().split()[2] == "Z"
