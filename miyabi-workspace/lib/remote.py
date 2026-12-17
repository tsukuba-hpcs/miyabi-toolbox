"""Sent by miyabi-sync to the login node's Python 3.9 via ssh. No installation required."""

import errno
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PREFIX = 'refs/miyabi/worktrees/'
operation, project, *args = sys.argv[1:]
force = operation == 'remove' and '--force' in args
root = Path(project)
repo = root / 'repo.git'
trees = root.parent / (root.name + '-worktrees')
legacy = root / 'worktrees'


def fail(code, message, **details):
    print(json.dumps(dict(ok=False, error=dict(code=code, message=message, **details))))
    sys.exit(1)


def git(directory, *args, code='remote_git_failed'):
    p = subprocess.run(['git', '-C', directory, *args], capture_output=True)
    if p.returncode:
        fail(code, os.fsdecode(p.stderr).strip() or 'git ' + args[0] + ' failed')
    return os.fsdecode(p.stdout).removesuffix('\n')


def require(condition, path):
    if not condition:
        fail('target_conflict', 'Not a managed workspace: ' + str(path))


def directory(path):
    require(not path.is_symlink(), path)
    if not path.exists():
        return False
    require(path.is_dir(), path)
    return True


def initialize(commit):
    with tempfile.TemporaryDirectory(dir=root, prefix='.miyabi-init-') as tmp:
        fmt = 'sha256' if len(commit) == 64 else 'sha1'
        git(tmp, 'init', '--bare', '--object-format=' + fmt)
        git(tmp, 'config', '--local', 'miyabi.workspace', 'true')
        try:
            if not directory(repo):
                os.rename(tmp, repo)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise


def validate_repo():
    require(git(repo, 'rev-parse', '--absolute-git-dir', code='target_conflict') == str(repo), repo)
    require(git(repo, 'rev-parse', '--is-bare-repository') == 'true', repo)
    require(git(repo, 'config', '--local', '--no-includes', '--get', 'miyabi.workspace',
                code='target_conflict') == 'true', repo)


def registrations():
    records = {}
    for record in git(repo, 'worktree', 'list', '--porcelain', '-z').split('\0\0'):
        if not record:
            continue
        fields = dict(item.partition(' ')[::2] for item in record.split('\0'))
        path = Path(fields['worktree'])
        if path.parent in (trees, legacy):
            require(path.name not in records, path)
            records[path.name] = fields
    return records


def refs():
    lines = git(repo, 'for-each-ref', '--format=%(refname) %(objectname) %(symref)', PREFIX)
    result = {}
    for line in lines.splitlines():
        ref, oid, symref = line.split(' ', 2)
        require(not symref, ref)
        result[ref[len(PREFIX):]] = oid
    return result


def inspect(name, records, pushed):
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', name), name)
    git(repo, 'check-ref-format', PREFIX + name, code='target_conflict')
    record = records.get(name)
    path = trees / name
    if record and Path(record['worktree']).parent == legacy:
        if operation != 'list':
            fail('legacy_worktree', f'After all dependent jobs finish, move {legacy / name} to {path} with git worktree move')
        directory(legacy)
        path = legacy / name
    head = None
    if directory(path):
        require(record and 'detached' in record and not (path / '.git').is_symlink(), path)
        info = git(path, 'rev-parse', '--path-format=absolute', '--show-toplevel', '--git-common-dir',
                   '--verify', 'HEAD', code='target_conflict')
        head = record.get('HEAD')
        require(head and info == f'{path}\n{repo}\n{head}', path)
    ref = pushed.get(name)
    state = ('legacy' if path.parent == legacy else 'missing' if not head else 'unregistered' if not ref else
             'ready' if head == ref else 'out_of_sync')
    return dict(name=name, worktree=str(path), head=head, ref=ref, state=state)


def clean_state(name):
    records = registrations()
    state = inspect(name, records, refs())
    path = Path(state['worktree'])
    extras = []
    if state['head']:
        status = git(path, 'status', '--porcelain', '-z', '--no-renames', '--ignored', '--untracked-files=all')
        dirty = []
        for item in status.split('\0'):
            if item:
                (extras if item[:2] in ('??', '!!') else dirty).append(item[3:])
        if operation == 'remove':
            dirty.extend(extras)
        if dirty and not force:
            fail('remote_dirty', 'Inspect remote changes before proceeding: ' + str(path), paths=dirty)
    state['untracked'] = dict(count=len(extras), paths=extras)
    return state, records.get(name)


def update(name, commit=None, previous=None):
    state, record = clean_state(name)
    if operation == 'check':
        return state
    path = Path(state['worktree'])
    if operation == 'checkout':
        if state['ref'] != commit or (state['head'] or '-') != previous:
            fail('concurrent_update', 'Remote ref or HEAD changed before checkout')
    if record and (not state['head'] or operation == 'remove'):
        require('detached' in record and 'locked' not in record, path)
        flags = ['--force'] if force else []
        git(repo, 'worktree', 'remove', *flags, path, code='checkout_failed')
    if operation == 'remove':
        if state['ref']:
            git(repo, 'update-ref', '--no-deref', '-d', PREFIX + name, state['ref'])
        return dict(name=name, worktree=str(path), removed=bool(state['head']))
    if not state['head']:
        trees.mkdir(exist_ok=True)
        git(repo, 'worktree', 'add', '--detach', path, commit, code='checkout_failed')
    elif state['head'] != commit:
        git(path, 'checkout', '--detach', '--no-overwrite-ignore', commit, code='checkout_failed')
    final, _ = clean_state(name)
    if final['head'] != commit or final['ref'] != commit:
        fail('concurrent_update', 'Remote ref or HEAD changed during checkout')
    return final


def main():
    if not root.is_absolute() or not root.is_dir():
        fail('project_missing', 'Missing project directory: ' + project)
    require(root.name and root.resolve() == root, root)
    directory(trees)
    if not directory(repo):
        if operation == 'list':
            return dict(worktrees=[])
        path = trees / args[0]
        require(not directory(path), path)
        if operation == 'remove':
            return dict(name=args[0], worktree=str(path), removed=False)
        require(operation == 'check', repo)
        initialize(args[1])
        require(directory(repo), repo)
    validate_repo()
    if operation == 'list':
        records, pushed = registrations(), refs()
        # The sibling directory may also hold worktrees from the project's main clone.
        names = pushed.keys() | records.keys()
        return dict(worktrees=[inspect(name, records, pushed) for name in sorted(names)])
    return update(*args)


try:
    print(json.dumps(dict(ok=True, **main())))
except OSError as exc:
    fail('remote_io', str(exc))
