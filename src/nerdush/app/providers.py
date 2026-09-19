"""Load explicit model policy and credentials without changing either."""

from nerdush.contracts.base import JsonObject, strict_json
from nerdush.contracts.composition import ModelCandidate, ModelProfile
from nerdush.models.providers import ProviderConnection, StructuredHTTPProvider


def load_providers(path, *, environment, http=None):
    value = strict_json(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or set(value) != {'schema_id','connections','models','profiles','classifier'} or value['schema_id'] != 'nerdush.provider-config/v1':
        raise ValueError('unsupported_provider_configuration')
    models = value['models']
    providers = {}
    for name, config in value['connections'].items():
        if set(config) != {'driver','base_url','api_key_env'}:
            raise ValueError('invalid_connection_configuration')
        # Multiple profiles may use the same model with different options: assign
        # a distinct provider identity per model entry, so options never overwrite.
        for alias, model in models.items():
            if model['provider_id'] != name:
                continue
            provider_id = name + ':' + alias
            secret = environment.get(config['api_key_env'], '') if config['api_key_env'] else ''
            connection = ProviderConnection(provider_id, config['driver'], config['base_url'], secret,
                ((model['model_id'], JsonObject.from_value('provider.options/v1', model['options'])),))
            providers[provider_id] = StructuredHTTPProvider(connection, http=http)
    def candidate(alias):
        model = models[alias]
        if set(model) != {'provider_id','model_id','context_tokens','input_tokens','output_tokens','timeout_ms','options'}:
            raise ValueError('invalid_model_configuration')
        return ModelCandidate(candidate_id=alias, provider_id=model['provider_id'] + ':' + alias,
            model_id=model['model_id'], context_tokens=model['context_tokens'], input_tokens=model['input_tokens'],
            output_tokens=model['output_tokens'], timeout_ms=model['timeout_ms'], attempts=1)
    profiles = tuple(ModelProfile(profile_class=p['profile_class'], consultation_level=p['consultation_level'],
        candidates=tuple(candidate(alias) for alias in p['candidates'])) for p in value['profiles'])
    classifier = tuple(candidate(alias) for alias in value['classifier'])
    if not classifier:
        raise ValueError('classifier_policy_missing')
    return providers, profiles, classifier
