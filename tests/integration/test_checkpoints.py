from tests.redis_support import redis_backend
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.turn.checkpoints import RedisCheckpointer
from tests.engines.test_lifecycle import graph, mutation
from tests.turn.fixtures import resume_reply


class CheckpointTests(IsolatedAsyncioTestCase):
    async def test_pause_restart_resume_and_duplicate_do_not_repeat_mutation(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'checkpoints.redis'
            h = mutation()
            first = graph(h, RedisCheckpointer(redis_backend(path)))
            state = await first.run(h.request)
            self.assertEqual(state.status, 'waiting_approval')
            second = graph(h, RedisCheckpointer(redis_backend(path)))
            recovered = await second.run(h.request)
            self.assertEqual(recovered, state)
            reply = resume_reply(state)
            finished = await second.resume(h.identity, reply)
            self.assertEqual(finished.status, 'completed')
            third = graph(h, RedisCheckpointer(redis_backend(path)))
            self.assertEqual(await third.run(h.request), finished)
            with self.assertRaises(ValueError):
                await third.resume(h.identity, reply)
