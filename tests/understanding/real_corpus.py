"""The mandatory NLP gate uses actual production capability metadata."""
from pathlib import Path
from nerdush.capabilities.infrastructure.catalog import Infrastructure, registration
from nerdush.capabilities.infrastructure.protocols import Asset
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.catalog_resources import CatalogBuildPolicy


def corpus_catalog(settings, runtime=None):
    domain = Infrastructure((Asset('node1'), Asset('node2')), checkmk=None, ssh=None, network=None, tenant_id='test')
    root = Path(__file__).resolve().parents[2]
    source = root / 'resources/nlp'
    paths = runtime or {
        'nlp_actions_directory': source / 'actions',
        'nlp_datasets_directory': source / 'datasets',
        'nlp_evidence_directory': source / 'evidence',
        'nlp_tool_catalog_file': source / 'tool-catalog.v1.yml',
    }
    return RuntimeCatalog((registration(domain,
        actions_directory=Path(paths['nlp_actions_directory']),
        datasets_directory=Path(paths['nlp_datasets_directory']),
        evidence_directory=Path(paths['nlp_evidence_directory']),
        tool_catalog_file=Path(paths['nlp_tool_catalog_file'])),), CatalogBuildPolicy(
        code_revision='v2-integration-13', linguistic_revision=settings.revision,
        required_languages=('en','es','he','pt','ru')))
