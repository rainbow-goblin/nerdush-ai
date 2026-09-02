"""Prepare all required deterministic linguistic models before service startup."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from nerdush.config import load_nlp_routing_settings
from nerdush.routing import NlpRouter


async def _run(config_path: Path) -> None:
    router = NlpRouter(load_nlp_routing_settings(config_path))
    await router.prepare_linguistic_backends()
    print("linguistic_models_ready")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify image-baked SpaCy and Stanza routing models without downloads."
    )
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(_run(args.config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
