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
                            ('STATE', self.root / '.ergon/tasks'), ('MAIN', 'main')]:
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
        self.commit('first', ['a/x', 'b/y', 'old/deleted', '.ergon/tasks/state'])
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


class TestSeedDraft(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.args = SimpleNamespace(model=None, budget=None, dry_run=False)
        for name, value in [('CONCEPTS', None), ('RUNS', self.root)]:
            p = patch.object(seed._config, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        self.raw = {'concern': [{'id': 'app', 'label': "A 'quoted' # app"}],
                    'component': [{'id': 'app.core', 'label': 'Core', 'concern': 'app',
                                   'files': ['app/**'], 'terms': ['core']}]}

    def run_seed(self, raw):
        import json
        with patch.object(seed, 'gather', return_value={'directories': []}), \
             patch.object(seed, 'render', return_value='evidence'), \
             patch.object(seed.concepts, 'tracked_files', return_value=['app/main.py']), \
             patch('ergon.grade.call', return_value={'result': json.dumps(raw), 'total_cost_usd': 0.01}):
            seed.seed(self.args)

    def test_draft_round_trips(self):
        import tomllib
        self.run_seed(self.raw)
        path, = (self.root / 'seed').glob('*.toml')
        text = path.read_text()
        self.assertEqual(tomllib.loads(text), self.raw)
        self.assertEqual(seed._config.mini_toml(text), self.raw)

    def test_rejects_extra_key_and_unmatched_pattern(self):
        for raw in [dict(self.raw, ignore=[]),
                    dict(self.raw, component=[dict(self.raw['component'][0], files=['missing/**'])])]:
            with self.assertRaises(SystemExit):
                self.run_seed(raw)
        self.assertFalse((self.root / 'seed').exists())

    def test_no_history_and_existing_map_skip_call(self):
        with patch('ergon.grade.call') as call:
            with patch.object(seed, 'gather', return_value={}):
                with self.assertRaisesRegex(SystemExit, 'history'):
                    seed.seed(self.args)
            map_path = self.root / 'map.toml'
            map_path.write_text('original')
            with patch.object(seed._config, 'CONCEPTS', map_path):
                with self.assertRaisesRegex(SystemExit, 'already exists'):
                    seed.seed(self.args)
            call.assert_not_called()
            self.assertEqual(map_path.read_text(), 'original')

    def test_dry_run_skips_call_and_writes(self):
        self.args.dry_run = True
        with patch.object(seed, 'gather', return_value={'directories': []}), \
             patch.object(seed, 'render', return_value='evidence'), \
             patch('ergon.grade.call') as call:
            seed.seed(self.args)
            call.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unreadable_reply_saves_nothing(self):
        with patch.object(seed, 'gather', return_value={'directories': []}), \
             patch.object(seed, 'render', return_value='evidence'), \
             patch('ergon.grade.call', return_value={'result': 'not JSON'}):
            with self.assertRaisesRegex(SystemExit, 'unreadable'):
                seed.seed(self.args)
        self.assertEqual(list(self.root.iterdir()), [])


class TestSeedCLI(test_ergon.Project):
    def setUp(self):
        import os
        super().setUp()
        (self.root / 'app').mkdir()
        (self.root / 'app' / 'main.py').write_text('pass\n')
        test_ergon.sh('git', 'add', 'app', cwd=self.root)
        test_ergon.sh('git', 'commit', '-qm', 'Add app', cwd=self.root)
        bindir = Path(self.tmp.name) / 'bin'
        bindir.mkdir()
        script = '''#!PYTHON
import json, os, sys
with open(os.environ['SEED_CALLS'], 'a') as f:
    f.write(sys.stdin.read() + "\\nCALL END\\n")
print(json.dumps({'type': 'result', 'is_error': False, 'total_cost_usd': 0.02, 'result': os.environ.get('TAG_REPLY', os.environ.get('SEED_REPLY', ''))}))
'''.replace('#!PYTHON', f'#!{sys.executable}')
        claude = bindir / 'claude'
        claude.write_text(test_ergon.fake_claude(script))
        claude.chmod(0o755)
        self.calls = Path(self.tmp.name) / 'calls'
        self.env = test_ergon.clean_env(PATH=f"{bindir}:{os.environ['PATH']}", SEED_CALLS=str(self.calls))
        self.raw = {'concern': [{'id': 'app', 'label': 'App'}],
                    'component': [{'id': 'app.core', 'label': 'Core', 'concern': 'app',
                                   'files': ['app/**'], 'terms': ['core']}]}
        self.drafts = self.root / '.ergon/tasks' / 'runs' / 'seed'

    def invoke(self, reply, *args):
        import json
        return self.ergon('seed', *args, check=False, env=dict(self.env, SEED_REPLY=json.dumps(reply)))

    def test_fake_claude_writes_only_draft(self):
        import tomllib
        before = (self.root / '.ergon/config.toml').read_bytes()
        result = self.invoke(self.raw)
        self.assertEqual(result.returncode, 0, result.stderr)
        path, = self.drafts.glob('*.toml')
        self.assertFalse(seed.concepts.check_map(tomllib.loads(path.read_text()))[1])
        self.assertEqual(self.calls.read_text().count('CALL END'), 1)
        self.assertEqual((self.root / '.ergon/config.toml').read_bytes(), before)
        self.assertFalse((self.root / '.ergon/concepts.toml').exists())
        self.assertIn('Uncovered', result.stdout)

    def test_history_to_tagged_map(self):
        import json
        import os
        import shutil
        import time
        from ergon import budget, concepts, runner
        from test_concepts import configure, set_field

        for number in range(1, 4):
            self.ergon('new', 'task', f'Core change {number}', '--tier', 'sonnet')
            path = self.task_file(f'T-{number:03}')
            set_field(path, 'source', f'gh#{number}')
            if number < 3:
                test_ergon.stamp(path)
                test_ergon.end(path, 'done')
        result = self.invoke(self.raw)
        self.assertEqual(result.returncode, 0, result.stderr)
        draft, = self.drafts.glob('*.toml')
        shutil.copyfile(draft, self.root / '.ergon/concepts.toml')
        config = self.root / '.ergon/config.toml'
        config.write_text('concepts = ".ergon/concepts.toml"\n' + config.read_text())
        self.assertEqual(self.ergon('check', check=False).returncode, 0)
        test_ergon.sh('git', 'add', '.ergon/concepts.toml', '.ergon/config.toml', cwd=self.root)
        test_ergon.sh('git', 'commit', '-qm', 'Add map', cwd=self.root)
        configure(self)
        reply = json.dumps({'tasks': {f'T-{n:03}': ['app.core'] for n in range(1, 4)}})
        windows = {name: {'used': 10, 'reset': time.time() + span}
                   for name, span in budget.SPANS.items()}
        with patch.dict(os.environ, dict(self.env, TAG_REPLY=reply)), \
                patch.object(runner, 'usage_windows', return_value=windows):
            for ids in (['T-001', 'T-002'], ['T-003']):
                concepts.tag(SimpleNamespace(ids=ids, all=False, dry_run=False, model=None,
                                             budget=None, budget_total=2))
        self.assertEqual(concepts.due(), [])
        stats = self.ergon('stats', '--by', 'component').stdout
        self.assertRegex(stats, r'app\.core\s+\d*[1-9]')
        related = self.ergon('related', 'T-003').stdout
        self.assertIn('T-001', related.split('BUILDS ON')[1].split('MISSING DEPENDS')[0])

    def test_invalid_reply_writes_no_draft(self):
        for raw in [dict(self.raw, ignore=[]), {'concern': []},
                    dict(self.raw, component=[dict(self.raw['component'][0], files=['absent/**'])])]:
            result = self.invoke(raw)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.drafts.exists())

    def test_existing_map_and_dry_run_do_not_call(self):
        config = self.root / '.ergon/config.toml'
        config.write_text(config.read_text() + '\nconcepts = ".ergon/concepts.toml"\n')
        map_path = self.root / '.ergon/concepts.toml'
        map_path.write_text('original')
        before = config.read_bytes()
        result = self.invoke(self.raw)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls.exists())
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(map_path.read_text(), 'original')
        map_path.unlink()
        result = self.invoke(self.raw, '--dry-run')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.drafts.exists())
        self.assertEqual(config.read_bytes(), before)
