"""Explicit development/CI provisioning; never called by request handling."""

import argparse
import importlib.metadata
from pathlib import Path

from nerdush.app.understanding import linguistic_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path("config/v2/linguistics.json"))
    parser.add_argument("--model-dir", type=Path, required=True)
    args = parser.parse_args()
    settings = linguistic_settings(args.settings)
    if importlib.metadata.version("stanza") != settings.stanza_version:
        raise RuntimeError("stanza_version_mismatch")
    import stanza
    for i, spec in enumerate(settings.languages):
        stanza.download(spec.language, model_dir=str(args.model_dir), package=spec.package,
            processors=spec.processors, resources_version=settings.resources_version,
            download_json=i == 0, verbose=False)
    # Pipeline preparation independently opens all required processors and
    # fingerprints actual model bytes, not merely the existence of directories.


if __name__ == "__main__":
    main()
