"""Exercise the same frozen input through all four admission paths."""
import copy
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_flare_plan import inputs
from release_spec import catalog_policy, flare, serving
from release_spec.contribution import verify_contribution
from release_spec.package import verify_package

check_catalog = runpy.run_path(str(ROOT / 'scripts/check-catalog.py'))['check_catalog']
check_changes = runpy.run_path(str(ROOT / 'scripts/check-new-specs.py'))['check']
AUTO = '--enable-auto-tool-choice'
TOOL = ['--tool-call-parser', 'example_tools']
REASON = ['--reasoning-parser', 'example_reasoning']


def vllm(args, version=2):
    spec = serving.load_spec(ROOT / 'tests/fixtures/contracts/spec.json')
    if version == 3:
        spec['schema_version'] = 3
        spec['recipe']['required_snapshots'] = {}
    spec['recipe']['engine_args'].extend(args)
    spec['recipe'] = serving.canonical_recipe(spec['recipe'])
    spec['spec_id'] = serving.spec_id(spec['recipe'])
    return spec


class CatalogPolicy(unittest.TestCase):
    def check_paths(self, spec, error=None):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / 'package'
            name = f"releases/{spec['spec_id']}.json"
            raw = json.dumps(spec).encode()
            for directory in (root, package):
                (directory / 'releases').mkdir(parents=True)
                (directory / name).write_bytes(raw)
            manifest = {'schema_version': 2, 'kind': 'pulsar-contribution-package',
                        'spec_id': spec['spec_id'], 'files': {name: hashlib.sha256(raw).hexdigest()}}
            (package / 'package.json').write_text(json.dumps(manifest))
            subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
            subprocess.run(['git', 'add', 'releases'], cwd=root, check=True)
            checks = {
                'catalog': lambda: check_catalog(root)['spec_count'] == 1,
                'changes': lambda: check_changes(root, staged=True) == 1,
                'contribution': lambda: verify_contribution(root / name)['verified'],
                'package': lambda: verify_package(package) == manifest,
            }
            for path, check in checks.items():
                with self.subTest(path=path):
                    if error:
                        with self.assertRaisesRegex(ValueError, error):
                            check()
                    else:
                        self.assertTrue(check())
            self.assertEqual((root / name).read_bytes(), raw)
            self.assertEqual((package / name).read_bytes(), raw)

    def test_parsers_are_independent_and_optional(self):
        for version in (2, 3):
            for args in ([], TOOL, REASON, TOOL + REASON, [AUTO] + TOOL,
                         TOOL + REASON + [AUTO], [AUTO, '-q', 'awq'] + TOOL,
                         ['--enable_auto_tool_choice', '--tool_call-parser=example_tools'],
                         ['--disable-auto-tool-choice'], ['--no-enable-auto-tool-choice']):
                with self.subTest(version=version, args=args):
                    self.check_paths(vllm(args, version))

    def test_explicit_auto_requires_tool_parser(self):
        for args in ([AUTO], REASON + [AUTO], ['--enable_auto_tool_choice']):
            with self.subTest(args=args):
                self.check_paths(vllm(args), AUTO + ' requires --tool-call-parser NAME')

    def test_malformed_options_are_rejected(self):
        for args, reason in (
                (['--tool-call-parser'], 'nonempty parser name'),
                (['--reasoning-parser', '  '], 'nonempty parser name'),
                (['--tool_call_parser='], 'nonempty parser name'),
                (['--reasoning-parser', '-q', 'awq'], 'nonempty parser name'),
                (['--tool-call-parser', AUTO], 'nonempty parser name'),
                (TOOL + ['--tool_call_parser=other'], 'duplicate option'),
                (REASON + ['--reasoning_parser', 'other'], 'duplicate option'),
                ([AUTO, '--enable_auto_tool_choice'] + TOOL, 'duplicate option'),
                ([AUTO, '--disable_auto_tool_choice'] + TOOL, 'only one'),
                (['--no-enable-auto-tool-choice', AUTO] + TOOL, 'only one'),
                ([AUTO + '=true'] + TOOL, 'takes no value'),
                (['--enable_auto_tool_choice=false'] + TOOL, 'takes no value'),
                (['--disable-auto-tool-choice', 'true'], 'takes no value'),
                ([AUTO, 'false'] + TOOL, 'takes no value'),
                ([AUTO, '-1'] + TOOL, 'takes no value')):
            with self.subTest(args=args):
                self.check_paths(vllm(args), reason)

    def test_options_after_a_separator_cannot_satisfy_dependencies(self):
        for version in (2, 3):
            self.check_paths(vllm([AUTO, '--'] + TOOL, version), 'remove the standalone --')

    def test_canonical_validation_precedes_policy(self):
        for args, reason in ((['--tool-call-parser', ''], 'must not be empty'),
                             (['--reasoning-parser='], 'must not be empty'),
                             ([AUTO + '='], 'must not be empty'),
                             (TOOL + TOOL, 'duplicate engine flags')):
            with self.subTest(args=args):
                spec = vllm([])
                spec['recipe']['engine_args'].extend(args)
                self.check_paths(spec, reason)

    def test_flare_requires_catalog_support_but_no_vllm_flags(self):
        for version in flare.SUPPORTED_VERSIONS:
            with self.subTest(version=version):
                spec = flare.freeze(*inputs(sharded=True, version=version))
                self.assertNotIn('engine_args', spec['recipe'])
                image = (version, spec['source']['image_repository'], spec['recipe']['image_digest'])
                with patch.dict(catalog_policy.CATALOG_SUPPORTED, flare=False):
                    for images in (frozenset(), frozenset({image})):
                        with patch.object(catalog_policy, 'FLARE_CATALOG_IMAGES', images):
                            self.check_paths(spec, 'Flare catalog publication is unavailable')
                with patch.dict(catalog_policy.CATALOG_SUPPORTED, flare=True):
                    with patch.object(catalog_policy, 'FLARE_CATALOG_IMAGES', frozenset()):
                        self.check_paths(spec, 'unreviewed Flare')
                    with patch.object(catalog_policy, 'FLARE_CATALOG_IMAGES', frozenset({image})):
                        self.check_paths(spec)

    def test_published_flare_runtime_passes_all_four_paths_without_policy_overrides(self):
        draft, manifest, publisher, inspection = inputs(sharded=True, version='0.7.7')
        draft['source']['image_repository'] = 'ghcr.io/luisefigueroa/pulsar-flare'
        draft['recipe']['image_digest'] = (
            'sha256:fce380424023efcd302023fef581f6528be429ccde767609f6ac9cea06d97b6c')
        self.check_paths(flare.freeze(draft, manifest, publisher, inspection))

        draft['source']['image_repository'] = 'example/mirror'
        self.check_paths(flare.freeze(draft, manifest, publisher, inspection), 'unreviewed Flare')

    def test_flare_review_binds_the_whole_image_in_every_admission_path(self):
        spec = flare.freeze(*inputs(sharded=True, version='0.7.7'))
        digest = spec['recipe']['image_digest']
        source = spec['source']['image_repository']
        image = ('0.7.7', source, digest)
        other = 'sha256:' + 'a' * 64
        # Matching each part of a different approved record is insufficient.
        mismatch = {('0.7.4', source, digest), ('0.7.7', 'example/mirror', digest),
                    ('0.7.7', source, other)}
        with patch.dict(catalog_policy.CATALOG_SUPPORTED, flare=True):
            for images in (set(), *({item} for item in sorted(mismatch)), mismatch):
                with self.subTest(images=images), patch.object(
                        catalog_policy, 'FLARE_CATALOG_IMAGES', frozenset(images)):
                    self.check_paths(spec, 'unreviewed Flare')
            with patch.object(catalog_policy, 'FLARE_CATALOG_IMAGES', frozenset({image})):
                self.check_paths(spec)
                # A locator change preserves spec identity and still needs its own review.
                mirror = dict(spec, source={'image_repository': 'example/mirror'})
                self.assertEqual(serving.verify_spec(mirror)['spec_id'], spec['spec_id'])
                self.check_paths(mirror, 'unreviewed Flare')
                development = flare.freeze(*inputs(version='0.7.7'))
                self.check_paths(development, 'non-development publisher')
                broken = copy.deepcopy(spec)
                broken['recipe']['image_digest'] = other
                self.check_paths(broken, 'spec_id')
                self.check_paths(vllm([]))

    def test_mixed_unknown_and_forged_flare_recipes_fail_before_admission(self):
        original = flare.freeze(*inputs())
        for field, reason in (('engine_args', 'unknown fields'), ('name', 'recipe.engine.name'),
                              ('proxy_abi', 'recipe.package.proxy_abi'), ('envelope_sha256', 'spec_id')):
            with self.subTest(field=field):
                spec = copy.deepcopy(original)
                recipe = spec['recipe']
                if field == 'engine_args':
                    recipe[field] = TOOL
                elif field == 'name':
                    recipe['engine'][field] = 'unknown'
                elif field == 'proxy_abi':
                    recipe['package'][field] = 0
                else:
                    recipe['package'][field] = 'f' * 64
                self.check_paths(spec, reason)

    def test_integrity_checks_still_bind_the_recipe(self):
        spec = vllm([])
        spec['recipe']['model']['snapshot_manifest']['manifest_id'] = '0' * 64
        self.check_paths(spec, 'manifest_id')
        spec = vllm([])
        spec['recipe']['image_digest'] = 'sha256:' + 'c' * 64
        self.check_paths(spec, 'spec_id')
        spec = vllm(['--speculative_config.model', 'pulsar-snapshot:target'], version=3)
        spec['recipe']['required_snapshots']['draft'] = copy.deepcopy(spec['recipe']['model'])
        spec['recipe']['engine_args'][-1] = 'pulsar-snapshot:draft'
        spec['spec_id'] = serving.spec_id(spec['recipe'])
        self.check_paths(spec)
        spec['recipe']['required_snapshots']['draft']['model_commit'] = 'f' * 40
        self.check_paths(spec, 'manifest differs')


if __name__ == '__main__':
    unittest.main()
