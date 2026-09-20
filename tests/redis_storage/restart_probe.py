"""CI-only probe across a hard restart of its isolated Redis Stack container."""
import os
import sys
from nerdush.storage.redis import RedisBackend, atomic
from nerdush.storage.search import SearchIndex
from tests.knowledge.fixtures import hybrid_policy


class Probe:
    def __init__(self):
        self.backend = RedisBackend.from_config({
            'url': os.environ['NERDUSH_TEST_REDIS_URL'], 'namespace': 'nerdush:ci:restart',
            'runtime_db': 1, 'session_db': 2, 'memory_db': 3,
            'vector_db': 0, 'checkpoint_db': 0,
            'socket_timeout_seconds': 5, 'connect_timeout_seconds': 2,
            'transaction_attempts': 16}, 'vector_db')
        self.index = SearchIndex(self.backend)
        self.profile = hybrid_policy().search.embedding

    @atomic
    def write(self):
        self.index.ensure(self.profile)
        with self.backend.transaction() as tx:
            tx.insert(('state', 'tenant', 'session'), 'receipt', {'sequence': 7, 'claim': 'completed'})
            self.index.publish(tx, profile=self.profile, document='a'*64, ordinal=0,
                               terms=('durability',), vector=(1.0, 0.0, 0.0))

    @atomic
    def verify(self):
        with self.backend.transaction() as tx:
            assert tx.get(('state', 'tenant', 'session'), 'receipt') == {'sequence': 7, 'claim': 'completed'}
        found = self.index.candidates(profile=self.profile, documents=('a'*64,),
                                      terms=('durability',), vector=(1.0, 0.0, 0.0))
        assert len(found) == 1, found


probe = Probe()
probe.backend.verify(search=True)
config = probe.backend.client.config_get('append*')
assert config['appendonly'] == 'yes' and config['appendfsync'] == 'always'
getattr(probe, sys.argv[1])()
print('Redis AOF/search restart probe:', sys.argv[1], 'passed')
