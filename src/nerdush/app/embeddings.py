"""Load the existing embedding provider and space without making a request."""

from nerdush.contracts.base import strict_json
from nerdush.contracts.knowledge import EmbeddingProfile
from nerdush.models.embeddings import HTTPEmbeddings
from nerdush.models.providers import ProviderConnection


def load_embeddings(root, *, environment, http=None):
    value = strict_json((root / 'embeddings.json').read_text(encoding='utf-8'))
    required = {'connection', 'model', 'profile', 'timeout_seconds'}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError('invalid_embedding_configuration')
    profile = EmbeddingProfile.model_validate(value['profile'])
    providers = strict_json((root / 'providers.json').read_text(encoding='utf-8'))
    config = providers['connections'][value['connection']]
    if type(value['timeout_seconds']) not in (int, float) or value['timeout_seconds'] <= 0:
        raise ValueError('invalid_embedding_timeout')
    connection = ProviderConnection(value['connection'], config['driver'], config['base_url'],
        environment.get(config['api_key_env'], ''))
    return HTTPEmbeddings(connection, profile=profile, model=value['model'], http=http, timeout=value['timeout_seconds'])
