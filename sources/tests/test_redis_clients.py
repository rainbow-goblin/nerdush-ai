from nerdush.config import RedisSettings
from nerdush.memory import redis_clients as module


# Regression case: checkpointer uses search capable db zero.
def test_checkpointer_uses_search_capable_db_zero(monkeypatch) -> None:
    calls: list[dict] = []

    # Provide a test double for from url.
    def fake_from_url(url: str, **kwargs):
        calls.append({"url": url, **kwargs})
        return object()

    monkeypatch.setattr(module.redis, "from_url", fake_from_url)

    clients = module.RedisClients.build(
        RedisSettings(
            url="redis://redis-stack:6379",
            runtime_db=1,
            session_db=2,
            memory_db=3,
            vector_db=0,
            checkpoint_db=0,
        )
    )

    assert calls[1]["db"] == 2
    assert calls[3]["db"] == 0
    assert calls[4]["db"] == 0
    assert clients.sessions is not clients.checkpoints
