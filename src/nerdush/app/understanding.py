"""Stage 4 startup seam. No transport, graph, execution or V1 entry-point wiring."""

import asyncio
from pathlib import Path
from typing import Callable

from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.identity import Scope
from nerdush.contracts.understanding import AdaptiveUnderstandingPort, EntitySnapshot, LinguisticSettings
from nerdush.nlp.catalog import ensure_catalog
from nerdush.nlp.stanza import StanzaPool
from nerdush.turn.understanding import UnderstandingService


def linguistic_settings(path: Path) -> LinguisticSettings:
    return LinguisticSettings.model_validate_json(path.read_text(encoding="utf-8"), strict=True)


async def prepare_understanding(catalog: RuntimeCatalog, settings: LinguisticSettings,
        model_dir: Path, cache_file: Path, entity_source: Callable[[Scope], EntitySnapshot],
        *, adaptive: AdaptiveUnderstandingPort | None = None,
        default_collection_id: str | None = None) -> UnderstandingService:
    if catalog.manifest.policy.linguistic_revision != settings.revision:
        raise ValueError("catalog_linguistic_policy_mismatch")
    pool = StanzaPool(settings, model_dir)
    await asyncio.to_thread(pool.prepare)
    compiled = await asyncio.to_thread(ensure_catalog, catalog.manifest, pool, cache_file)
    # A caller receives only a fully prepared candidate. Existing references are
    # untouched if any model, cache, self-match or matcher construction fails.
    return await asyncio.to_thread(UnderstandingService, catalog.manifest, compiled.catalog, pool,
        settings, entity_source, catalog.validate_payload, adaptive, default_collection_id)
