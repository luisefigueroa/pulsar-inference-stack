"""Hash ownership checks catch the redundant full hashes removed in #256-#261."""
import ast
import importlib.util
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.util.spec_from_file_location(
    'check_hash_ownership', ROOT / 'scripts/check_hash_ownership.py')
checker = importlib.util.module_from_spec(loader)
loader.loader.exec_module(checker)


OWNED = (
    'model_library/local.py',
    'model_library/migration.py',
    'model_library/migration_views.py',
    'model_library/acquisition.py',
    'model_library/node.py',
    'scripts/model-library-recovery.sh',
    'scripts/model-library-retention.sh',
    'scripts/model-library-preparation.sh',
    'scripts/model-transfer.sh',
)


class HashOwnership(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for relative in OWNED:
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / relative, destination)

    def rewrite(self, relative, old, new):
        path = self.root / relative
        text = path.read_text()
        self.assertIn(old, text, relative)
        path.write_text(text.replace(old, new, 1))

    def test_current_tree_leaves_full_hashing_to_the_owning_step(self):
        checker.check(ROOT)

    def test_restore_that_audits_the_archive_in_full_is_refused(self):
        # #259: restore hashed the whole archive, then read it again to copy it.
        self.rewrite(
            'model_library/local.py',
            '    inspect_archive(root, manifest)\n',
            '    verify_archive(root, manifest)\n')
        with self.assertRaisesRegex(checker.HashOwnershipError, 'inspect_archive'):
            checker.check(self.root)

    def test_restore_script_that_runs_archive_verify_is_refused(self):
        self.rewrite(
            'scripts/model-library-recovery.sh',
            'model_node_request archive-inspect archive_root "$PULSAR_COLD_ROOT"',
            'model_node_request archive-verify archive_root "$PULSAR_COLD_ROOT"')
        with self.assertRaisesRegex(checker.HashOwnershipError, 'archive-inspect'):
            checker.check(self.root)

    def test_transfer_without_publication_owner_is_refused(self):
        # #261: a copy to another node hashed the source, the received copy,
        # then the staged copy again at publication.
        self.rewrite(
            'scripts/model-library-retention.sh',
            '"$MANIFEST_JSON" inventory publication',
            '"$MANIFEST_JSON"')
        with self.assertRaisesRegex(checker.HashOwnershipError, 'inventory publication'):
            checker.check(self.root)

    def test_staging_hashed_before_publication_is_refused(self):
        # Same class as #256: a full hash of the staged copy, then finish_staging
        # hashes it again before accepting it.
        self.rewrite(
            'model_library/migration_views.py',
            '                # finish_staging hashes the staged copy in full before publication.\n',
            '                verify_tree(payload(stage, manifest), manifest, full=True)\n')
        with self.assertRaisesRegex(checker.HashOwnershipError, 'finish_staging'):
            checker.check(self.root)

    def test_publication_owner_guard_cannot_be_dropped(self):
        self.rewrite(
            'scripts/model-transfer.sh',
            'a source checked by inventory requires publication to hash the destination',
            'destination owner accepted')
        with self.assertRaisesRegex(checker.HashOwnershipError, 'publication owner'):
            checker.check(self.root)

    def test_restore_function_still_parses(self):
        tree = ast.parse((ROOT / 'model_library/local.py').read_text())
        names = [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]
        self.assertIn('restore', names)
        self.assertIn('inspect_archive', names)
