"""Stage 3 composition seam; deliberately not wired to any bot entry point."""

from nerdush.capabilities.publication import CatalogStore
from nerdush.capabilities.registration import CapabilityRegistration, discover
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.catalog_resources import CatalogBuildPolicy


def prepare_catalog(registrations: tuple[CapabilityRegistration, ...], policy: CatalogBuildPolicy,
                    store: CatalogStore, *, expected_digest: str | None) -> RuntimeCatalog:
    explicit = discover(registrations)
    candidate = RuntimeCatalog(explicit, policy)  # validate, compile, fingerprint off-lock
    return store.publish(candidate, expected_digest=expected_digest)
