#!/usr/bin/env python3
"""Keep full model-file hashing with the step that owns it.

Publication (finish_staging) hashes a staged copy in full before accepting it.
Restore inspects the archive's file set and sizes; the copy and publication
hash the bytes. Move, restore and archive copies to another node check the
source by inventory and leave the destination hash to publication.

A redundant full hash of the same bytes is refused here so it cannot return
as a silent extra pass over a large archive.
"""
from __future__ import annotations

import argparse
import ast
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]

TRANSFER_CALL = re.compile(r'(?<![\w-])model_transfer\s+')
BEGIN_STAGING = 'begin_staging'
FINISH_STAGING = 'finish_staging'
VERIFY_TREE = 'verify_tree'


class HashOwnershipError(ValueError):
    pass


def read(root: Path, relative: str) -> str:
    path = root / relative
    if not path.is_file():
        raise HashOwnershipError(f'{relative} is missing; hash ownership cannot be checked')
    return path.read_text()


def function_source(tree: ast.AST, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise HashOwnershipError(f'{name}() is missing')


def call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return None


def called_names(node: ast.AST) -> list[str]:
    return [name for child in ast.walk(node) if (name := call_name(child))]


def check_restore_python(root: Path) -> None:
    source = read(root, 'model_library/local.py')
    tree = ast.parse(source, filename='model_library/local.py')
    restore = function_source(tree, 'restore')
    names = called_names(restore)
    if 'inspect_archive' not in names:
        raise HashOwnershipError(
            'restore() must inspect the archive with inspect_archive(); '
            'the copy and publication own the full hash')
    if 'verify_archive' in names:
        raise HashOwnershipError(
            'restore() must not call verify_archive(); that full audit belongs '
            'to ./pulsar model archive verify, not to restoration')


def full_verify(node: ast.Call) -> bool:
    for keyword in node.keywords:
        if keyword.arg == 'full' and isinstance(keyword.value, ast.Constant) and keyword.value.value is False:
            return False
    return True


class StagingHashVisitor(ast.NodeVisitor):
    """Follow calls in source order and flag a full hash of an unpublished stage."""

    def __init__(self) -> None:
        self.saw_begin = False
        self.violation = False

    def visit_Call(self, node: ast.Call) -> None:
        name = call_name(node)
        if name == BEGIN_STAGING:
            self.saw_begin = True
        elif name == VERIFY_TREE and self.saw_begin and full_verify(node):
            self.violation = True
        elif name == FINISH_STAGING:
            self.saw_begin = False
        self.generic_visit(node)


def staging_verify_before_publish(function: ast.AST) -> bool:
    """True when this function fully hashes a staging tree finish_staging will hash."""
    visitor = StagingHashVisitor()
    visitor.visit(function)
    return visitor.violation


def check_publication_owns_staging(root: Path) -> None:
    for relative in ('model_library/local.py', 'model_library/migration.py',
                     'model_library/migration_views.py', 'model_library/acquisition.py',
                     'model_library/node.py'):
        source = read(root, relative)
        tree = ast.parse(source, filename=relative)
        functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]
        if not functions and staging_verify_before_publish(tree):
            functions = [tree]
        for node in functions:
            if staging_verify_before_publish(node):
                raise HashOwnershipError(
                    f'{relative}:{node.lineno}: {node.name}() hashes a staging tree '
                    f'before finish_staging(); leave the full hash to publication')


def shell_function(source: str, name: str) -> str:
    match = re.search(rf'^{re.escape(name)}\(\) \{{', source, re.M)
    if not match:
        raise HashOwnershipError(f'{name}() is missing')
    start = match.end()
    depth = 1
    index = start
    while index < len(source) and depth:
        if source[index] == '{':
            depth += 1
        elif source[index] == '}':
            depth -= 1
        index += 1
    return source[start:index - 1]


def check_restore_shell(root: Path) -> None:
    source = read(root, 'scripts/model-library-recovery.sh')
    body = shell_function(source, 'restore_model')
    if 'archive-inspect' not in body:
        raise HashOwnershipError(
            'restore_model() must run archive-inspect before copying; '
            'archive-verify is the explicit full audit')
    # The operator hint may name archive verify; the restore itself must not run it.
    ran = re.sub(r'Next: \./pulsar model archive verify[^\n]*', '', body)
    ran = re.sub(r'\$damaged', '', ran)
    if re.search(r'(?<![\w-])archive-verify\b', ran) or re.search(r'(?<![\w-])archive_verify\b', ran):
        raise HashOwnershipError(
            'restore_model() must not run archive-verify; inspect the archive, '
            'then let the copy and publication hash the bytes')
    if 'model_transfer' in body and 'inventory publication' not in body:
        raise HashOwnershipError(
            'restore_model() must pass inventory publication to model_transfer; '
            'publication hashes the received home')


def transfer_calls(source: str) -> list[str]:
    calls = []
    for match in TRANSFER_CALL.finditer(source):
        line = source[match.start():].splitlines()[0]
        if line.lstrip().startswith('#'):
            continue
        calls.append(line)
    return calls


def check_transfer_owners(root: Path) -> None:
    transfer = read(root, 'scripts/model-transfer.sh')
    if 'a source checked by inventory requires publication to hash the destination' not in transfer:
        raise HashOwnershipError(
            'model_transfer_check_owners() must refuse inventory without a publication owner')
    expected = {
        'scripts/model-library-recovery.sh': 'inventory publication',
        'scripts/model-library-retention.sh': 'inventory publication',
        'scripts/model-library-preparation.sh': 'preparation',
    }
    for relative, owner in expected.items():
        source = read(root, relative)
        calls = [call for call in transfer_calls(source) if 'model_transfer_' not in call.split()[0]]
        production = [call for call in calls if not call.strip().startswith('#')]
        if not production:
            raise HashOwnershipError(f'{relative} has no model_transfer call to check')
        for call in production:
            if owner not in call:
                raise HashOwnershipError(
                    f'{relative}: {call.strip()} must pass {owner}; '
                    f'publication owns the destination hash for this copy')


def check(root: Path) -> None:
    check_restore_python(root)
    check_restore_shell(root)
    check_publication_owns_staging(root)
    check_transfer_owners(root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', default=ROOT)
    args = parser.parse_args()
    try:
        check(Path(args.repo_root).absolute())
    except (HashOwnershipError, SyntaxError, OSError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    print('Hash ownership checks passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
