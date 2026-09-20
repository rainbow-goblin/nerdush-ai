"""Explicit embedding adapter with immutable profile/space identity."""

import math
from .providers import JsonHTTP


class HTTPEmbeddings:
    def __init__(self, connection, *, profile, model, http=None, timeout=120):
        if connection.driver not in {'openai_responses', 'fireworks'}:
            raise ValueError('embedding_driver_not_supported')
        self.connection, self.profile, self.model = connection, profile, model
        self.http, self.timeout = http or JsonHTTP(), timeout

    async def embed(self, profile, texts):
        if profile != self.profile or not texts or any(not isinstance(t, str) or not t.strip() for t in texts):
            raise ValueError('embedding_profile_or_input_mismatch')
        response = await self.http.post(self.connection.base_url.rstrip('/') + '/embeddings',
            {'Authorization': 'Bearer ' + self.connection.api_key},
            {'model': self.model, 'input': list(texts), 'dimensions': profile.dimensions, 'encoding_format': 'float'}, self.timeout)
        rows = response.get('data', [])
        if len(rows) != len(texts) or sorted(r.get('index', -1) for r in rows) != list(range(len(texts))):
            raise ValueError('embedding_response_indices_invalid')
        vectors = []
        for row in sorted(rows, key=lambda r: r['index']):
            value = row.get('embedding')
            if (not isinstance(value, list) or len(value) != profile.dimensions
                    or any(type(v) not in (int,float) or not math.isfinite(v) for v in value)
                    or not any(v != 0 for v in value)):
                raise ValueError('embedding_vector_invalid')
            vectors.append(tuple(float(v) for v in value))
        return tuple(vectors)
