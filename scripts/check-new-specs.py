#!/usr/bin/env python3
"""New or edited catalog files use the current spec; unchanged history is readable.

Each new or edited catalog spec must pass the shared engine policy in
release_spec.catalog_policy.

A catalog file may be deleted only for a spec recorded in catalog-removals.json
whose results/ evidence is removed in the same change. Check the complete
speculative mode policy against the same index or commit, even on a policy-only change.
"""
import argparse
from pathlib import Path
import re
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from release_spec import serving
from release_spec.catalog_policy import validate_catalog_spec
from release_spec.catalog_removals import LEDGER_PATH, check_append_only, parse_removals
from release_spec.immutable_io import parse_strict_json
from release_spec.speculative_modes import POLICY_PATH, validate_policy


def git(root,*args):
    result=subprocess.run(['git','-C',str(root),*args],capture_output=True)
    if result.returncode: raise ValueError('cannot inspect the catalog change range')
    return result.stdout


def commit(root,ref):
    value=git(root,'rev-parse','--verify','--end-of-options',ref+'^{commit}').decode().strip()
    if not re.fullmatch(r'[0-9a-f]{40,64}',value): raise ValueError('invalid Git commit')
    return value


def tree_blob(root,rev,path):
    """Read one regular file from a commit, or from the index when rev is None."""
    listing = (git(root, 'ls-files', '--stage', '-z', '--', path) if rev is None else
               git(root, 'ls-tree', '-z', rev, '--', path))
    if not listing:
        return None
    # ls-files also returns descendants for a directory, or several unmerged stages.
    info, name = listing.split(b'\t', 1)
    if rev is None:
        mode, object_id, stage = info.split()
        if stage != b'0':
            raise ValueError(f'{path} has an unresolved merge')
    else:
        mode, _, object_id = info.split()
    if name != path.encode() + b'\0' or mode not in (b'100644', b'100755'):
        raise ValueError(f'{path} must be a regular file')
    return git(root, 'cat-file', 'blob', object_id.decode())


def catalog_spec(root, rev, name):
    raw = tree_blob(root, rev, name)
    if raw is None:
        raise ValueError(f'{name} is missing from the catalog')
    spec = serving.verify_spec(parse_strict_json(raw, label=name))
    if Path(name).stem != spec['spec_id']:
        raise ValueError('catalog filename differs from spec identity')
    validate_catalog_spec(spec, label=name)
    return spec


def check_speculative_modes(root, rev, removals):
    # A symlink or file at policy/ would otherwise look like a missing policy.
    directory = str(Path(POLICY_PATH).parent)
    paths = (git(root, 'ls-files', '-z', '--', directory) if rev is None else
             git(root, 'ls-tree', '-r', '-z', '--name-only', rev, '--', directory))
    if directory.encode() in paths.split(b'\0'):
        raise ValueError(f'{directory} must be a directory')
    raw = tree_blob(root, rev, POLICY_PATH)
    if raw is None:
        return

    def load_selected(spec_id):
        if spec_id in removals:
            raise ValueError(f'{POLICY_PATH}: selection is recorded as removed in {LEDGER_PATH}')
        return catalog_spec(root, rev, f'releases/{spec_id}.json')

    validate_policy(parse_strict_json(raw, label=POLICY_PATH), load_selected)


def evidence_spec_ids(root,rev):
    names=git(root,'ls-files','-z','--','results/') if rev is None else git(root,'ls-tree','-r','-z','--name-only',rev,'--','results/')
    return {parts[2] for parts in (name.decode().split('/') for name in names.split(b'\0') if name) if len(parts)>3}


def check_removals(root,removed,*,base_rev,head_rev):
    before=parse_removals(None if base_rev is False else tree_blob(root,base_rev,LEDGER_PATH))
    after=parse_removals(tree_blob(root,head_rev,LEDGER_PATH))
    check_append_only(before,after)
    unrecorded=sorted(spec_id for spec_id in removed if spec_id not in after)
    if unrecorded:
        raise ValueError(f'catalog records must remain readable history; deletion or renaming is not allowed unless the spec is recorded in {LEDGER_PATH}')
    remaining=sorted(removed & evidence_spec_ids(root,head_rev))
    if remaining:
        raise ValueError(f'removed catalog spec still has results/ evidence: {", ".join(remaining)}')
    return after


def check(root,*,base=None,head='HEAD',staged=False,merge_base=False):
    root=Path(root).absolute()
    if staged:
        if merge_base: raise ValueError('--merge-base requires a commit range')
        changes=git(root,'diff','--cached','--name-status','--no-renames','-z','--','releases/').split(b'\0')[:-1]
    else:
        if base is None: raise ValueError('select --base or --staged')
        base_commit,head_commit=commit(root,base),commit(root,head)
        if merge_base:
            base_commit=git(root,'merge-base',base_commit,head_commit).decode().strip()
        changes=git(root,'diff','--name-status','--no-renames','-z',base_commit,head_commit,'--','releases/').split(b'\0')[:-1]
    head_rev = None if staged else head_commit
    checked=0;removed=set()
    for status,raw_name in zip(changes[::2],changes[1::2]):
        name=raw_name.decode()
        if name=='releases/README.md': continue
        if status==b'D':
            match=re.fullmatch(r'releases/([0-9a-f]{64})\.json',name)
            removed.add(match.group(1) if match else name);continue
        if not re.fullmatch(r'releases/[0-9a-f]{64}\.json',name):
            raise ValueError('new catalog entry has an invalid filename')
        catalog_spec(root, head_rev, name)
        checked+=1
    if staged:
        has_head=subprocess.run(['git','-C',str(root),'rev-parse','--verify','-q','HEAD^{commit}'],capture_output=True).returncode==0
        base_commit = 'HEAD' if has_head else False
    removals = check_removals(root, removed, base_rev=base_commit, head_rev=head_rev)
    check_speculative_modes(root, head_rev, removals)
    return checked


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root',default=ROOT)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--staged',action='store_true');group.add_argument('--base')
    parser.add_argument('--head',default='HEAD')
    parser.add_argument('--merge-base',action='store_true',help='check only topic-branch changes for a pull request')
    args=parser.parse_args()
    try:
        count=check(args.repo_root,base=args.base,head=args.head,staged=args.staged,merge_base=args.merge_base)
        print(f'Current spec format checked: {count} changed catalog file(s).')
        return 0
    except (ValueError,OSError) as exc:
        from scripts.terminal_format import error_line
        error_line(exc, tag='catalog changes');return 2

if __name__=='__main__': raise SystemExit(main())
