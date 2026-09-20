"""Import an explicit offline export into historical RAG, without reading the V1 Redis namespaces."""

import argparse
import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path

from nerdush.app.knowledge import operator_knowledge
from nerdush.compatibility.history import documents
from nerdush.contracts.base import strict_json, canonical_json


async def run(args):
    now = datetime.now(timezone.utc)
    values = documents(strict_json(args.export.read_text(encoding='utf-8')),tenant_id=args.tenant,
        access=strict_json(args.access.read_text(encoding='utf-8')),now=now)
    # All records are validated before any write; replay is idempotent. Conflicting
    # revisions require the ordinary explicit knowledge publication CAS workflow.
    services = operator_knowledge(args.config, environment=os.environ, clock=lambda: now)
    for document in values:
        await services.indexer.publish(document,expected_revision=None)
    print(canonical_json({'status':'completed','documents':len(values),'authority':'historical_record'}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export',required=True,type=Path)
    parser.add_argument('--access',required=True,type=Path)
    parser.add_argument('--tenant',required=True)
    parser.add_argument('--config',required=True,type=Path)
    asyncio.run(run(parser.parse_args()))


if __name__ == '__main__':
    main()
