import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ergon  # noqa: F401,E402
from ergon import seed  # noqa: E402


class TestSeed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        for name, value in [('REPO', self.root), ('HOME', self.root),
                            ('STATE', self.root / 'tasks'), ('MAIN', 'main')]:
            p = patch.object(seed._config, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def init(self):
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Tester')
        self.git('config', 'user.email', 'test@example.com')

    def commit(self, subject, paths):
        for path in paths:
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open('a') as f:
                f.write('secret file contents\n')
        self.git('add', '-A')
        self.git('commit', '-qm', subject)

    def test_counts_and_filters(self):
        self.init()
        self.commit('first', ['a/x', 'b/y', 'old/deleted', 'tasks/state'])
        self.commit('second', ['a/x', 'b/y'])
        self.git('rm', '-q', 'old/deleted')
        self.git('commit', '-qm', 'delete')
        self.commit('oversized', ['a/x'] + [f'large/{i}' for i in range(100)])
        self.git('checkout', '-qb', 'side')
        self.commit('side', ['b/y'])
        self.git('checkout', '-q', 'main')
        self.commit('main', ['c/z'])
        self.git('merge', '--no-ff', '-qm', 'merge', 'side')
        evidence = seed.gather()
        dirs = {d['path']: d for d in evidence['directories']}
        self.assertEqual(dirs['a']['commits'], 2)
        self.assertEqual(dirs['b']['commits'], 3)
        self.assertEqual(dirs['a']['files'], 1)
        self.assertEqual(evidence['pairs'], [(('a', 'b'), 2)])
        output = seed.render(evidence)
        for excluded in ('tasks', 'old', 'large', 'merge', 'oversized', 'secret file contents'):
            self.assertNotIn(excluded, output)

    def test_empty_and_non_repository(self):
        self.assertEqual(seed.gather(), {})
        self.init()
        self.assertEqual(seed.gather(), {})
        self.git('commit', '--allow-empty', '-qm', 'empty')
        self.assertEqual(seed.gather(), {})

    def test_large_history_is_bounded(self):
        self.init()
        paths = [f'd{i:03}/f{j:02}' for i in range(110) for j in range(12)]
        for offset in range(0, len(paths), 99):
            self.commit(f'batch {offset}', paths[offset:offset + 99])
        for i in range(7):
            self.commit(f'repeat {i}', paths[:2])
        evidence = seed.gather()
        self.assertEqual(len(evidence['directories']), seed.MAX_DIRECTORIES)
        self.assertEqual(len(evidence['pairs']), seed.MAX_PAIRS)
        self.assertTrue(all(len(d['top_files']) <= seed.MAX_FILES for d in evidence['directories']))
        self.assertTrue(all(len(d['subjects']) <= seed.MAX_SUBJECTS for d in evidence['directories']))
        self.assertNotIn('secret file contents', seed.render(evidence))

    def test_thousands_of_commits_are_bounded(self):
        tracked = [f'd{i}/file' for i in range(150)]
        log = ''.join(f'\x1esubject {i}\x1f\n' + '\n'.join(tracked[i % 150:i % 150 + 2]) + '\n'
                      for i in range(3000))
        with patch.object(seed.concepts, 'tracked_files', return_value=tracked), \
             patch.object(seed.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=log)):
            evidence = seed.gather()
        self.assertLessEqual(len(evidence['directories']), seed.MAX_DIRECTORIES)
        self.assertLessEqual(len(evidence['pairs']), seed.MAX_PAIRS)
        self.assertTrue(all(len(d['subjects']) <= seed.MAX_SUBJECTS for d in evidence['directories']))
        self.assertLess(len(seed.render(evidence)), 200000)
