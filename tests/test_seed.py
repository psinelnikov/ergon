import unittest
import sys
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ergon  # noqa: F401,E402
from ergon import seed  # noqa: E402


class TestSeed(unittest.TestCase):
    def test_fixture_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.run(['git', '-C', tmp, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            def commit(subject, paths):
                for path in paths:
                    file = root / path
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text('private file contents: ' + subject)
                git('add', '-A')
                git('commit', '-qm', subject)
            git('init', '-q', '-b', 'main')
            git('config', 'user.email', 'test@example.com')
            git('config', 'user.name', 'Test')
            commit('first', ['a/x', 'b/y', 'old/deleted', 'tasks/state'])
            commit('second', ['a/x', 'b/y'])
            commit('third', ['a/x', 'b/y'])
            git('checkout', '-qb', 'side')
            commit('side', ['c/z'])
            git('checkout', '-q', 'main')
            commit('main', ['d/w'])
            git('merge', '--no-ff', '-qm', 'merge', 'side')
            git('rm', '-q', 'old/deleted')
            git('commit', '-qm', 'delete')
            commit('large', [f'bulk/{i}' for i in range(seed.MAX_COMMIT_FILES + 1)] + ['a/x'])
            with patch.object(seed._config, 'REPO', root, create=True), \
                 patch.object(seed._config, 'HOME', root, create=True), \
                 patch.object(seed._config, 'STATE', root / 'tasks', create=True), \
                 patch.object(seed._config, 'MAIN', 'main', create=True):
                evidence = seed.gather()
            self.assertEqual(evidence['pairs'][0], (('a', 'b'), 3))
            rendered = seed.render(evidence)
            self.assertNotIn('tasks', rendered)
            self.assertNotIn('old/', rendered)
            self.assertNotIn('bulk/', rendered)
            self.assertNotIn('merge', rendered)
            self.assertNotIn('large', rendered)
            self.assertNotIn('private file contents', rendered)

    def test_empty_repositories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(seed._config, 'REPO', root, create=True), \
                 patch.object(seed._config, 'HOME', root, create=True), \
                 patch.object(seed._config, 'STATE', root / 'tasks', create=True), \
                 patch.object(seed._config, 'MAIN', 'main', create=True):
                self.assertEqual(seed.gather(), {})
                subprocess.run(['git', '-C', tmp, 'init', '-q'], check=True)
                self.assertEqual(seed.gather(), {})

    def test_large_history_is_bounded(self):
        tracked = [f'd{i}/file' for i in range(150)]
        log = ''.join(f'\x1esubject {i}\x1f\n' + '\n'.join(tracked[i % 150:i % 150 + 2]) + '\n'
                      for i in range(3000))
        with patch.object(seed.concepts, 'tracked_files', return_value=tracked), \
             patch.object(seed._config, 'REPO', Path('/repo'), create=True), \
             patch.object(seed._config, 'MAIN', 'main', create=True), \
             patch.object(seed._config, 'HOME', Path('/repo'), create=True), \
             patch.object(seed._config, 'STATE', Path('/repo/tasks'), create=True), \
             patch.object(seed.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=log)):
            evidence = seed.gather()
        self.assertLessEqual(len(evidence['directories']), seed.MAX_DIRECTORIES)
        self.assertLessEqual(len(evidence['pairs']), seed.MAX_PAIRS)
        self.assertTrue(all(len(d['subjects']) <= seed.MAX_SUBJECTS for d in evidence['directories']))
        self.assertLess(len(seed.render(evidence)), 200000)

    def test_counts_and_filters(self):
        tracked = ['a/x', 'b/y', 'tasks/state', 'c/z']
        log = ('\x1eone\x1f\na/x\nb/y\nold/deleted\ntasks/state\n'
               '\x1etwo\x1f\na/x\nb/y\n'
               '\x1elarge\x1f\n' + '\n'.join(f'f/{i}' for i in range(101)) + '\na/x\n')
        with patch.object(seed.concepts, 'tracked_files', return_value=tracked), \
             patch.object(seed._config, 'REPO', Path('/repo'), create=True), \
             patch.object(seed._config, 'HOME', Path('/repo'), create=True), \
             patch.object(seed._config, 'STATE', Path('/repo/tasks'), create=True), \
             patch.object(seed._config, 'MAIN', 'main', create=True), \
             patch.object(seed.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=log)) as run:
            evidence = seed.gather()
        self.assertEqual(evidence['pairs'][0], (('a', 'b'), 2))
        self.assertNotIn('tasks', seed.render(evidence))
        self.assertNotIn('deleted', seed.render(evidence))
        self.assertIn('--no-merges', run.call_args.args[0])

    def test_empty(self):
        with patch.object(seed.concepts, 'tracked_files', return_value=None):
            self.assertEqual(seed.gather(), {})
