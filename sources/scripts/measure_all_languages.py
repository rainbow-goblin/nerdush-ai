import asyncio
import re
import time
from pathlib import Path

import yaml

from nerdush.config import NlpRoutingSettings
from nerdush.routing import NlpRouter
from nerdush.routing.nlp_compile import compile_action_catalog

SOURCE_ROOT = Path("/opt/nerdush/bot/code/sources")
LANGUAGES = ("en", "ru", "he", "es", "pt")


# Check known asset for this module's workflow.
async def known_asset(value: str) -> bool:
    return value.casefold() == "intkvm1"


# Produce known asset references for this module's workflow.
async def known_asset_references(text: str) -> dict:
    references = [
        {
            "status": "unique",
            "start": m.start(),
            "end": m.end(),
            "text": m.group(0),
            "asset_ids": ["host:intkvm1"],
            "canonical_names": ["intkvm1"],
        }
        for m in re.finditer(
            r"(?<![A-Za-z0-9_.-])intkvm1(?![A-Za-z0-9_.-])", text, re.IGNORECASE
        )
    ]
    return {
        "status": "matched" if references else "not_found",
        "generation": "test",
        "references": references,
    }


# Measure the requested value.
async def measure(language: str) -> tuple[str, int, float, float, float]:
    settings = NlpRoutingSettings(
        supported_languages={language},
        rules_version="v2",
        matcher_mode="grammar_v5",
    )
    compiled_file = Path(f"/tmp/actions_{language}.v5.yml")
    compile_action_catalog(
        SOURCE_ROOT / "YAML/routing/nlp/datasets",
        SOURCE_ROOT / "YAML/routing/nlp/actions",
        compiled_file,
        tool_catalog_file=SOURCE_ROOT / "YAML/routing/nlp/tool-catalog.v1.yml",
        settings=settings,
    )
    router = NlpRouter(
        settings,
        compiled_rules_file=compiled_file,
        slot_validators={"asset_ref": known_asset},
        asset_reference_resolver=known_asset_references,
    )
    dataset = yaml.safe_load(
        (SOURCE_ROOT / f"YAML/routing/nlp/datasets/{language}/host_status.yml").read_text(
            encoding="utf-8"
        )
    )
    phrases = tuple(
        (p if isinstance(p, str) else str(p.get("text", ""))).replace(
            "{host}", "intkvm1"
        )
        for p in dataset["phrases"]
    )

    # Production builds the grammar matcher AND creates the Stanza pipeline
    # at startup, before accepting requests (NlpRouter.initialize(), called
    # from agent/service.py's post_init hook -- confirmed via bootstrap.py
    # -> telegram/app.py). Matcher construction is separate from the Stanza
    # pipeline: skipping it left a ~7-9s first-call outlier in every
    # language, invisible to p50/p95 since a single outlier out of 100+
    # calls never lands above the p95 rank.
    await router.prepare_linguistic_backends()
    await router._document_for(language, phrases[0])
    router._grammar_matcher_for(language)

    durations = []
    for text in phrases:
        started = time.perf_counter()
        await router.route(text, language=language, language_confidence=1.0)
        durations.append(time.perf_counter() - started)

    ordered = sorted(durations)
    p95_index = max(0, int(len(ordered) * 0.95) - 1)
    return language, len(ordered), ordered[len(ordered) // 2], ordered[p95_index], ordered[-1]


# Run the command-line entry point for this module.
async def main() -> None:
    print(f"{'lang':<5} {'n':>4} {'p50':>8} {'p95':>8} {'max':>8}")
    for language in LANGUAGES:
        lang, n, p50, p95, worst = await measure(language)
        print(f"{lang:<5} {n:>4} {p50:>8.3f} {p95:>8.3f} {worst:>8.3f}")


asyncio.run(main())
