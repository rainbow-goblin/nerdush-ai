"""Import current topology2 dump anchors into an empty Redis checkpoint."""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from nerdush.config import load_settings
from nerdush.memory.redis_clients import RedisClients
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.identity_store import RedisIdentityStore


async def main(config, dump):
    settings = load_settings(Path(config))
    policy = settings.topology.enrichment
    if policy is None or not policy.identity_store_key:
        raise RuntimeError("config.yml.topology.enrichment.identity_store_key is required")
    clients = RedisClients.build(settings.redis)
    try:
        store = RedisIdentityStore(clients.runtime, policy.identity_store_key, default_catalogue().declaration)
        count = await store.import_dump(dump)
        print(f"Imported anchors: {count}; existing checkpoint was empty")
    finally:
        await clients.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dump", help="current topology2 ZIP dump, before upgrading")
    parser.add_argument("--config", required=True, help="operator config.yml")
    args = parser.parse_args()
    asyncio.run(main(args.config, args.dump))
