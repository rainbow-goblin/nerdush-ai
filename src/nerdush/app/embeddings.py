"""Construct the configured embedding route without making a request."""

from nerdush.contracts.knowledge import EmbeddingProfile
from nerdush.models.embeddings import HTTPEmbeddings
from nerdush.models.providers import ProviderConnection
from .providers import _DRIVERS


def load_embeddings(value, *, environment, http=None):
    alias = value["embedding_route"]
    model = value["models"][alias]
    configured = value["connections"][model["connection"]]
    environment_name = configured["api_key_env"]
    connection = ProviderConnection(model["connection"],
        _DRIVERS[configured["driver"]], configured["base_url"],
        environment.get(environment_name, "") if environment_name else "")
    profile = EmbeddingProfile(profile_id=model["embedding_space_id"],
        revision=str(model["index_version"]), dimensions=model["dimensions"])
    return HTTPEmbeddings(connection, profile=profile, model=model["model"],
                          http=http, timeout=model["timeout_seconds"])
