"""Publish one explicit UTF-8 KnowledgeDocument JSON into a local V2 index."""

import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path

from nerdush.app.knowledge import knowledge_policy, prepare_knowledge
from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.knowledge import KnowledgeDocument


async def publish(args):
    document = KnowledgeDocument.model_validate_json(canonical_json(strict_json(args.document.read_text(encoding="utf-8"))))
    services = prepare_knowledge(directory=args.directory, policy=knowledge_policy(args.policy),
                                 clock=lambda: datetime.now(timezone.utc))
    indexed = await services.indexer.publish(document, expected_revision=args.expected_revision)
    print(canonical_json({"source_id": document.source_id, "document_id": document.document_id,
        "revision": document.revision, "document_digest": document.fingerprint(),
        "indexed_chunks": len(indexed.chunks), "index_digest": indexed.fingerprint()}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--document", required=True, type=Path)
    parser.add_argument("--expected-revision", help="Current revision for an update; omit only for a new document")
    asyncio.run(publish(parser.parse_args()))


if __name__ == "__main__":
    main()
