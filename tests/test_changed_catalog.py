"""The clean break applies to changed Git blobs, without rewriting history."""
import importlib.util
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.util.spec_from_file_location('changed_catalog', ROOT/'scripts/check-new-specs.py')
checker = importlib.util.module_from_spec(loader)
loader.loader.exec_module(checker)
sys.path.insert(0, str(ROOT))
from release_spec import serving
from release_spec.catalog_policy import CatalogPolicyError
from release_spec.speculative_modes import POLICY_PATH
from tests.support.speculative_modes import on_spec, policy

check_catalog = runpy.run_path(str(ROOT / 'scripts/check-catalog.py'))['check_catalog']

EXAMPLE_ARGS = ['--enable-auto-tool-choice', '--tool-call-parser', 'example_tools',
                 '--reasoning-parser', 'example_reasoning']


def with_engine_args(spec, engine_args):
    spec = json.loads(json.dumps(spec))
    spec['recipe']['engine_args'] = engine_args
    spec['spec_id'] = serving.spec_id(spec['recipe'])
    return spec


class ChangedCatalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.root/'releases').mkdir()
        historical=json.loads((ROOT/'release_spec/tests/fixtures/golden_measured.json').read_text())
        self.old = self.root/'releases'/(historical['spec_id']+'.json')
        self.old.write_text(json.dumps(historical))
        self.git('add', '.')
        self.git('commit', '-qm', 'Historical fixture')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.fixture = json.loads((ROOT/'tests/fixtures/contracts/spec.json').read_text())
        self.spec = with_engine_args(self.fixture, self.fixture['recipe']['engine_args']+EXAMPLE_ARGS)
        self.path = self.root/'releases'/(self.spec['spec_id']+'.json')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], text=True)

    def stage_current(self):
        self.path.write_text(json.dumps(self.spec))
        self.git('add', '.')

    def test_unchanged_history_is_ignored_and_index_is_authoritative(self):
        self.stage_current()
        self.path.write_text('broken worktree copy')
        self.assertEqual(checker.check(self.root, staged=True), 1)

    def test_selected_head_is_authoritative_not_worktree(self):
        self.stage_current()
        self.git('commit', '-qm', 'Current recipe')
        head = self.git('rev-parse', 'HEAD').strip()
        self.path.unlink()
        self.assertEqual(checker.check(self.root, base=self.base, head=head), 1)

    def test_policy_only_change_with_duplicate_keys_fails_in_each_view(self):
        path = self.root / POLICY_PATH
        path.parent.mkdir()
        path.write_text('{"pairs":[],"pairs":[]}')
        with self.assertRaisesRegex(ValueError, 'duplicate JSON'):
            check_catalog(self.root)
        self.git('add', 'policy')
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'duplicate JSON'):
            checker.check(self.root, staged=True)
        self.git('commit', '-qm', 'Duplicate policy field')
        with self.assertRaisesRegex(ValueError, 'duplicate JSON'):
            checker.check(self.root, base=self.base, merge_base=True)

    def assert_policy_rejected_in_git(self, message):
        self.git('add', 'policy')
        with self.assertRaisesRegex(ValueError, message):
            checker.check(self.root, staged=True)
        self.git('commit', '-qm', 'Invalid policy')
        with self.assertRaisesRegex(ValueError, message):
            checker.check(self.root, base='HEAD^')

    def test_policy_directory_must_not_be_a_symlink(self):
        (self.root / 'policy').symlink_to('releases')
        with self.assertRaisesRegex(ValueError, 'must be a directory'):
            check_catalog(self.root)
        self.assert_policy_rejected_in_git('must be a directory')

    def test_policy_file_must_not_be_a_symlink(self):
        path = self.root / POLICY_PATH
        path.parent.mkdir()
        path.symlink_to('../other.json')
        with self.assertRaisesRegex(ValueError, 'must be a regular file'):
            check_catalog(self.root)
        self.assert_policy_rejected_in_git('must be a regular file')

    def test_policy_file_must_not_be_a_directory(self):
        path = self.root / POLICY_PATH
        path.mkdir(parents=True)
        (path / 'file').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'must be a regular file'):
            check_catalog(self.root)
        self.assert_policy_rejected_in_git('must be a regular file')

    def write_reviewed_pair(self):
        selected = on_spec()
        spec = self.root / 'releases' / (selected['spec_id'] + '.json')
        spec.write_text(json.dumps(selected))
        path = self.root / POLICY_PATH
        path.parent.mkdir()
        path.write_text(json.dumps(policy(selected)))
        return spec, path

    def stage_review(self):
        spec, path = self.write_reviewed_pair()
        self.git('add', 'releases')
        self.git('commit', '-qm', 'Default catalog selection')
        self.git('add', 'policy')
        return spec, path

    def test_review_uses_unchanged_selection_in_the_target_view(self):
        spec, path = self.stage_review()
        self.assertTrue(check_catalog(self.root)['verified'])
        spec.write_text('invalid worktree spec')
        path.write_text('invalid worktree policy')
        self.assertEqual(checker.check(self.root, staged=True), 0)
        self.git('commit', '-qm', 'Review speculative modes')
        head = self.git('rev-parse', 'HEAD').strip()
        self.git('add', '.')
        self.assertEqual(checker.check(self.root, base='HEAD^', head=head), 0)

    def test_untracked_spec_cannot_satisfy_a_policy_only_change(self):
        self.write_reviewed_pair()
        self.assertTrue(check_catalog(self.root)['verified'])
        self.assert_policy_rejected_in_git('missing from the catalog')

    def test_duplicate_review_fails_in_each_view(self):
        _, path = self.stage_review()
        document = json.loads(path.read_text())
        document['pairs'] *= 2
        path.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            check_catalog(self.root)
        self.assert_policy_rejected_in_git('duplicate')

    def test_review_with_wrong_effective_id_fails_in_each_view(self):
        _, path = self.stage_review()
        document = json.loads(path.read_text())
        pair = document['pairs'][0]
        pair['off']['spec_id'] = pair['on']['spec_id']
        path.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, 'effective spec ID'):
            check_catalog(self.root)
        self.assert_policy_rejected_in_git('effective spec ID')

    def test_recorded_removal_requires_revoking_the_review(self):
        spec, path = self.stage_review()
        self.git('commit', '-qm', 'Review speculative modes')
        base = self.git('rev-parse', 'HEAD').strip()
        spec.unlink()
        self.write_ledger({**self.removal(), 'spec_id': spec.stem})
        self.git('add', '-A')
        with self.assertRaisesRegex(ValueError, 'recorded as removed'):
            checker.check(self.root, staged=True)
        self.git('commit', '-qm', 'Remove selection with review still present')
        with self.assertRaisesRegex(ValueError, 'recorded as removed'):
            checker.check(self.root, base=base)
        path.unlink()
        self.git('add', '-A')
        self.assertEqual(checker.check(self.root, staged=True), 0)
        self.git('commit', '-qm', 'Also revoke review')
        self.assertEqual(checker.check(self.root, base=base), 0)

    def test_new_historical_spec_is_rejected(self):
        self.git('rm', '-q', str(self.old))
        self.git('commit', '-qm', 'Empty catalog fixture')
        self.git('checkout', self.base, '--', str(self.old))
        with self.assertRaisesRegex(ValueError, 'unsupported spec'):
            checker.check(self.root, staged=True)

    def test_changed_history_is_rejected(self):
        self.old.write_text(self.old.read_text() + '\n')
        self.git('add', '.')
        with self.assertRaisesRegex(ValueError, 'unsupported spec'):
            checker.check(self.root, staged=True)

    def assert_removal_rejected(self, base):
        self.git('add','-A')
        with self.assertRaisesRegex(ValueError,'deletion or renaming'):
            checker.check(self.root,staged=True)
        self.git('commit','-qm','Removal fixture')
        with self.assertRaisesRegex(ValueError,'deletion or renaming'):
            checker.check(self.root,base=base)

    def test_historical_deletion_is_rejected_in_index_and_commit(self):
        self.old.unlink()
        self.assert_removal_rejected(self.base)

    def test_current_deletion_is_also_rejected(self):
        self.stage_current();self.git('commit','-qm','Current fixture')
        base=self.git('rev-parse','HEAD').strip()
        self.path.unlink()
        self.assert_removal_rejected(base)

    def test_renaming_history_outside_catalog_cannot_hide_removal(self):
        self.old.rename(self.root/'historical.json')
        self.assert_removal_rejected(self.base)

    def test_readme_removal_is_not_a_catalog_record_removal(self):
        path=self.root/'releases/README.md';path.write_text('Catalog documentation\n')
        self.git('add','.');self.git('commit','-qm','Documentation fixture')
        base=self.git('rev-parse','HEAD').strip()
        path.unlink();self.git('add','-A')
        self.assertEqual(checker.check(self.root,staged=True),0)
        self.git('commit','-qm','Remove documentation fixture')
        self.assertEqual(checker.check(self.root,base=base),0)

    def test_wrong_filename_and_symlink_are_rejected(self):
        self.stage_current()
        self.git('mv', str(self.path), str(self.old.with_name('e'*64+'.json')))
        with self.assertRaisesRegex(ValueError, 'filename'):
            checker.check(self.root, staged=True)
        self.old.with_name('e'*64+'.json').unlink()
        self.path.symlink_to(self.old.name)
        self.git('add', '.')
        with self.assertRaisesRegex(ValueError, 'regular file'):
            checker.check(self.root, staged=True)

    def test_pr_ignores_base_only_additions_but_rejects_topic_deletions(self):
        self.git('checkout','-qb','advanced-base')
        self.stage_current();self.git('commit','-qm','Base-only catalog addition')
        base=self.git('rev-parse','HEAD').strip()
        self.git('checkout','-qb','topic',self.base)
        (self.root/'topic.txt').write_text('Unrelated topic change\n')
        self.git('add','.');self.git('commit','-qm','Topic change')
        self.assertEqual(checker.check(self.root,base=base,merge_base=True),0)
        # Pushes compare actual before/after trees, including rewritten history.
        with self.assertRaisesRegex(ValueError,'deletion or renaming'):
            checker.check(self.root,base=base)
        self.old.unlink();self.git('add','-A');self.git('commit','-qm','Topic deletion')
        with self.assertRaisesRegex(ValueError,'deletion or renaming'):
            checker.check(self.root,base=base,merge_base=True)

    def test_auto_tool_choice_without_tool_parser_is_rejected(self):
        args = self.spec['recipe']['engine_args']
        index = args.index('--tool-call-parser')
        spec = with_engine_args(self.spec, args[:index]+args[index+2:])
        path = self.root/'releases'/(spec['spec_id']+'.json')
        path.write_text(json.dumps(spec));self.git('add','.')
        message = f"releases/{spec['spec_id']}.json: --enable-auto-tool-choice requires --tool-call-parser NAME$"
        with self.assertRaisesRegex(CatalogPolicyError, message):
            checker.check(self.root, staged=True)
        self.git('commit','-qm','Incomplete automatic tool choice')
        with self.assertRaisesRegex(CatalogPolicyError, message):
            checker.check(self.root, base=self.base)
        with self.assertRaisesRegex(CatalogPolicyError, message):
            checker.check(self.root, base=self.base, merge_base=True)

    def test_policy_failure_exits_like_other_catalog_change_errors(self):
        spec = self.incomplete_spec()
        (self.root/'releases'/(spec['spec_id']+'.json')).write_text(json.dumps(spec))
        self.git('add','.')
        result = subprocess.run([sys.executable, str(ROOT/'scripts/check-new-specs.py'),
                                 '--repo-root', str(self.root), '--staged'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        # The message leads; the tool name is only for PULSAR_VERBOSE=1.
        self.assertIn('error: releases/', result.stderr)
        self.assertIn('--enable-auto-tool-choice requires --tool-call-parser NAME', result.stderr)

    def test_modified_compliant_spec_is_checked_and_accepted(self):
        self.stage_current();self.git('commit','-qm','Current recipe')
        base = self.git('rev-parse','HEAD').strip()
        self.spec['state'] = 'measured'
        self.stage_current()
        self.assertEqual(checker.check(self.root, staged=True), 1)
        self.git('commit','-qm','Promote recipe')
        self.assertEqual(checker.check(self.root, base=base), 1)

    def incomplete_spec(self):
        return with_engine_args(self.fixture, self.fixture['recipe']['engine_args']+['--enable-auto-tool-choice'])

    def test_deleted_noncompliant_spec_is_not_policy_checked(self):
        spec = self.incomplete_spec()
        legacy = self.root/'releases'/(spec['spec_id']+'.json')
        legacy.write_text(json.dumps(spec))
        self.git('add','.');self.git('commit','-qm','Incomplete automatic tool choice')
        base = self.git('rev-parse','HEAD').strip()
        legacy.unlink()
        self.write_ledger({'spec_id':spec['spec_id'],'removed_at':'2026-10-10','reason':'Superseded'})
        self.git('add','-A')
        self.assertEqual(checker.check(self.root, staged=True), 0)
        self.git('commit','-qm','Remove incomplete recipe')
        self.assertEqual(checker.check(self.root, base=base), 0)

    def write_ledger(self, *entries):
        ledger={'schema_version':1,'kind':'pulsar-catalog-removals','removals':list(entries)}
        (self.root/'catalog-removals.json').write_text(json.dumps(ledger))

    def removal(self, reason='Superseded by a faster recipe'):
        return {'spec_id':self.old.stem,'removed_at':'2026-09-26','reason':reason}

    def commit_evidence(self):
        evidence=self.root/'results/baseline-v2'/self.old.stem/'run-001'
        evidence.mkdir(parents=True);(evidence/'run.json').write_text('{}')
        self.git('add','.');self.git('commit','-qm','Evidence fixture')
        return self.git('rev-parse','HEAD').strip(),self.root/'results/baseline-v2'/self.old.stem

    def test_recorded_removal_with_its_evidence_is_accepted(self):
        base,evidence=self.commit_evidence()
        self.old.unlink();shutil.rmtree(evidence);self.write_ledger(self.removal())
        self.git('add','-A')
        self.assertEqual(checker.check(self.root,staged=True),0)
        self.git('commit','-qm','Remove recorded spec')
        self.assertEqual(checker.check(self.root,base=base),0)
        self.assertEqual(checker.check(self.root,base=base,merge_base=True),0)

    def test_recorded_removal_must_remove_evidence(self):
        base,_=self.commit_evidence()
        self.old.unlink();self.write_ledger(self.removal())
        self.git('add','-A')
        with self.assertRaisesRegex(ValueError,'still has results/ evidence'):
            checker.check(self.root,staged=True)
        self.git('commit','-qm','Remove spec but keep evidence')
        with self.assertRaisesRegex(ValueError,'still has results/ evidence'):
            checker.check(self.root,base=base)

    def test_ledger_for_another_spec_does_not_permit_removal(self):
        self.old.unlink()
        self.write_ledger({**self.removal(),'spec_id':'e'*64})
        self.assert_removal_rejected(self.base)

    def test_removal_entries_are_append_only(self):
        self.old.unlink();self.write_ledger(self.removal())
        self.git('add','-A');self.git('commit','-qm','Remove recorded spec')
        base=self.git('rev-parse','HEAD').strip()
        self.write_ledger(self.removal('Rewritten reason'));self.git('add','-A')
        with self.assertRaisesRegex(ValueError,'append-only'):
            checker.check(self.root,staged=True)
        (self.root/'catalog-removals.json').unlink();self.git('add','-A')
        with self.assertRaisesRegex(ValueError,'append-only'):
            checker.check(self.root,staged=True)
        self.git('commit','-qm','Drop ledger')
        with self.assertRaisesRegex(ValueError,'append-only'):
            checker.check(self.root,base=base)

    def test_malformed_ledger_is_rejected(self):
        self.old.unlink()
        for entry,message in (({**self.removal(),'removed_at':'2026-02-30'},'calendar date'),
                              ({**self.removal(),'reason':' '},'reason'),
                              ({**self.removal(),'extra':True},'exactly')):
            with self.subTest(message=message):
                self.write_ledger(entry);self.git('add','-A')
                with self.assertRaisesRegex(ValueError,message):
                    checker.check(self.root,staged=True)
        self.write_ledger(self.removal(),self.removal());self.git('add','-A')
        with self.assertRaisesRegex(ValueError,'more than once'):
            checker.check(self.root,staged=True)


if __name__ == '__main__':
    unittest.main()
