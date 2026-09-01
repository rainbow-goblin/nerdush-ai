"""Prepare all required deterministic linguistic models before service startup."""

from __future__ import annotations

import argparse
import asyncio

from nerdush.config import NlpRoutingSettings
from nerdush.routing import NlpRouter


async def _run(hebrew_worker_python: str) -> None:
    settings = NlpRoutingSettings(hebrew_worker_python=hebrew_worker_python)
    router = NlpRouter(settings)
    await router.prepare_linguistic_backends()
    print("linguistic_models_ready")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download and verify full SpaCy, HebPipe and HebSpaCy routing models."
    )
    parser.add_argument(
        "--hebrew-worker-python",
        default="/opt/nerdush/hebrew-nlp/bin/python",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.hebrew_worker_python))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
