#!/usr/bin/env python3
"""Replay 20 logged understand requests against live Nerdush model settings.

This script reads the topology and configured credentials; it never changes them.
It deliberately bypasses semantic-cache replacement so every model is measured.
"""
import argparse
import asyncio
import hashlib
import json
import random
import statistics
import time
from pathlib import Path

import redis.asyncio as redis
from langchain_core.messages import HumanMessage, SystemMessage

from nerdush.agent.context_broker import parse_understanding, understanding_prompt_prefix
from nerdush.config import ModelDefinition, load_settings
from nerdush.models import ModelRegistry
from nerdush.topology.repository import TopologyRepository


CASES = Path(__file__).with_name("benchmark_cases.json")
MODEL_NAMES = (
    "openai_gpt56_luna",
    "gemini_37_flash",
    "bench_gemini_38_flash_low",
    "bench_gemini_35_flash_lite",
    "fireworks_deepseek-v4p1-flash",
    "bench_glm_5p3_flash",
    "bench_glm_5p2",
    "bench_kimi_k2p6",
    "bench_kimi_k2p7_code",
    "bench_nemotron_lightning_3p5",
)
EXTRA_MODELS = {
    "bench_glm_5p3_flash": "accounts/fireworks/models/glm-5p3-flash",
    "bench_glm_5p2": "accounts/fireworks/models/glm-5p2",
    "bench_kimi_k2p6": "accounts/fireworks/models/kimi-k2p6",
    "bench_kimi_k2p7_code": "accounts/fireworks/models/kimi-k2p7-code",
    "bench_nemotron_lightning_3p5": "accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b",
}
# Training examples are different logged utterances, never any of the 20 test items.
# These are plans, not claims about actual infrastructure state.
EXAMPLES = [
    {"question": "Show vlans in switch ex4550-01", "plan": {
        "seed_entities": ["ex4550-01"],
        "information_needed": [{"subject": "configured and operational VLAN membership",
            "data_paths": ["junos.configuration.*", "junos.diagnostics.operational_rpc"],
            "parameters": {"selector": "get-vlan-information"}}]}},
    {"question": "Show me GBIC's on qfx5110-02. Give the total and counts by type.",
     "plan": {"seed_entities": ["qfx5110-02"], "information_needed": [
        {"subject": "actual transceiver records and module types",
         "data_paths": ["junos.diagnostics.operational_rpc"],
         "parameters": {"selector": "get-chassis-inventory"}}]}},
    {"question": "What is the current monitoring status of worker23? Separate live observations from facts in the infrastructure snapshot and give the observation time.",
     "plan": {"seed_entities": ["worker23-hpc"], "information_needed": [
         {"subject": "current monitoring status and observation timestamp",
          "data_paths": ["system.summary"]}]}},
    {"question": "How many hosts, interfaces, services, and relationships are in the current infrastructure snapshot? Do not present these counts as current Checkmk status.",
     "plan": {"seed_entities": [], "information_needed": [
         {"subject": "structural snapshot counts", "data_paths": ["topology.subgraph"]}]}},
]

# Intentionally narrow, human-reviewed invariants; the complete plan remains in JSONL.
# An empty path rubric means the case needs a human semantic review, not a free pass.
RUBRIC = {
    "aaf9ee30": {"host": "node2", "paths_any": ["network.snmp_neighbors", "topology.subgraph"]},
    "be76da38": {"host": "node1", "paths_any": ["junos.diagnostics.operational_rpc", "junos.configuration.*"], "vlan": True},
    "ce39bbec": {"host": "ex4550-01", "paths_any": ["junos.diagnostics.operational_rpc"], "vlan": True, "selector": "get-vlan-information"},
    "e8127e76": {"host": "node1", "paths_any": ["network.snmp_neighbors", "topology.subgraph"]},
    "6fc53307": {"paths_any": ["junos.diagnostics.operational_rpc", "junos.configuration.*"], "vlan": True},
    "24d3606b": {"host": "worker1-hpc", "paths_any": ["topology.subgraph"]},
    "0c83f0e7": {"host": "worker23-hpc", "paths_any": ["topology.subgraph"]},
    "47476375": {"host": "worker2-hpc", "paths_any": ["topology.subgraph", "network.interfaces"]},
    "975609f1": {"paths_any": []},
    "c9d9f3e6": {"paths_any": ["topology.subgraph"]},
    "c199402e": {"paths_any": ["network.interfaces", "network.snmp_interfaces"]},
    "e0051f71": {"host": "ex4550-01", "paths_any": ["junos.diagnostics.operational_rpc", "hardware.live"]},
    "4c047aaa": {"paths_any": []},
    "891c9b74": {"paths_any": []},
    "a02941da": {"paths_any": []},
    "f670aacc": {"paths_any": []},
    "1a473234": {"paths_any": []},
    "93e76e24": {"paths_any": []},
    "83a145f1": {"paths_any": []},
    "913fc5cd": {"paths_any": []},
}


# Format the visible text from content.
def visible_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(block.get("text", "")) for block in content
                         if isinstance(block, dict) and block.get("type") in ("text", "output_text"))
    return ""


# Produce retrieve examples for this module's workflow.
def retrieve_examples(question, suffix):
    import re
    words = set(re.findall(r"[\w-]{3,}", suffix.casefold()))
    scored = []
    for i, example in enumerate(EXAMPLES):
        tokens = set(re.findall(r"[\w-]{3,}", example["question"].casefold()))
        scored.append((len(tokens & words) / max(1, len(tokens)), -i, example))
    return [item[-1] for item in sorted(scored, reverse=True)[:2]]


# Add examples.
def add_examples(suffix, examples):
    marker = "Current user request:\n"
    if marker not in suffix:
        raise ValueError("Logged suffix does not contain the current-request marker")
    before, after = suffix.rsplit(marker, 1)
    training = ("Similar prior searches (planning examples only, not evidence about current state):\n"
                + json.dumps(examples, ensure_ascii=False, separators=(",", ":")) + "\n\n")
    return before + training + marker + after


# Produce checks for for this module's workflow.
def checks_for(case, plan):
    spec = RUBRIC[case["request_id"][:8]]
    needs = [x.model_dump() for x in plan.information_needed]
    paths = {str(path) for need in needs for path in need.get("data_paths", [])}
    checks = {"not_unknown": plan.request_type != "unknown"}
    if "host" in spec:
        checks["host"] = spec["host"].casefold() in {
            str(x).casefold() for x in plan.seed_entities}
    if spec.get("paths_any"):
        checks["required_path"] = bool(paths & set(spec["paths_any"]))
    if spec.get("selector"):
        checks["selector"] = any(
            need.get("parameters", {}).get("selector") == spec["selector"]
            and "junos.diagnostics.operational_rpc" in need.get("data_paths", [])
            for need in needs)
    if spec.get("vlan"):
        checks["vlan_need"] = any(
            "vlan" in (need.get("subject", "") + " " + need.get("reason", "")).casefold()
            or need.get("parameters", {}).get("include_vlans") is True
            or need.get("parameters", {}).get("selector") == "get-vlan-information"
            for need in needs)
    if case["request_id"].startswith("be76da38"):
        checks["junos_target_is_switch"] = not any(
            any(str(path).startswith("junos.") for path in need.get("data_paths", []))
            and str(need.get("target", "")).casefold() == "node1"
            for need in needs)
    return checks


# Produce median for this module's workflow.
def median(values):
    return round(statistics.median(values), 3) if values else None


# Run the command-line entry point for this module.
async def main(args):
    settings = load_settings(Path(args.config))
    selected_models = tuple(x.strip() for x in args.models.split(",") if x.strip()) if args.models else MODEL_NAMES
    if not selected_models or len(set(selected_models)) != len(selected_models) or any(x not in MODEL_NAMES for x in selected_models):
        raise ValueError("--models must be unique names from MODEL_NAMES")
    for name, provider_id in EXTRA_MODELS.items():
        settings.llm.models[name] = ModelDefinition.model_validate({
            "capability": "chat", "model": provider_id,
            "connections": ["fireworks_primary"], "priority": 95,
            "mode": "plain_chat", "context_length": 262144,
            "max_output_tokens": 4096,
            "options": {"timeout": 120, "max_retries": 0},
        })
    for name, provider_id, level in (
        ("bench_gemini_38_flash_low", "gemini-3.8-flash", "low"),
        ("bench_gemini_35_flash_lite", "gemini-3.5-flash-lite", "minimal"),
    ):
        settings.llm.models[name] = ModelDefinition.model_validate({
            "capability": "chat", "model": provider_id,
            "connections": ["gemini_primary"], "priority": 95,
            "mode": "plain_chat", "context_length": 1_000_000,
            "max_output_tokens": 4096,
            "options": {"timeout": 120, "max_retries": 0, "thinking_level": level},
        })
    models = ModelRegistry(
        settings.llm.connections, settings.llm.models, settings.llm.defaults
    )
    required_connections = {
        "fireworks_primary" if "glm_" in name or "nemotron_" in name or "kimi_" in name
        or name.startswith("fireworks_") else
        "gemini_primary" if "gemini_" in name else "openai_primary"
        for name in selected_models
    }
    for connection in required_connections:
        if not models.configured_connection(connection):
            raise RuntimeError(f"Provider connection {connection} lacks an API key")
    cases = json.loads(CASES.read_text())
    assert len(cases) == 20 and len({c["request_id"] for c in cases}) == 20
    for case in cases:
        assert case["request_id"][:8] in RUBRIC
        assert case["suffix"].endswith(case["question"])
        assert "[truncated" not in case["suffix"]
    db = redis.from_url(settings.redis.url, db=settings.redis.runtime_db,
                        decode_responses=True, socket_timeout=5)
    repo = TopologyRepository(db, settings.topology)
    try:
        graph = await repo.get_graph()
        if not graph:
            raise RuntimeError("No current topology generation")
        all_hosts = sum(n.get("type") == "host" for n in graph["nodes"])
        hosts = await repo.host_identity_catalog(limit=500)
        networks = await repo.network_identity_catalog(limit=100)
        all_networks = sum(n.get("type") == "network" for n in graph["nodes"])
        if not hosts or len(hosts) != all_hosts or len(networks) != all_networks:
            raise RuntimeError("Catalog would be truncated: refusing an unrepresentative run")
        prefix = understanding_prompt_prefix(known_hosts=hosts, known_networks=networks)
        digest = hashlib.sha256(prefix.encode()).hexdigest()
        system = models.defaults.system_prompt
        if not system or not prefix:
            raise RuntimeError("Production system prompt or catalog prefix is empty")
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        cases = cases[:args.limit] if args.limit else cases
        tasks = [(c, model, mode) for c in cases for model in selected_models
                 for mode in ("baseline", "examples")]
        random.Random(42).shuffle(tasks)
        header = {"event": "start", "generation": graph.get("generation"),
                  "prefix_sha256": digest, "prefix_bytes": len(prefix.encode()),
                  "system_bytes": len(system.encode()), "host_count": len(hosts),
                  "network_count": len(networks), "cases": len(cases),
                  "models": selected_models, "calls": len(tasks),
                  "fireworks_no_think": args.fireworks_no_think,
                  "gemini37_thinking_low": args.gemini37_thinking_low,
                  "max_output_tokens": args.max_output_tokens or settings.agent.context_broker.classifier_max_output_tokens,
                  "condition": "production prompt and live host catalog; cache bypassed"}
        print(json.dumps(header, ensure_ascii=False), flush=True)
        results = []
        errors_by_model = {name: 0 for name in selected_models}
        with out.open("w") as log:
            # Emit the requested value.
            def emit(row):
                log.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                log.flush()
                print(json.dumps({k: v for k, v in row.items() if k not in
                                  ("response", "plan", "suffix")}, ensure_ascii=False, default=str), flush=True)
            emit(header)
            for index, (case, name, mode) in enumerate(tasks, 1):
                connection = (
                    "fireworks_primary" if "glm_" in name or "nemotron_" in name
                    or "kimi_" in name
                    or name.startswith("fireworks_") else
                    "gemini_primary" if "gemini_" in name else "openai_primary"
                )
                selected = retrieve_examples(case["question"], case["suffix"]) if mode == "examples" else []
                suffix = add_examples(case["suffix"], selected) if selected else case["suffix"]
                if connection == "openai_primary":
                    # Produce cached for this module's workflow.
                    def cached(text, cls):
                        return cls(content=[{"type": "text", "text": text,
                          "prompt_cache_breakpoint": {"mode": "explicit"}}])
                    msgs = [cached(system, SystemMessage), cached(prefix, HumanMessage), HumanMessage(content=suffix)]
                else:
                    msgs = [SystemMessage(content=system), HumanMessage(content=prefix), HumanMessage(content=suffix)]
                entry = {"event": "result", "index": index, "request_id": case["request_id"],
                         "question": case["question"], "model": name, "mode": mode,
                         "examples": [e["question"] for e in selected],
                         "prefix_sha256": digest, "suffix_sha256": hashlib.sha256(suffix.encode()).hexdigest(),
                         "suffix_bytes": len(suffix.encode())}
                if errors_by_model[name] >= 2:
                    entry.update(valid=False, skipped=True, error="Two prior provider errors for this model")
                    emit(entry)
                    results.append(entry)
                    continue
                started = time.perf_counter()
                try:
                    model_options = {
                        "max_tokens": args.max_output_tokens or settings.agent.context_broker.classifier_max_output_tokens,
                        "temperature": settings.agent.context_broker.classifier_temperature,
                    }
                    if args.fireworks_no_think and connection == "fireworks_primary":
                        model_options["extra_body"] = {"reasoning_effort": "none"}
                    if args.gemini37_thinking_low and name == "gemini_37_flash":
                        model_options["thinking_level"] = "low"
                    model = models.chat(name, connection, options=model_options,
                        log_profile=f"understand-benchmark:{name}:{mode}")
                    response = await model.ainvoke(msgs)
                    entry["elapsed_s"] = round(time.perf_counter() - started, 3)
                    entry["response"] = visible_text(response.content)
                    entry["usage"] = getattr(response, "usage_metadata", None)
                    entry["provider_usage"] = getattr(response, "response_metadata", None)
                    parsed = parse_understanding(entry["response"])
                    entry["plan"] = parsed.model_dump(mode="json")
                    entry["checks"] = checks_for(case, parsed)
                    entry["valid"] = True
                except Exception as exc:
                    errors_by_model[name] += 1
                    entry.update(elapsed_s=round(time.perf_counter() - started, 3),
                                 valid=False, error=f"{type(exc).__name__}: {exc}")
                emit(entry)
                results.append(entry)
            for name in selected_models:
                for mode in ("baseline", "examples"):
                    rows = [r for r in results if r["model"] == name and r["mode"] == mode]
                    times = [r["elapsed_s"] for r in rows if r["valid"]]
                    passed = [all(r["checks"].values()) for r in rows if r["valid"]]
                    emit({"event": "summary", "model": name, "mode": mode,
                          "runs": len(rows), "valid": len(times), "rubric_pass": sum(passed),
                          "rubric_total": len(rows), "median_s": median(times),
                          "p90_s": round(sorted(times)[max(0, int(.9 * len(times) + .999) - 1)], 3) if times else None})
        print("RESULT_FILE", str(out), flush=True)
    finally:
        await db.aclose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="/opt/nerdush/bot/code/sources/config.yml")
    p.add_argument("--output", default="/opt/nerdush/understand-benchmark.jsonl")
    p.add_argument("--limit", type=int, default=0, help="Short probe: number of cases (0=all 20)")
    p.add_argument("--models", default="", help="Comma-separated subset of MODEL_NAMES")
    p.add_argument("--fireworks-no-think", action="store_true", help="Try reasoning_effort=none for selected Fireworks models")
    p.add_argument("--gemini37-thinking-low", action="store_true", help="Test Gemini 3.7 Flash at low thinking instead of configured high")
    p.add_argument("--max-output-tokens", type=int, default=0, help="Override configured 2048 only for this benchmark")
    asyncio.run(main(p.parse_args()))
