"""Menu interrupt checks catch process-substitution reads and copy-pasted 130 tests."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.util.spec_from_file_location(
    'check_menu_interrupt', ROOT / 'scripts/check_menu_interrupt.py')
checker = importlib.util.module_from_spec(loader)
loader.loader.exec_module(checker)


class MenuInterrupt(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for relative in ('scripts', 'cluster'):
            shutil.copytree(ROOT / relative, self.root / relative,
                            ignore=shutil.ignore_patterns('__pycache__'))

    def test_current_tree_uses_keep_interrupt_and_captured_menu_reads(self):
        checker.check(ROOT)

    def test_keep_interrupt_preserves_only_ctrl_c(self):
        script = r'''
set -uo pipefail
. "$1"
keep_interrupt 0 && printf 'ok0\n'
keep_interrupt 1 && printf 'ok1\n'
keep_interrupt 130 || printf 'int\n'
false || { keep_interrupt && printf 'from_false\n'; }
bash -c 'exit 130' || { keep_interrupt || printf 'from_130\n'; }
'''
        result = subprocess.run(
            ['bash', '-c', script, 'bash', str(ROOT / 'scripts/interrupt.sh')],
            text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.splitlines(),
                         ['ok0', 'ok1', 'int', 'from_false', 'from_130'])

    def test_process_substitution_menu_read_is_refused(self):
        # #226: service choices were read through process substitution, so a
        # command that printed options and then failed still opened the next step.
        path = self.root / 'scripts/services-menu.sh'
        path.write_text(path.read_text() + '\nmapfile -t COMMAND < <(view command --conf "$conf" --action check)\n')
        with self.assertRaisesRegex(checker.MenuInterruptError, 'process substitution'):
            checker.check(self.root)

    def test_copy_pasted_exit_status_check_is_refused(self):
        path = self.root / 'scripts/serve-menu.sh'
        path.write_text(path.read_text() + '\n[ "$?" != 130 ] || return 130\n')
        with self.assertRaisesRegex(checker.MenuInterruptError, 'keep_interrupt'):
            checker.check(self.root)

    def test_keep_interrupt_without_sourcing_the_helper_is_refused(self):
        path = self.root / 'scripts/serve-menu.sh'
        path.write_text(path.read_text().replace(
            '. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"\n', ''))
        with self.assertRaisesRegex(checker.MenuInterruptError, 'source scripts/interrupt.sh'):
            checker.check(self.root)

    def test_sourcing_interrupt_from_repo_dir_is_refused(self):
        path = self.root / 'scripts/stop-reviewed.sh'
        path.write_text(path.read_text().replace(
            '. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"',
            '. "$REPO_DIR/scripts/interrupt.sh"'))
        with self.assertRaisesRegex(checker.MenuInterruptError, 'fixture REPO_DIR'):
            checker.check(self.root)

    def test_historical_menu_scripts_fail_the_check(self):
        for relative in ('scripts/services-menu.sh', 'scripts/models-menu.sh',
                         'scripts/model-storage.sh'):
            with self.subTest(relative=relative):
                historical = subprocess.check_output(
                    ['git', '-C', str(ROOT), 'show', f'9d9a1d4^:{relative}'], text=True)
                (self.root / relative).write_text(historical)
                with self.assertRaisesRegex(checker.MenuInterruptError,
                                            'process substitution|keep_interrupt'):
                    checker.check(self.root)
                shutil.copy(ROOT / relative, self.root / relative)
