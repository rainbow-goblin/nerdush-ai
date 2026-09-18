"""Emit reproducible V2 JSON schemas, or verify the checked-in schema fingerprint gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from nerdush.contracts.codec import CONTRACT_TYPES, schema_document, schema_fingerprints, schema_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--schema", help="one complete JSON Schema by schema_id")
    args = parser.parse_args()
    if args.check:
        path = Path(__file__).resolve().parents[1] / "schemas/v2/contract-fingerprints.json"
        expected = json.loads(path.read_text())
        actual = schema_fingerprints()
        if expected != actual:
            changed = sorted(key for key in expected.keys() | actual.keys()
                             if expected.get(key) != actual.get(key))
            print("Schema drift: " + ", ".join(changed))
            return 1
        print(f"Schema gate passed: {len(actual)} versioned contracts.")
    elif args.schema:
        selected = next((kind for kind in CONTRACT_TYPES if schema_id(kind) == args.schema), None)
        if selected is None:
            parser.error("unknown schema_id")
        print(json.dumps(schema_document(selected), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(json.dumps(schema_fingerprints(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
