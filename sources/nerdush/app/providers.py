"""Construct model providers from the unified operator configuration."""

from dataclasses import dataclass

from nerdush.contracts.base import JsonObject
from nerdush.contracts.composition import ModelCandidate, ModelProfile
from nerdush.models.providers import ProviderConnection, StructuredHTTPProvider
from nerdush.models.semantic_cache import SemanticCachePolicy


_DRIVERS = {
    "openai": "openai_responses",
    "fireworks": "fireworks",
    "google": "google_interactions",
    "ollama": "ollama",
}


@dataclass(frozen=True)
class ClassifierContextPolicy:
    history_turns: int
    assistant_text_limit_chars: int

    def __post_init__(self):
        if (type(self.history_turns) is not int or not 0 <= self.history_turns <= 10
                or type(self.assistant_text_limit_chars) is not int
                or not 128 <= self.assistant_text_limit_chars <= 4096):
            raise ValueError("classifier_context_policy_invalid")


@dataclass(frozen=True)
class ClassifierRoute:
    candidates: tuple[ModelCandidate, ...]
    comparison_candidates: tuple[ModelCandidate, ...]
    comparison_max_pending: int
    context: ClassifierContextPolicy
    semantic_cache_enabled: bool
    semantic_cache: SemanticCachePolicy


def load_providers(value, *, environment, http=None):
    """Build every configured chat route without provider discovery or I/O."""
    connections, models = value["connections"], value["models"]
    providers = {}
    for alias, model in models.items():
        if model["capability"] != "chat":
            continue
        connection_name = model["connection"]
        configured = connections[connection_name]
        provider_id = connection_name + ":" + alias
        environment_name = configured["api_key_env"]
        secret = environment.get(environment_name, "") if environment_name else ""
        connection = ProviderConnection(provider_id, _DRIVERS[configured["driver"]],
            configured["base_url"], secret,
            ((model["model"], JsonObject.from_value("provider.options/v1",
                                                    model["provider_options"])),))
        providers[provider_id] = StructuredHTTPProvider(connection, http=http)

    def candidate(alias):
        model = models[alias]
        return ModelCandidate(candidate_id=alias,
            provider_id=model["connection"] + ":" + alias,
            model_id=model["model"], context_tokens=model["context_length"],
            input_tokens=model["context_length"] - model["max_output_tokens"],
            output_tokens=model["max_output_tokens"],
            timeout_ms=int(model["timeout_seconds"] * 1000),
            attempts=model["attempts"])

    profiles = tuple(ModelProfile(profile_class=item["profile_class"],
        consultation_level=item["consultation_level"],
        candidates=tuple(candidate(alias) for alias in item["candidates"]))
        for item in value["profiles"])
    configured_classifier = value["classifier"]
    comparison = configured_classifier["comparison"]
    context = configured_classifier["context"]
    cache = configured_classifier["semantic_cache"]
    verification = cache["verification"]
    classifier = ClassifierRoute(
        candidates=tuple(candidate(alias) for alias in configured_classifier["candidates"]),
        comparison_candidates=(tuple(candidate(alias) for alias in comparison["candidates"])
                               if comparison["enabled"] else ()),
        comparison_max_pending=comparison["max_pending_requests"],
        context=ClassifierContextPolicy(history_turns=context["history_turns"],
            assistant_text_limit_chars=context["assistant_text_limit_chars"]),
        semantic_cache_enabled=cache["enabled"],
        semantic_cache=SemanticCachePolicy(
            minimum_similarity=float(cache["minimum_similarity"]),
            minimum_confidence=float(cache["minimum_confidence"]),
            candidates=cache["candidates"],
            max_entries_per_signature=cache["max_entries_per_signature"],
            verification_enabled=verification["enabled"],
            verification_max_pending=verification["max_pending_requests"]),
    )
    return providers, profiles, classifier
