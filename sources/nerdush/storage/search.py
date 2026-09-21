"""Versioned RediSearch HASH indexes, exact term queries and HNSW candidates."""

import math
import re
import struct
from redis.exceptions import ResponseError
from nerdush.contracts.base import digest
from .redis import require_backend


class SearchIndex:
    def __init__(self, backend, *, hnsw_m=16, ef_construction=200, ef_runtime=50, page_size=256, candidate_k=20):
        self.backend = require_backend(backend)
        self.hnsw_m, self.ef_construction, self.ef_runtime = hnsw_m, ef_construction, ef_runtime
        self.page_size, self.candidate_k = page_size, candidate_k
        if any(type(n) is not int or n <= 0 for n in (hnsw_m, ef_construction, ef_runtime, page_size, candidate_k)):
            raise ValueError('invalid_search_index_parameters')

    def identity(self, profile):
        return digest(['search-hash-v1', None if profile is None else profile.model_dump(mode='json'),
                       self.hnsw_m, self.ef_construction])

    def prefix(self, profile):
        return self.backend.namespace + ':search:' + self.identity(profile) + ':'

    def name(self, profile):
        return self.backend.namespace + ':index:' + self.identity(profile)

    def ensure(self, profile):
        name, prefix = self.name(profile), self.prefix(profile)
        command = ['FT.CREATE', name, 'ON', 'HASH', 'PREFIX', '1', prefix, 'STOPWORDS', '0',
                   'SCHEMA', 'document', 'TAG', 'CASESENSITIVE', 'content', 'TEXT', 'NOSTEM']
        if profile is not None:
            command += ['vector', 'VECTOR', 'HNSW', '10', 'TYPE', 'FLOAT32', 'DIM', profile.dimensions,
                        'DISTANCE_METRIC', 'COSINE', 'M', self.hnsw_m, 'EF_CONSTRUCTION', self.ef_construction]
        try:
            self.backend.client.execute_command(*command)
        except ResponseError as error:
            if 'index already exists' not in str(error).lower():
                raise
        info = self.backend.client.execute_command('FT.INFO', name)
        fields = dict(zip(info[::2], info[1::2]))
        definition = fields[b'index_definition']
        definition = dict(zip(definition[::2], definition[1::2]))
        if definition.get(b'key_type') != b'HASH' or definition.get(b'prefixes') != [prefix.encode()]:
            raise ValueError('redis_search_index_definition_changed')
        attrs = [dict(zip(a[::2], a[1::2])) for a in fields[b'attributes']]
        by_name = {a[b'attribute']: a for a in attrs}
        if by_name.get(b'document', {}).get(b'type') != b'TAG' or by_name.get(b'content', {}).get(b'type') != b'TEXT':
            raise ValueError('redis_search_index_schema_changed')
        if profile is not None:
            vector = by_name.get(b'vector', {})
            if (vector.get(b'type') != b'VECTOR' or vector.get(b'algorithm') != b'HNSW'
                    or int(vector.get(b'dim', 0)) != profile.dimensions
                    or vector.get(b'data_type') != b'FLOAT32' or vector.get(b'distance_metric') != b'COSINE'):
                raise ValueError('redis_search_embedding_space_changed')

    def publish(self, tx, *, profile, document, ordinal, terms, vector=()):
        key = self.prefix(profile) + digest([document, ordinal])
        fields = {'document': document, 'content': ' '.join(terms)}
        if profile is not None:
            if len(vector) != profile.dimensions:
                raise ValueError('redis_search_vector_dimensions')
            fields['vector'] = struct.pack('<' + 'f' * len(vector), *vector)
        tx.publish_hash(key, fields)
        return key

    def _ids(self, profile, query, *, parameters=(), count=None):
        offset, found = 0, set()
        while True:
            size = self.page_size if count is None else min(self.page_size, count - offset)
            if size <= 0:
                break
            command = ['FT.SEARCH', self.name(profile), query, 'NOCONTENT', 'LIMIT', offset, size]
            if parameters:
                command += ['PARAMS', len(parameters), *parameters]
            result = self.backend.client.execute_command(*command, 'DIALECT', '2')
            found.update(k.decode() if isinstance(k, bytes) else k for k in result[1:])
            offset += len(result)-1
            if len(result) == 1 or offset >= int(result[0]) or count is not None and offset >= count:
                break
        return found

    def candidates(self, *, profile, documents, terms, vector=None):
        if not documents:
            return set()
        self.ensure(profile)
        allowed = '@document:{' + '|'.join(sorted(set(documents))) + '}'
        result = set()
        if terms:
            # Terms are Unicode alphanumerics produced by the caller's tokenizer.
            if any(not word.isalnum() for word in terms):
                raise ValueError('unsafe_search_term')
            result.update(self._ids(profile, allowed + ' @content:(' + '|'.join(terms) + ')'))
        if vector is not None:
            if profile is None or len(vector) != profile.dimensions:
                raise ValueError('redis_search_query_dimensions')
            query = '(' + allowed + ')=>[KNN ' + str(self.candidate_k) + ' @vector $v EF_RUNTIME ' + str(self.ef_runtime) + ']'
            result.update(self._ids(profile, query,
                parameters=('v', struct.pack('<' + 'f' * len(vector), *vector)), count=self.candidate_k))
        return result

    def nearest(self, *, profile, document, vector, count=None):
        """Return explicitly scored cosine neighbors inside one exact document partition."""
        if (profile is None or len(vector) != profile.dimensions
                or not re.fullmatch(r"[a-f0-9]{64}", document)):
            raise ValueError('redis_search_nearest_query_invalid')
        count = self.candidate_k if count is None else count
        if type(count) is not int or not 0 < count <= self.candidate_k:
            raise ValueError('redis_search_nearest_count_invalid')
        self.ensure(profile)
        query = ('(@document:{' + document + '})=>[KNN ' + str(count)
                 + ' @vector $v EF_RUNTIME ' + str(self.ef_runtime) + ' AS distance]')
        packed = struct.pack('<' + 'f' * len(vector), *vector)
        result = self.backend.client.execute_command(
            'FT.SEARCH', self.name(profile), query,
            'PARAMS', 2, 'v', packed,
            'SORTBY', 'distance', 'ASC',
            'RETURN', 1, 'distance',
            'LIMIT', 0, count,
            'DIALECT', 2,
        )
        rows = []
        for offset in range(1, len(result), 2):
            key, fields = result[offset], result[offset + 1]
            values = dict(zip(fields[::2], fields[1::2]))
            raw = values.get(b'distance', values.get('distance'))
            distance = float(raw)
            if not math.isfinite(distance) or not 0 <= distance <= 2:
                raise ValueError('redis_search_nearest_distance_invalid')
            rows.append((key.decode() if isinstance(key, bytes) else key, 1.0 - distance))
        return tuple(rows)
