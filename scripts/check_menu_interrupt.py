#!/usr/bin/env python3
"""Keep menu interrupt handling in one helper, and keep command status visible.

Ctrl-C is exit 130. Menus must re-raise that status through keep_interrupt
instead of copy-pasting `[ "$?" != 130 ]`. A command that can fail or be
interrupted must be captured before its output is parsed: process substitution
hides the command status, so a partial menu can open the next step.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]

SHELL_GLOBS = ('scripts/*.sh', 'cluster/*.sh')
SIMPLE_130 = re.compile(
    r'''(?:\[\[?\s*(?:"\$\?"|\$\?|"\$[A-Za-z_][A-Za-z0-9_]*"|\$[A-Za-z_][A-Za-z0-9_]*)\s*(?:!=|-ne|-eq|=)\s*130)'''
)
PROCESS_MENU_READ = re.compile(
    r'<\s*<\(\s*(?:view|catalog|catalog_menu|serve_plan)\b'
)
KEEP_INTERRUPT_DEF = re.compile(r'^keep_interrupt\(\)', re.M)
KEEP_INTERRUPT_CALL = re.compile(r'\bkeep_interrupt\b')
SOURCE_INTERRUPT = re.compile(r'(?:^|\s)(?:source|\.)\s+.*interrupt\.sh')
SOURCE_LIB = re.compile(r'(?:^|\s)(?:source|\.)\s+.*(?:^|/)lib\.sh(?:["\s]|$)')
SCRIPT_CD = re.compile(r'^cd\s')
BASH_SOURCE_INTERRUPT = re.compile(
    r'(?:^|\s)(?:source|\.)\s+.*BASH_SOURCE.*interrupt\.sh')
REPO_INTERRUPT = re.compile(
    r'(?:^|\s)(?:source|\.)\s+"\$(?:REPO_DIR|STACK_ROOT|ROOT)/scripts/interrupt\.sh"'
)
UI_DIRNAME = re.compile(r'\bdirname\b')


class MenuInterruptError(ValueError):
    pass


def shell_files(root: Path) -> list[Path]:
    files = []
    for pattern in SHELL_GLOBS:
        files.extend(sorted(root.glob(pattern)))
    return files


def check_file(path: Path, relative: str) -> None:
    text = path.read_text()
    directory_changed = False
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith('#'):
            continue
        if relative == 'scripts/interrupt.sh':
            continue
        if relative == 'scripts/ui.sh' and UI_DIRNAME.search(line):
            raise MenuInterruptError(
                f'{relative}:{number}: locate interrupt.sh with bash parameter '
                f'expansion; tests source ui.sh with PATH containing only bash '
                f'and uname, so dirname is unavailable')
        if REPO_INTERRUPT.search(line):
            raise MenuInterruptError(
                f'{relative}:{number}: source interrupt.sh from this script\'s '
                f'directory; tests run checkout scripts with a fixture REPO_DIR')
        if BASH_SOURCE_INTERRUPT.search(line) and directory_changed:
            raise MenuInterruptError(
                f'{relative}:{number}: resolve interrupt.sh before changing '
                f'directory or sourcing lib.sh; a later relative BASH_SOURCE '
                f'path can miss the helper')
        if PROCESS_MENU_READ.search(line):
            raise MenuInterruptError(
                f'{relative}:{number}: read menu command output into a variable '
                f'and check its status with keep_interrupt; process substitution '
                f'hides a failed or interrupted command')
        if '90' in line and '130' in line:
            continue
        if SIMPLE_130.search(line):
            raise MenuInterruptError(
                f'{relative}:{number}: use keep_interrupt instead of testing '
                f'exit status against 130; keep_interrupt preserves Ctrl-C '
                f'without a copy-pasted status check')
        if SCRIPT_CD.search(stripped) or SOURCE_LIB.search(line):
            directory_changed = True
    if relative != 'scripts/interrupt.sh' and KEEP_INTERRUPT_CALL.search(text):
        sourced = False
        for line in text.splitlines():
            if line.lstrip().startswith('#'):
                continue
            if SOURCE_INTERRUPT.search(line):
                sourced = True
                break
        if not sourced:
            raise MenuInterruptError(
                f'{relative}: source scripts/interrupt.sh before calling '
                f'keep_interrupt; menu doubles replace ui.sh and lib.sh')


def check(root: Path) -> None:
    helper = root / 'scripts/interrupt.sh'
    if not helper.is_file() or not KEEP_INTERRUPT_DEF.search(helper.read_text()):
        raise MenuInterruptError(
            'scripts/interrupt.sh must define keep_interrupt; menus re-raise '
            'Ctrl-C through that helper')
    for path in shell_files(root):
        check_file(path, str(path.relative_to(root)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', default=ROOT)
    args = parser.parse_args()
    try:
        check(Path(args.repo_root).absolute())
    except (MenuInterruptError, OSError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    print('Menu interrupt checks passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
