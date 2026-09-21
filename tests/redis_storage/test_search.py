from unittest import TestCase

from nerdush.contracts.knowledge import EmbeddingProfile
from nerdush.storage.redis import RedisBackend
from nerdush.storage.search import SearchIndex


class Client:
    def __init__(self):
        self.calls = []

    def execute_command(self, *arguments):
        self.calls.append(arguments)
        return [2, b"cache:key:one", [b"distance", b"0.02"],
                b"cache:key:two", [b"distance", b"0.20"]]


class SearchIndexTests(TestCase):
    def test_nearest_returns_explicit_cosine_similarity_inside_partition(self):
        client = Client()
        index = SearchIndex(RedisBackend(client, "nerdush:test:search"), candidate_k=5)
        index.ensure = lambda profile: None
        profile = EmbeddingProfile(profile_id="space", revision="1", dimensions=2)
        rows = index.nearest(profile=profile, document="a" * 64,
                             vector=(1.0, 0.0), count=2)
        self.assertEqual(rows, (("cache:key:one", 0.98), ("cache:key:two", 0.8)))
        command = client.calls[0]
        self.assertIn("@document:{" + "a" * 64 + "}", command[2])
        self.assertIn("@vector $v EF_RUNTIME 50 AS distance", command[2])

    def test_nearest_rejects_unescaped_partition_or_wrong_vector(self):
        index = SearchIndex(RedisBackend(Client(), "nerdush:test:search"), candidate_k=5)
        profile = EmbeddingProfile(profile_id="space", revision="1", dimensions=2)
        for document, vector in (("unsafe|tag", (1.0, 0.0)), ("a" * 64, (1.0,))):
            with self.subTest(document=document, vector=vector), self.assertRaises(ValueError):
                index.nearest(profile=profile, document=document, vector=vector)
