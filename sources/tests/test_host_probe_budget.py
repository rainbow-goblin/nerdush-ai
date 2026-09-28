import asyncio

from nerdush.agent.service import _reserve_host_probe


class RedisStub:
    # Initialize RedisStub from the supplied settings and collaborators.
    def __init__(self):
        self.values = {}

    # Set the requested value.
    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(key)


# Regression case: all live sources share host budget across requests.
def test_all_live_sources_share_host_budget_across_requests():
    # Run the requested value.
    async def run():
        redis = RedisStub()

        # Reserve the requested value.
        async def reserve(host, request):
            return await _reserve_host_probe(
                redis, prefix="topology", host=host,
                request_id=request, interval_seconds=60,
            )

        assert await reserve("Node1", "request-a")
        assert await reserve("node1", "request-a")  # next source in same cycle
        assert not await reserve("node1", "request-b")
        assert await reserve("node2", "request-b")
        assert len(redis.values) == 2

    asyncio.run(run())
