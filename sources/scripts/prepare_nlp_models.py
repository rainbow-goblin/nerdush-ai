"""Prepare all required deterministic linguistic models before service startup."""

from __future__ import annotations

import argparse
from pathlib import Path

from nerdush.config import load_nlp_routing_settings
from nerdush.routing.stanza_models import ensure_stanza_models


# Run the requested value.
def _run(config_path: Path, *, force: bool) -> None:
    settings = load_nlp_routing_settings(config_path)
    status = ensure_stanza_models(
        model_dir=settings.stanza_model_dir,
        resources_version=settings.stanza_resources_version,
        packages={
            language: settings.stanza_model_packages[language]
            for language in sorted(settings.supported_languages)
        },
        processors={
            language: settings.stanza_processors_by_language[language]
            for language in sorted(settings.supported_languages)
        },
        allow_download=True,
        force=force,
    )
    state = "refreshed" if status.refreshed else "cache_hit"
    print(f"stanza_models_ready state={state} fingerprint={status.fingerprint}")


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Prepare or verify the versioned persistent Stanza model cache."
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Refresh models even when the cache manifest matches.",
    )
    args = parser.parse_args()
    _run(args.config, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
