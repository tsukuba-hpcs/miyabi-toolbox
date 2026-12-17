"""Run both SSH helper and Git receive-pack locally, with real linked worktrees."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'bin' / 'miyabi-sync'
SSH = r'''import os, sys
cmd = sys.argv[-1]
phase = 'push' if cmd.startswith('git-receive-pack') else 'checkout' if "' checkout /" in cmd else 'helper'
with open(os.environ['LOG'], 'a') as log:
    print(phase, file=log)
if phase == os.environ.get('REFUSE'):
    from pathlib import Path
    counter = Path(os.environ['LOG'] + '.counter')
    remaining = int(counter.read_text())
    if remaining:
        counter.write_text(str(remaining - 1))
        sys.stderr.write('mux: Session open refused by peer\n')
        sys.exit(255)
if phase == 'checkout' and os.environ.get('INTERRUPT'):
    sys.exit(255)
if phase == 'checkout' and os.environ.get('RACE'):
    import subprocess
    subprocess.run(['git', '-C', os.environ['RACE'], 'update-ref', '-d', 'refs/miyabi/worktrees/demo'], check=True)
# Local git push sets variables that would not cross a real SSH connection.
for key in list(os.environ):
    if key.startswith('GIT_'):
        del os.environ[key]
os.execvp('sh', ['sh', '-c', cmd])
'''


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / 'demo'
        self.project = self.root / 'work'
        self.project.mkdir()
        self.repo = self.project / 'repo.git'
        self.tree = self.root / 'work-worktrees' / 'demo'
        self.log = self.root / 'log'
        ssh = self.root / 'ssh.py'
        ssh.write_text(SSH)
        self.env = dict(os.environ, HOME=str(self.root), GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='Test',
                        GIT_AUTHOR_EMAIL='test@example.org', GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.org',
                        MIYABI_SYNC_SSH=f'{sys.executable} {ssh}', MIYABI_SYNC_RETRY_S='0,0', LOG=str(self.log))
        self.git('init', '-q', '-b', 'main', self.local, cwd=self.root)
        (self.local / '.gitignore').write_text('cache/\n*.log\n')
        self.first = self.commit('one')

    def git(self, *args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd or self.local, env=self.env, capture_output=True,
                              text=True, check=True).stdout.strip()

    def commit(self, value, *flags):
        (self.local / 'file').write_text(value)
        self.git('add', '-A')
        self.git('commit', '-qm', value, *flags)
        return self.git('rev-parse', 'HEAD')

    def sync(self, *args, cwd=None, error=None, **env):
        p = subprocess.run([sys.executable, CLI, '--project-dir', self.project, '--remote-python', sys.executable,
                            *args], cwd=cwd or self.local, env={**self.env, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(len(p.stdout.splitlines()), 1, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(p.returncode == 0, data['ok'], p.stderr)
        self.assertEqual(data.get('error', {}).get('code'), error, p.stderr)
        return data.get('error', data)

    def test_sync_and_rewrite(self):
        self.project = self.root / "test ' project"
        self.project.mkdir()
        sub = self.local / 'sub'
        sub.mkdir()
        result = self.sync(cwd=sub)
        tree = self.root / "test ' project-worktrees" / 'demo'
        self.assertFalse((self.project / 'worktrees').exists())
        self.assertEqual(result['worktree'], str(tree))
        self.assertIsNone(result['previous'])
        self.assertTrue(result['changed'])
        self.assertFalse(result['on_remote_branch'])
        self.assertEqual(self.git('rev-parse', 'refs/miyabi/synced/' + self.first), self.first)
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.log.write_text('')
        again = self.sync()
        self.assertFalse(again['changed'])
        self.assertTrue(again['on_remote_branch'])
        self.assertEqual(self.log.read_text(), 'helper\n')
        second = self.commit('two', '--amend')
        self.assertEqual(self.sync()['previous'], self.first)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=tree), second)
        self.assertEqual((tree / 'file').read_text(), 'two')
        self.assertEqual(self.git('status', '--porcelain', cwd=tree), '')

    def test_parallel_first_sync_and_cleanup(self):
        other = self.root / 'other'
        self.git('worktree', 'add', '--detach', other)
        self.commit('two')
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda p: self.sync(cwd=p), [other, self.local]))
        self.assertEqual([(Path(r['worktree']) / 'file').read_text() for r in results], ['one', 'two'])
        self.git('worktree', 'remove', other)
        items = self.sync('--list')['worktrees']
        self.assertEqual([(r['name'], r['local'], r['state']) for r in items],
                         [('demo', True, 'ready'), ('other', False, 'ready')])
        shutil.rmtree(self.tree)
        shutil.rmtree(self.tree.parent / 'other')
        self.sync()
        self.assertIn(str(self.tree.parent / 'other'), self.git('worktree', 'list', cwd=self.repo))
        self.assertFalse(self.sync('--remove', '--name', 'other')['removed'])
        self.assertTrue(self.sync('--remove')['removed'])
        self.assertEqual(self.sync('--list')['worktrees'], [])
        self.assertTrue((self.local / 'file').exists())

    def test_arguments_and_local_state(self):
        for args in [('HEAD',), ('--name', 'alt'), ('--force',), ('--list', '--allow-dirty'), ('--project-dir', 'rel')]:
            self.sync(*args, error='invalid_arguments')
        for name in ['exp.', 'a.lock', 'a..b', '../x', 'a' * 101, '']:
            self.sync('--remove', '--name', name, error='invalid_name')
        self.sync(cwd=self.root, error='not_a_repository')
        self.git('init', self.root / 'empty')
        self.sync(cwd=self.root / 'empty', error='no_commit')
        self.sync('--project-dir', self.root / 'absent', error='project_missing')
        self.assertEqual(self.sync('--list')['worktrees'], [])
        self.assertFalse(self.sync('--remove')['removed'])
        (self.local / 'file').write_text('modified')
        (self.local / 'new file').touch()
        self.assertEqual(self.sync(error='dirty_worktree')['paths'], ['file', 'new file'])
        self.assertFalse(self.repo.exists())
        self.assertTrue(self.sync('--allow-dirty')['dirty'])
        self.assertEqual((self.tree / 'file').read_text(), 'one')
        self.assertFalse((self.tree / 'new file').exists())

    def test_shared_sibling_and_legacy_registration(self):
        other = self.tree.parent / 'foreign'
        self.git('worktree', 'add', '--detach', other)
        self.assertEqual(self.sync('--list')['worktrees'], [])
        self.sync()
        old = self.project / 'worktrees' / 'demo'
        old.parent.mkdir()
        self.git('worktree', 'move', self.tree, old, cwd=self.repo)
        item, = self.sync('--list')['worktrees']
        self.assertEqual((item['state'], item['worktree']), ('legacy', str(old)))
        self.sync(error='legacy_worktree')
        self.sync('--remove', '--force', error='legacy_worktree')
        self.assertFalse(self.tree.exists())
        self.git('worktree', 'move', old, self.tree, cwd=self.repo)
        self.assertFalse(self.sync()['changed'])
        self.assertTrue((other / 'file').exists())

    def test_remote_dirty(self):
        self.sync()
        (self.tree / 'file').write_text('keep')
        self.sync(error='remote_dirty')
        self.git('add', 'file', cwd=self.tree)
        self.commit('two')
        self.assertEqual(self.sync(error='remote_dirty')['paths'], ['file'])
        self.assertEqual((self.tree / 'file').read_text(), 'keep')
        self.sync('--remove', error='remote_dirty')
        self.sync('--remove', '--force')
        self.assertFalse(self.tree.exists())

    def test_ignored_and_untracked(self):
        self.sync()
        (self.tree / 'cache').mkdir()
        (self.tree / 'cache' / 'result').write_text('keep')
        (self.tree / 'extra').touch()
        self.assertEqual(sorted(self.sync()['untracked']['paths']), ['cache/result', 'extra'])
        self.commit('two')
        self.assertEqual(self.sync()['untracked']['count'], 2)
        for path in ['extra', 'cache/result']:
            p = self.local / path
            p.parent.mkdir(exist_ok=True)
            p.write_text('tracked')
            self.git('add', '-f', path)
            self.commit('three')
            self.sync(error='checkout_failed')
            self.assertNotEqual((self.tree / path).read_text(), 'tracked')
            self.git('reset', '--hard', 'HEAD^')
            (self.local / path).unlink(missing_ok=True)
        (self.tree / 'extra').unlink()
        self.assertEqual(self.sync('--remove', error='remote_dirty')['paths'], ['cache/result'])
        self.sync('--remove', '--force')

    def test_ownership(self):
        def conflict():
            self.sync(error='target_conflict')
            self.sync('--remove', '--force', error='target_conflict')
        for target in [self.repo, self.tree.parent, self.tree]:
            target.parent.mkdir(exist_ok=True)
            target.symlink_to(self.root / 'missing')
            conflict()
            target.unlink()
        self.git('init', '--bare', self.repo)
        conflict()
        shutil.rmtree(self.repo)
        self.tree.mkdir()
        conflict()
        self.tree.rmdir()
        self.git('worktree', 'add', '--detach', self.tree)
        conflict()
        self.git('worktree', 'remove', self.tree)
        self.sync()
        self.git('switch', '-c', 'foreign', cwd=self.tree)
        conflict()
        self.assertTrue((self.tree / 'file').exists())

    def test_interrupted_push_and_checkout(self):
        for state in ['missing', 'out_of_sync']:
            self.sync(INTERRUPT='1', error='ssh_failed')
            self.assertEqual(self.sync('--list')['worktrees'][0]['state'], state)
            self.log.write_text('')
            self.sync()
            self.assertNotIn('push', self.log.read_text())
            self.assertEqual(self.sync('--list')['worktrees'][0]['state'], 'ready')
            self.commit(state)
        self.sync(RACE=str(self.repo), error='concurrent_update')
        self.assertEqual(self.sync('--list')['worktrees'][0]['state'], 'unregistered')
        self.sync()

    def test_retries_and_hook(self):
        counter = self.root / 'log.counter'
        for phase in ['helper', 'push']:
            counter.write_text('3')
            self.sync(REFUSE=phase, error='ssh_sessions_full')
            counter.write_text('2')
            self.sync(REFUSE=phase)
            self.assertEqual(counter.read_text(), '0')
            self.commit(phase)
        hook = self.local / '.git/hooks/pre-push'
        hook.write_text('#!/bin/sh\necho blocked >&2\nexit 1\n')
        hook.chmod(0o755)
        self.assertIn('blocked', self.sync(error='push_failed')['message'])


if __name__ == '__main__':
    unittest.main()
