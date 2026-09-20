"""Operator configuration shared by preparation and side-effect-free inspection."""

from dataclasses import dataclass
from pathlib import Path
import re

from nerdush.capabilities.infrastructure.protocols import Asset
from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.transport import TelegramPolicy


@dataclass(frozen=True)
class ApplicationConfiguration:
    values: dict
    telegram: TelegramPolicy
    assets: tuple[Asset, ...]


def read_configuration(path: Path) -> ApplicationConfiguration:
    config = strict_json(path.read_text(encoding='utf-8'))
    paths = ('directory', 'config_root', 'model_dir', 'inventory_file',
             'telegram_file', 'livestatus_socket')
    expected = {'schema_id', 'telegram_token_env', 'redis', *paths}
    if (not isinstance(config, dict) or not expected.issubset(config)
            or set(config) - expected - {'compiled_directory'}
            or config['schema_id'] != 'nerdush.application/v1'):
        raise ValueError('unsupported_application_configuration')
    for key in (*paths, *(('compiled_directory',) if 'compiled_directory' in config else ())):
        if not isinstance(config[key], str) or not Path(config[key]).is_absolute():
            raise ValueError('application_requires_absolute_paths')
    if (not isinstance(config['telegram_token_env'], str)
            or not re.fullmatch('[A-Z_][A-Z0-9_]*', config['telegram_token_env'])):
        raise ValueError('invalid_telegram_token_environment_name')
    state = Path(config['directory']).resolve()
    # A dedicated state directory must not contain or be contained by configuration,
    # model or source mounts. Resolve symlinks before checking containment.
    for protected in (path, *(Path(config[key]) for key in paths if key != 'directory')):
        protected = protected.resolve()
        if state == protected or state in protected.parents or protected in state.parents:
            raise ValueError('application_state_overlaps_readonly_input')
    if 'compiled_directory' in config:
        compiled = Path(config['compiled_directory']).resolve()
        for protected in (state, path, *(Path(config[key]) for key in paths if key != 'directory')):
            protected = protected.resolve()
            if compiled == protected or compiled in protected.parents or protected in compiled.parents:
                raise ValueError('compiled_directory_overlaps_application_input_or_state')
    policy = TelegramPolicy.model_validate_json(canonical_json(strict_json(
        Path(config['telegram_file']).read_text(encoding='utf-8'))))
    if not policy.allowed_user_ids:
        raise ValueError('explicit_telegram_authorization_required')
    raw = strict_json(Path(config['inventory_file']).read_text(encoding='utf-8'))
    if (not isinstance(raw, dict) or set(raw) != {'tenant_id', 'assets'}
            or raw['tenant_id'] != policy.tenant_id or not isinstance(raw['assets'], list)):
        raise ValueError('inventory_tenant_mismatch')
    assets = tuple(Asset(**{**a, 'aliases': tuple(a.get('aliases', [])),
                           'groups': tuple(a.get('groups', []))}) for a in raw['assets'])
    if len({a.name for a in assets}) != len(assets):
        raise ValueError('duplicate_inventory_name')
    return ApplicationConfiguration(config, policy, assets)
