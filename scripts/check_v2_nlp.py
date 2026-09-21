"""Mandatory real-model gate: no skip path and no model/provider credentials."""

import argparse
import asyncio
import json
import logging
import math
from pathlib import Path
import statistics
import tempfile
import time

from nerdush.app.configuration import read_configuration
from nerdush.contracts.base import JsonObject
from nerdush.contracts.identity import TargetRef
from nerdush.contracts.understanding import EntityAlias, EntitySnapshot
from nerdush.nlp.catalog import ensure_catalog
from nerdush.nlp.grammar_frames import GrammarFrameMatcher
from nerdush.nlp.stanza import StanzaPool
from nerdush.turn.understanding import UnderstandingService
from tests.contracts.fixtures import fixture
from tests.understanding.real_corpus import corpus_catalog


class CountedPool(StanzaPool):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = 0

    def parse(self, language, text):
        self.calls += 1
        return super().parse(language, text)


async def check(args, report):
    configuration = read_configuration(args.config)
    settings = configuration.linguistics
    catalog = corpus_catalog(settings, configuration.values['runtime'])
    pool = CountedPool(settings, Path(configuration.values['runtime']['model_directory']))
    started = time.perf_counter()
    await asyncio.to_thread(pool.prepare)
    report["prepare_seconds"] = time.perf_counter() - started
    report["parser_revision"] = pool.revision
    identities = {lang: id(backend) for lang, backend in pool._backends.items()}
    await asyncio.to_thread(pool.prepare)
    assert identities == {lang: id(backend) for lang, backend in pool._backends.items()}
    with tempfile.TemporaryDirectory(prefix="nerdush-v2-nlp-") as directory:
        path = Path(directory) / "understanding.json"
        started = time.perf_counter()
        status = await asyncio.to_thread(ensure_catalog, catalog.manifest, pool, path)
        compiled = status.catalog
        report["compile_seconds"] = time.perf_counter() - started
        report["compiled_rules"] = len(compiled.rules)
        assert pool.calls == len(compiled.rules), ("compile must parse exactly once per source", pool.calls)
        assert not status.cache_hit
        before = pool.calls
        again = await asyncio.to_thread(ensure_catalog, catalog.manifest, pool, path)
        assert again.cache_hit and again.catalog == compiled and pool.calls == before
        report["verified_cache_hit"] = True

    dead = []
    counts = {}
    for rule in compiled.rules:
        document = await asyncio.to_thread(pool.parse, rule.language, rule.protected_text)
        frame = rule.grammar_frame.unpack()
        fixed = {str(node["slot"]): {i: document.tokens[i].text}
                 for node in frame["nodes"] if node.get("kind") == "slot"
                 for i in (node["source_token_index"],)}
        diagnostics = {}
        if not GrammarFrameMatcher({rule.rule_id: frame}, expected_schema=catalog.manifest.policy.grammar_schema)(
                document.tokens, fixed_slots=fixed, require_fixed_asset_slots=True, diagnostics=diagnostics):
            dead.append({"rule": rule.rule_id, "phrase": rule.protected_text, "diagnostics": diagnostics})
        counts[rule.language] = counts.get(rule.language, 0) + 1
    report["independent_self_match_counts"] = counts
    report["dead_rules"] = dead
    assert not dead, dead[:15]

    f = fixture()
    first = TargetRef(target_id="host:A", entity_type="host", canonical_name="node1", identity_source="test")
    second = first.model_copy(update={"target_id": "host:B", "canonical_name": "node2"})
    fleet = TargetRef(target_id="fleet:all", entity_type="fleet", kind="collection", canonical_name="monitoring.host_state",
        identity_source="test", selector=JsonObject.from_value("monitoring.selector/v1", {"path": "monitoring.host_state"}))
    snapshot = EntitySnapshot(scope=f.scope, revision="integration-test", aliases=(
        EntityAlias(alias="node1", target=first), EntityAlias(alias="intkvm1", target=first),
        EntityAlias(alias="node2", target=second), EntityAlias(alias="monitoring.host_state", target=fleet)))
    service = UnderstandingService(catalog.manifest, compiled, pool, settings, lambda scope: snapshot,
                                   catalog.validate_payload, default_collection_id=fleet.target_id)
    report["matcher_languages"] = sorted(service._matchers)

    async def resolve(text, language):
        turn = f.turn.model_copy(update={"user_text": text, "language": language, "catalog_digest": catalog.fingerprint})
        before = pool.calls
        result = await service.understand(turn, f.memory)
        assert pool.calls == before + 1, ("more than one analysis", text, pool.calls - before)
        return result

    positives = {
        "en": ("Show me node1", "Show me node1.", "Show the status of node1", "Show me what you know about node1",
               "What is known about node1?", "What is going on with node1?", "Tell me about node1"),
        "es": ("Muestra el estado de node1", "Cómo está node1"),
        "he": ("ספר לי על node1", "ספר לי על המצב של node1"),
        "pt": ("Mostre o estado de node1", "Como está node1"),
        "ru": ("Покажи мне состояние intkvm1", "Покажи состояние intkvm1", "Покажи мне intkvm1", "Покажи мне intkvm1.",
               "Что по intkvm1?", "Покажи что ты знаешь о intkvm1", "Покажи всё о intkvm1",
               "Что известно о intkvm1", "Что там с intkvm1?", "Что с intkvm1?", "Расскажи про intkvm1"),
    }
    # Also cover an exact reviewed source for each of the six actions/languages.
    for resource in catalog.manifest.resources:
        for dataset in resource.datasets:
            if dataset.kind != "action":
                continue
            text = dataset.phrases[0].format(host="node1", host_a="node1", host_b="node2", selector="monitoring.host_state")
            result = await resolve(text, dataset.language)
            assert result.intent.status == "resolved" and result.intent.kind == "action", (text, result.intent.canonical_json())
            assert result.intent.actions[0].action_id == dataset.action_id, (text, result.intent.canonical_json())
    for language, phrases in positives.items():
        for text in phrases:
            result = await resolve(text, language)
            assert result.intent.status == "resolved" and result.intent.kind == "action", (text, result.intent.canonical_json())
            assert result.intent.actions[0].arguments.unpack() == {"host": "node1"}, (text, result.intent.canonical_json())
            assert any(r.key.target_id == first.target_id for r in result.intent.obligations)
    negatives = {
        "en": ("Who are you?", "node1", "Do not show node1", "Show node1 and reboot it",
               "Show node1. Reboot it", "I work with node1", "Show unknown_server"),
        "ru": ("Кто ты?", "Не показывай intkvm1", "Покажи intkvm1 и перезагрузи его",
               "Покажи intkvm1. Перезагрузи его", "Я работаю с intkvm1"),
    }
    for language, phrases in negatives.items():
        for text in phrases:
            result = await resolve(text, language)
            assert result.intent.kind != "action", (text, result.intent.canonical_json())
    report["route_checks"] = {"positive": 30 + sum(map(len, positives.values())),
                               "negative": sum(map(len, negatives.values()))}

    report["latency"] = {}
    failures = []
    for language in ("en", "ru"):
        phrases = positives[language]
        # Startup is above; representative route warm-up is explicit. No model
        # load, grammar construction or catalog compilation is timed below.
        for text in phrases:
            await resolve(text, language)
        samples = []
        for i in range(60):
            text = phrases[i % len(phrases)]
            started = time.perf_counter()
            result = await resolve(text, language)
            samples.append(time.perf_counter() - started)
            assert result.intent.kind == "action"
        ordered = sorted(samples)
        summary = {"samples": len(samples), "median_seconds": statistics.median(samples),
                   "p95_seconds": ordered[math.ceil(len(samples) * .95) - 1], "max_seconds": max(samples)}
        report["latency"][language] = summary
        if summary["median_seconds"] >= .25 or summary["p95_seconds"] >= .35:
            failures.append((language, summary))
    report["parse_calls_total"] = pool.calls
    assert not failures, ("steady-state latency gate failed", failures)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("sources/config.yml"))
    parser.add_argument("--report-file", type=Path, required=True)
    args = parser.parse_args()
    report = {"status": "running"}
    started = time.perf_counter()
    try:
        asyncio.run(check(args, report))
        report["status"] = "passed"
    except Exception as exc:
        report["status"] = "failed"
        report["failure"] = str(exc)
        raise
    finally:
        report["total_seconds"] = time.perf_counter() - started
        args.report_file.parent.mkdir(parents=True, exist_ok=True)
        args.report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
