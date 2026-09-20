"""The mandatory NLP gate uses actual production capability metadata."""
from pathlib import Path
from nerdush.capabilities.infrastructure.catalog import Infrastructure, registration
from nerdush.capabilities.infrastructure.protocols import Asset
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.catalog_resources import CatalogBuildPolicy


def corpus_catalog(settings):
    domain = Infrastructure((Asset('node1'), Asset('node2')), checkmk=None, ssh=None, network=None, tenant_id='test')
    root = Path(__file__).resolve().parents[2]
    return RuntimeCatalog((registration(domain, root / 'resources/infra-nlp.json'),), CatalogBuildPolicy(
        code_revision='v2-integration-13', linguistic_revision=settings.revision,
        required_languages=('en','es','he','pt','ru')))
