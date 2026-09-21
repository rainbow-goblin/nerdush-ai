"""Explicit development/CI provisioning; never called by request handling."""

import argparse
import importlib.metadata
from pathlib import Path

from nerdush.app.configuration import read_configuration


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("sources/config.yml"))
    args = parser.parse_args()
    configuration = read_configuration(args.config)
    settings = configuration.linguistics
    model_dir = Path(configuration.values['runtime']['model_directory'])
    if importlib.metadata.version("stanza") != settings.stanza_version:
        raise RuntimeError("stanza_version_mismatch")
    import stanza
    for i, spec in enumerate(settings.languages):
        stanza.download(spec.language, model_dir=str(model_dir), package=spec.package,
            processors=spec.processors, resources_version=settings.resources_version,
            download_json=i == 0, verbose=False)
    # Pipeline preparation independently opens all required processors and
    # fingerprints actual model bytes, not merely the existence of directories.


if __name__ == "__main__":
    main()
