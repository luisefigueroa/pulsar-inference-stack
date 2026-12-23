"""Publication policy for verified current serving specs.

Callers check the schema and canonical identity first. Keep the inspection
read-only so admission cannot change a frozen recipe or its spec ID.
"""
from __future__ import annotations

import re
from typing import Any

CATALOG_SUPPORTED = {'vllm': True, 'flare': True}
# Each reviewed entry binds runtime version, public repository and image digest.
# A serving adapter or a registry tag alone cannot authorize publication.
FLARE_CATALOG_IMAGES: frozenset[tuple[str, str, str]] = frozenset({
    ('0.7.7', 'ghcr.io/luisefigueroa/pulsar-flare', 'sha256:fce380424023efcd302023fef581f6528be429ccde767609f6ac9cea06d97b6c'),
})
PARSERS = {'--tool-call-parser', '--reasoning-parser'}
AUTO = '--enable-auto-tool-choice'
AUTO_SWITCHES = {AUTO, '--disable-auto-tool-choice', '--no-enable-auto-tool-choice'}
OPTION = re.compile(r'^(--|-[A-Za-z])')


class CatalogPolicyError(ValueError):
    pass


def _validate_vllm(args: list[str], label: str) -> None:
    # The launcher appends its own options after the recipe tokens.
    if '--' in args:
        raise CatalogPolicyError(f'{label}: remove the standalone -- from engine arguments')
    seen = set()
    for index, token in enumerate(args):
        if not token.startswith('--'):
            continue
        # vLLM accepts underscores in option names. Canonical recipes can
        # still contain an inline assignment for those spellings.
        name, equals, inline = token.partition('=')
        flag = name.replace('_', '-')
        if flag not in PARSERS and flag not in AUTO_SWITCHES:
            continue
        if flag in seen:
            raise CatalogPolicyError(f'{label}: duplicate option {flag}')
        following = args[index + 1] if index + 1 < len(args) else None
        if flag in PARSERS:
            value = inline if equals else following
            if not value or not value.strip() or value.startswith('-'):
                raise CatalogPolicyError(f'{label}: {flag} requires a nonempty parser name')
        else:
            if seen & AUTO_SWITCHES:
                raise CatalogPolicyError(f'{label}: specify only one automatic tool choice switch')
            if equals or (following is not None and not OPTION.match(following)):
                raise CatalogPolicyError(f'{label}: {flag} takes no value')
        seen.add(flag)
    if AUTO in seen and '--tool-call-parser' not in seen:
        raise CatalogPolicyError(f'{label}: {AUTO} requires --tool-call-parser NAME')


def _validate_flare(spec: dict[str, Any], label: str) -> None:
    recipe = spec['recipe']
    engine = recipe['engine']
    if engine['core']['publisher_namespace'] == 'local-development':
        raise CatalogPolicyError(f'{label}: Flare catalog publication requires a non-development publisher')
    image = (engine['version'], spec['source']['image_repository'], recipe['image_digest'])
    if image not in FLARE_CATALOG_IMAGES:
        raise CatalogPolicyError(
            f'{label}: unreviewed Flare version, image repository or digest for catalog publication')


def validate_catalog_spec(spec: dict[str, Any], *, label: str) -> None:
    """Apply the selected engine's policy after serving spec verification."""
    recipe = spec['recipe']
    if 'engine' in recipe:
        # The closed Flare schema already checks the engine, package and
        # geometry. Its deployment owns parser settings.
        engine = recipe['engine']['name']
        if engine != 'flare':
            raise CatalogPolicyError(f'{label}: unsupported catalog engine')
    else:
        engine = 'vllm'
        _validate_vllm(recipe['engine_args'], label)
    if not CATALOG_SUPPORTED[engine]:
        raise CatalogPolicyError(
            f'{label}: Flare catalog publication is unavailable until operator support is complete')
    if engine == 'flare':
        _validate_flare(spec, label)
