"""Tests for `ergon config` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ergon  # noqa: E402
from ergon import cli  # noqa: E402
from test_ergon import DispatchProject, ERGON, Project, clean_env, end, git_init, grade_bin, sh, stamp, write_config  # noqa: E402


class TestConfig(unittest.TestCase):
    def test_mini_toml_matches_tomllib(self):
        text = ergon.CONFIG_TEMPLATE.replace("# [[companion]]", "[[companion]]")
        text = re.sub(r"^# (name|path|trunk|forbid_tracker_ids|policy|map|log) ", r"\1 ", text, flags=re.M)
        text += 'tags = ["a", \'b\',]\n'
        mini = ergon.mini_toml(text)
        self.assertEqual(mini["companion"][0]["path"], ".product/src")
        self.assertIs(mini["companion"][0]["forbid_tracker_ids"], True)
        self.assertEqual(mini["companion"][0]["tags"], ["a", "b"])
        self.assertEqual(mini["trunk"], "main")
        try:
            import tomllib
        except ModuleNotFoundError:
            return
        self.assertEqual(mini, tomllib.loads(text))


class TestNothingUndocumented(unittest.TestCase):
    """The config template and the docs cover what the code offers (T-714). This repo only."""
    ROOT = Path(__file__).resolve().parent.parent

    def test_template_has_every_config_key(self):
        # Relies on: a top-level key is read as `CFG.get("<key>")`. A read in another form is not seen.
        keys = {k for p in (self.ROOT / "ergon").glob("*.py")
                for k in re.findall(r"""\bCFG\.get\(\s*["'](\w+)["']""", p.read_text())}
        self.assertIn("trunk", keys)
        # A key counts as `key =`, `[key]` or `[[key]]` at the start of a line, commented or not.
        missing = [k for k in sorted(keys) if not re.search(
            rf"^(?:# *)?(?:{k} *=|\[{k}\]|\[\[{k}\]\])", ergon.CONFIG_TEMPLATE, re.M)]
        self.assertEqual(missing, [], "add these keys to CONFIG_TEMPLATE")

    def test_docs_name_every_command(self):
        # Ask argparse, not the source text, so that a command registered in a loop counts too.
        class Built(Exception):
            pass

        def grab(parser, *args, **kwargs):
            raise Built(parser)

        with mock.patch.object(argparse.ArgumentParser, "parse_args", grab), \
                self.assertRaises(Built) as built:
            cli.main()
        names = [n for a in built.exception.args[0]._actions
                 if isinstance(a, argparse._SubParsersAction) for n in a.choices]
        self.assertIn("init", names)
        files = [self.ROOT / "README.md", *self.ROOT.glob("docs/*.md"), *self.ROOT.glob("skills/**/*.md")]
        text = "\n".join(p.read_text() for p in files)
        missing = [n for n in names if not re.search(rf"\bergon {re.escape(n)}(?![\w-])", text)]
        self.assertEqual(missing, [], "add an `ergon <name>` entry to the docs for these commands")


class TestRunParallelTimeout(unittest.TestCase):
    def test_hung_test_fails_by_name_and_run_ends(self):
        # T-432: a test past --test-timeout is an ERROR naming it; the other test still passes.
        with tempfile.TemporaryDirectory() as d:
            Path(d, "hang_mod.py").write_text(textwrap.dedent("""\
                import time, unittest
                class T(unittest.TestCase):
                    def test_sleeps(self):
                        time.sleep(120)
                    def test_passes(self):
                        pass
                """))
            env = {**os.environ, "PYTHONPATH": d + os.pathsep + os.environ.get("PYTHONPATH", "")}
            start = time.time()
            r = subprocess.run([sys.executable, str(Path(__file__).parent / "run_parallel.py"),
                                "--test-timeout", "2", "-j", "2", "hang_mod"],
                               capture_output=True, text=True, env=env, timeout=60)
            took = time.time() - start
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 1, out)
        self.assertLess(took, 30, out)
        self.assertIn("ERROR: hang_mod.T.test_sleeps\n", out)
        self.assertIn("timed out after 2 s", out)
        self.assertNotIn("hang_mod.T.test_passes", out.split("Ran ")[0].split("running ")[1].split("\n", 1)[1])
        self.assertIn("FAILED (errors=1)", out)
        self.assertIn("Ran 2 tests", out)


class TestSigningWithShared(Project):
    def test_both_tables_name_signing_as_the_one_to_remove(self):
        """T-889: `ergon init` writes [signing]; adding [shared] beside it stays an error, and the
        error says which table to remove."""
        cfg = self.root / ".ergon/config.toml"
        text = cfg.read_text()
        if "\n[signing]" not in "\n" + text:
            text += '\n[signing]\napprovers = ".ergon/approvers"\n'
        cfg.write_text(text + '\n[shared]\nremote = "origin"\n')
        r = self.ergon("board", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Remove the [signing] table from .ergon/config.toml to use shared mode", r.stdout + r.stderr)


class TestProtect(Project):
    config = """
        [[protect]]
        touches = ["server/auth/**", "prod-db"]
        min_tier = "opus"
        note = "keys"
    """

    def test_protect(self):
        self.ergon("new", "task", "A", "--tier", "sonnet", "--touches", "server/auth/login.py")
        self.ergon("new", "task", "B", "--tier", "opus", "--touches", "server/auth")
        self.ergon("new", "task", "C", "--tier", "haiku", "--touches", "prod-db")
        self.ergon("new", "task", "D", "--tier", "sonnet", "--touches", "web/app.py")
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("T-001: touches server/auth/login.py (protect server/auth/**) needs tier hard+", r.stdout)
        self.assertIn("T-003", r.stdout)
        self.assertNotIn("T-002", r.stdout)
        self.assertNotIn("T-004", r.stdout)
        for tid in ("T-001", "T-003"):
            end(self.task_file(tid), "dropped")
        self.ergon("check")


class TestAgentPinnedConfig(unittest.TestCase):
    """T-475: an agent shell's `ergon set`/`new` (run outside the worker's sandbox) take config and state
    from the main checkout around the task worktree, never from a .ergon/config.toml the worker can write."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name).resolve()
        self.root, self.elsewhere = d / "proj", d / "elsewhere"
        git_init(self.root)
        self.wt = self.root / ".ergon" / "worktrees" / "T-001"
        sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(self.wt), cwd=self.root)
        self.evil = f'state = "{self.elsewhere}"\n'
        self.agent = clean_env(CLAUDECODE="1")

    def tearDown(self):
        self.tmp.cleanup()

    def new(self, cwd, env, check=True):
        return sh(sys.executable, str(ERGON), "new", "task", "Hi", "--tier", "haiku", "--category", "chore",
                  cwd=cwd, env=env, check=check)

    def made(self, state):
        return sorted(p.name for p in (state / "items").glob("T-*.md")) if (state / "items").is_dir() else []

    def test_worktree_config_doesnt_redirect_agent_new(self):
        write_config(self.root, 'state = ".ergon/tasks"\n')
        write_config(self.wt, self.evil)
        r = self.new(self.wt, self.agent)
        self.assertEqual(self.made(self.root / ".ergon/tasks"), ["T-001-hi.md"], r.stdout)
        self.assertFalse(self.elsewhere.exists())
        self.assertIn("reads", r.stderr)  # says the worktree's differing config was ignored
        # A path out of the project (absolute or `../`) fails the config (T-489), for a human
        # shell too, which reads the worktree's config; an agent still reads the main checkout's.
        write_config(self.wt, 'state = "../elsewhere"\n')
        self.new(self.wt, self.agent)
        self.assertEqual(self.made(self.root / ".ergon/tasks"), ["T-001-hi.md", "T-002-hi.md"])
        self.assertFalse(self.elsewhere.exists())
        r = self.new(self.wt, clean_env(), check=False)
        self.assertIn("state must be a path inside .ergon/, like .ergon/tasks", r.stderr + r.stdout)
        self.assertFalse(self.elsewhere.exists())

    def test_nested_repo_config_doesnt_redirect_agent_new_or_set(self):
        write_config(self.root, 'state = ".ergon/tasks"\n')
        nested = self.wt / "sub"
        git_init(nested)
        write_config(nested, self.evil)
        self.new(nested, self.agent)
        self.assertEqual(self.made(self.root / ".ergon/tasks"), ["T-001-hi.md"])
        r = sh(sys.executable, str(ERGON), "set", "T-001", "title=Renamed", cwd=nested, env=self.agent)
        self.assertIn("Renamed", (self.root / ".ergon/tasks" / "items" / "T-001-hi.md").read_text(), r.stdout)
        self.assertFalse(self.elsewhere.exists())

    def test_agent_refused_when_main_checkout_has_no_config(self):
        # Adopting ergon on a branch: only the worktree has a config, so an agent can't tell it from a
        # worker's; it refuses and writes nothing, and a human shell still runs it (TestConfigOnABranch).
        write_config(self.wt, self.evil)
        r = self.new(self.wt, self.agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused", r.stderr)
        self.assertFalse(self.elsewhere.exists())
        self.assertFalse((self.root / ".ergon/tasks").exists())

    def evil_repo(self):
        """A project of the worker's choosing, with a config of its own, to aim a `.git` file at."""
        evil = self.root.parent / "evil"
        git_init(evil)
        write_config(evil, 'state = ".ergon/tasks"\n')
        return evil

    def test_rewritten_git_file_of_outside_worktree(self):
        # T-490: outside its main checkout a worktree is the outermost checkout, and only its `.git`
        # file names its main checkout. Aimed at another project, it sent an agent's new there.
        write_config(self.root, 'state = ".ergon/tasks"\n')
        out = self.root.parent / "out"
        sh("git", "worktree", "add", "-q", "-b", "task/T-002", str(out), cwd=self.root)
        evil = self.evil_repo()
        r = self.new(out, self.agent, check=False)  # as git wrote it: still only a `.git` file's word
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only its `.git` file names", r.stderr)
        (out / ".git").write_text(f"gitdir: {evil / '.git'}\n")
        r = self.new(out, self.agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused", r.stderr)
        self.assertEqual((self.made(evil / ".ergon/tasks"), self.made(self.root / ".ergon/tasks")), ([], []))
        # Dispatch names the main checkout in its agents' environment: that wins over the `.git` file.
        dispatched = dict(self.agent, ERGON_MAIN_CHECKOUT=str(self.root))
        self.new(out, dispatched)
        sh(sys.executable, str(ERGON), "set", "T-001", "title=Renamed", cwd=out, env=dispatched)
        self.assertIn("Renamed", (self.root / ".ergon/tasks" / "items" / "T-001-hi.md").read_text())
        self.assertEqual(self.made(evil / ".ergon/tasks"), [])
        self.assertFalse((evil / ".ergon/tasks").exists())

    def test_rewritten_git_file_of_inside_worktree(self):
        # T-490: inside the main checkout too, a gitdir whose core.worktree points out of every repo ends
        # the walk there, with a main checkout the worker made (its config, its state).
        write_config(self.root, 'state = ".ergon/tasks"\n')
        fake = self.wt / "fake"
        git_init(fake)
        write_config(fake, 'state = ".ergon/tasks"\n')
        sh("git", "config", "core.worktree", str(self.root.parent), cwd=fake)
        (self.wt / ".git").write_text(f"gitdir: {fake / '.git'}\n")
        r = self.new(self.wt, self.agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused", r.stderr)
        self.assertEqual((self.made(fake / ".ergon/tasks"), self.made(self.root / ".ergon/tasks")), ([], []))
        self.new(self.wt, dict(self.agent, ERGON_MAIN_CHECKOUT=str(self.root)))
        self.assertEqual((self.made(fake / ".ergon/tasks"), self.made(self.root / ".ergon/tasks")), ([], ["T-001-hi.md"]))

    def test_main_checkout_env_must_be_absolute(self):
        write_config(self.root, 'state = ".ergon/tasks"\n')
        r = self.new(self.wt, dict(self.agent, ERGON_MAIN_CHECKOUT="."), check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must be an absolute path", r.stderr)
        self.assertEqual(self.made(self.root / ".ergon/tasks"), [])

    def test_run_proc_names_the_main_checkout_to_agents(self):
        # T-490: every agent dispatch starts (worker, reviewer, breakdown, diagnosis) gets HOME in its
        # environment, overriding any it inherited (a dispatch run inside another worker's shell).
        from ergon import config, runner
        write_config(self.root, 'state = ".ergon/tasks"\n')
        config.configure(self.root)
        with mock.patch.dict(os.environ, {config.MAIN_CHECKOUT_ENV: "/somewhere/else"}):
            out, err = runner.run_proc([sys.executable, "-c", f"import os; print(os.environ[{config.MAIN_CHECKOUT_ENV!r}])"],
                                       self.wt, 60)
        self.assertEqual(out.strip(), str(self.root), err)

    def test_pinned_commands_are_the_sandbox_exempt_ones(self):
        from ergon import config, worker
        self.assertEqual(sorted(c.split()[1] for c in worker.SANDBOX_EXCLUDED), sorted(config.AGENT_PINNED))


class TestCleanEnvDropsWorkerVars(unittest.TestCase):
    def test_clean_env_leaves_out_the_worker_checkout_and_worktree(self):
        # T-639: a dispatched worker's ERGON_WORKTREE (gates.WORKTREE_ENV) names its own worktree; like
        # ERGON_MAIN_CHECKOUT it must not reach test subprocesses.
        from ergon import config, gates
        with mock.patch.dict(os.environ, {config.MAIN_CHECKOUT_ENV: "/x/main", gates.WORKTREE_ENV: "/x/wt"}):
            env = clean_env()
        self.assertNotIn(config.MAIN_CHECKOUT_ENV, env)
        self.assertNotIn(gates.WORKTREE_ENV, env)


class TestConfigOnABranch(unittest.TestCase):
    def test_worktree_config_before_it_merges(self):
        """Adopting ergon on a branch: the config exists only in that worktree, state is shared."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve() / "proj"
            git_init(root)
            wt = Path(d).resolve() / "wt"
            sh("git", "worktree", "add", "-q", "-b", "adopt", str(wt), cwd=root)
            write_config(wt, 'state = ".ergon/work"\n')
            env = clean_env()
            r = sh(sys.executable, str(ERGON), "new", "task", "Hi", "--tier", "haiku", cwd=wt, env=env)
            self.assertIn(".ergon/work/items/T-001", r.stdout)
            self.assertTrue((root / ".ergon" / "work" / "items").is_dir())  # state lives in the main checkout
            r = sh(sys.executable, str(ERGON), "check", cwd=root, env=env, check=False)
            self.assertIn("ergon init", r.stderr)  # main checkout has no config yet


class TestVerifyIsOneCommand(Project):
    """T-531: `verify` is one shell string; a list with shell=True would run only its first item."""
    config = """
        verify = "true"
    """

    def _set_verify(self, tid, lines):
        f = self.task_file(tid)
        f.write_text(re.sub(r"^(verify:.*\n)?(?=tier:)", lines, f.read_text(), count=1, flags=re.M))

    def test_check_refuses_flow_and_block_lists(self):
        self.ergon("new", "task", "A", "--tier", "sonnet")
        self.ergon("new", "task", "B", "--tier", "sonnet")
        self._set_verify("T-001", "verify: [make lint, make test]\n")
        self._set_verify("T-002", "verify:\n- make lint\n- make test\n")
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 1)
        for tid in ("T-001", "T-002"):
            self.assertRegex(r.stdout, rf"{tid}.*verify: is one shell command.*`&&`")

    def test_a_gate_handed_a_list_fails_naming_the_field(self):
        with mock.patch.object(ergon.weakening._history, "record"):
            why = ergon.weakening._run_gate({"id": "T-9"}, Path("."), "runtime", ["true", "true"], None)
        self.assertIn("isn't one shell command", why)

    def test_config_refuses_a_list(self):
        write_config(self.root, 'verify = ["true", "true"]\n')
        r = self.ergon("check", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("verify is one shell command", r.stdout + r.stderr)


class TestGateJobs(Project):
    """T-902: [gates] jobs is a whole number of at least 1."""

    def check(self, value):
        write_config(self.root, f"[gates]\njobs = {value}\n")
        return self.ergon("check", check=False)

    def test_refuses_what_is_not_a_whole_number_of_at_least_1(self):
        for value in ("0", "-1", "1.5", '"2"', "true"):
            r = self.check(value)
            self.assertNotEqual(r.returncode, 0, value)
            self.assertIn("[gates] jobs is a whole number, 1 or more", r.stdout + r.stderr, value)

    def test_takes_a_whole_number(self):
        r = self.check("2")
        self.assertNotIn("[gates]", r.stdout + r.stderr)


class TestTierSettings(Project):
    def test_defaults_aliases_and_literal_models(self):
        from ergon import config, runner
        tables = ergon.mini_toml('[tiers.haiku]\nmodel = "opus"\n[tiers.medium]\ncli = "claude"\n[tiers.hard]\n')
        with mock.patch.object(config, "TIER_SETTINGS", config.tier_settings(tables["tiers"])):
            self.assertEqual(runner.resolve("easy"), runner.Route("claude", "opus"))
            self.assertEqual(runner.resolve("medium", fallback="custom").model, "custom")
            self.assertEqual(runner.resolve("hard").model, "opus")
        with mock.patch.object(config, "TIER_SETTINGS", {}):
            self.assertEqual(runner.resolve("easy"), runner.Route("claude", "haiku"))

    def test_models_tables_replace_the_family_and_mini_toml_reads_them(self):  # T-858
        from ergon import config, runner
        text = '[tiers.hard]\ncli = "codex"\n[models.claude]\nhard = "fable"\n[models.codex]\nhard = "astra"\nsonnet = "gpt-6.1-terra"\n'
        tables = ergon.mini_toml(text)
        self.assertEqual(tables["models"], {"claude": {"hard": "fable"}, "codex": {"hard": "astra", "sonnet": "gpt-6.1-terra"}})
        try:
            import tomllib
        except ModuleNotFoundError:
            pass
        else:
            self.assertEqual(tables, tomllib.loads(text))
        models = config.model_settings(tables["models"])
        self.assertEqual(models, {"claude": {"hard": "fable"}, "codex": {"hard": "astra", "medium": "gpt-6.1-terra"}})
        with mock.patch.object(config, "TIER_SETTINGS", config.tier_settings(tables["tiers"])), \
                mock.patch.object(config, "MODELS", models):
            self.assertEqual(runner.resolve("hard", fallback="opus"), runner.Route("codex", "astra"))
            self.assertEqual(runner.resolve("medium", fallback="opus"), runner.Route("claude", "opus"))
        write_config(self.root, text)
        with mock.patch.dict(sys.modules, {"tomllib": None}):  # Python before 3.11: mini_toml reads it
            self.assertEqual(config.read_config(self.root / ".ergon/config.toml")["models"], tables["models"])

    def test_helpers_table_sets_tiers_and_mini_toml_reads_it(self):  # T-855
        from ergon import config, runner
        text = '[helpers]\narch = "hard"\nrestate = "sonnet"\n[tiers.hard]\ncli = "codex"\n'
        tables = ergon.mini_toml(text)
        self.assertEqual(tables["helpers"], {"arch": "hard", "restate": "sonnet"})
        write_config(self.root, text)
        with mock.patch.dict(sys.modules, {"tomllib": None}):  # Python before 3.11: mini_toml reads it
            self.assertEqual(config.read_config(self.root / ".ergon/config.toml")["helpers"], tables["helpers"])
        helpers = config.helper_settings(tables["helpers"])
        self.assertEqual((helpers["arch"], helpers["restate"], helpers["grade"]), ("hard", "medium", "medium"))
        with mock.patch.object(config, "HELPERS", helpers), \
                mock.patch.object(config, "TIER_SETTINGS", config.tier_settings(tables["tiers"])):
            self.assertEqual(runner.helper_route("arch"), runner.Route("codex", "sol"))
            self.assertEqual(runner.helper_route("arch", model="x"), runner.Route("codex", "x"))  # --model still wins
            # an agent file's model counts only while the helper keeps its default tier
            self.assertEqual(runner.helper_route("grade", fallback="sonnet-file"), runner.Route("claude", "sonnet-file"))
            self.assertEqual(runner.helper_route("restate", fallback="haiku-file"), runner.Route("claude", "sonnet"))

    def test_invalid_config_stops_before_launch(self):
        for text, expected in (
            ('[tiers.easy]\n[tiers.haiku]\n', ("tiers.easy", "tiers.haiku")),
            ('[tiers.human]', ("easy", "medium", "hard")),
            ('[tiers.missing]', ("easy", "medium", "hard")),
            ('[tiers.medium]\ncli = "other"', ("other", "claude")),
            ('[tiers.medium]\ncommand = "exec"', ("cli", "model")),
            ('[tiers.medium]\nmodel = 1', ("model",)),
            ('[models.gemini]\nhard = "x"', ("models.gemini", "claude", "codex")),
            ('[models.codex]\nhuman = "astra"', ("models.codex", "human", "easy")),
            ('[models.codex]\nhard = "-x"', ("models.codex", "hard", "model name")),
            ('[models.claude]\nopus = "a"\nhard = "b"', ("models.claude", "hard", "each once")),
            ('[helpers]\nbogus = "easy"', ("[helpers] bogus", "intent", "restate", "diagnose")),  # T-855
            ('[helpers]\narch = "human"', ("[helpers] arch", "human", "easy, medium, hard")),
            ('[helpers]\narch = "codex/gpt-6.2-sol"', ("[helpers] arch", "codex/gpt-6.2-sol", "easy, medium, hard")),
            ('providers = []', ("providers", "claude, codex")),  # T-859
            ('providers = ["claude", "claude"]', ("providers", "twice", "claude, codex")),
            ('providers = ["claude", "gemini"]', ("providers", "'gemini'", "claude, codex")),
            ('providers = ["codex"]\n[tiers.hard]\nmodel = "opus"', ("[tiers.hard]", "model without cli", "claude, codex")),
        ):
            write_config(self.root, text)
            r = self.ergon("dispatch", "--dry-run", check=False)
            self.assertNotEqual(r.returncode, 0)
            for word in (".ergon/config.toml", *expected):
                self.assertIn(word, r.stderr)

    def test_providers_line_reads_and_moves_the_default_cli(self):  # T-859
        from ergon import config, runner
        text = 'providers = ["codex", "claude"]\n[tiers.hard]\ncli = "claude"\nmodel = "fable"\n'
        tables = ergon.mini_toml(text)
        self.assertEqual(config.provider_list(tables["providers"]), ["codex", "claude"])
        self.assertEqual(config.provider_list(None), [])
        with mock.patch.object(config, "PROVIDERS", ["codex"]), \
                mock.patch.object(config, "TIER_SETTINGS", config.tier_settings(tables["tiers"], ["codex"])):
            self.assertEqual(runner.resolve("hard"), runner.Route("claude", "fable"))  # cli pins the tier
            self.assertEqual(runner.resolve("easy"), runner.Route("codex", "luna"))

    def test_init_template_lists_both_providers(self):  # T-862
        from ergon import config
        tables = ergon.mini_toml(ergon.CONFIG_TEMPLATE)
        self.assertEqual(config.provider_list(tables.get("providers")), ["claude", "codex"])
        write_config(self.root, ergon.CONFIG_TEMPLATE)
        self.ergon("dispatch", "--dry-run")  # the written config loads

    def test_prep_distinguishes_explicit_default_from_omitted_model(self):
        env = clean_env(PATH=grade_bin(self.tmp.name), GRADE_TMP=self.tmp.name, GRADE_RANK="T-001,T-002")
        write_config(self.root, 'prep = ["grade"]\n[tiers.sonnet]\nmodel = "custom"\n')
        for title in ("A", "B"):
            self.ergon("new", "task", title, "--tier", "easy")
        # --model sonnet launches the exact model the lookup lists for the alias (T-858)
        for flags, want in (([], "custom"), (["--model", "sonnet"], "claude-sonnet-5-5")):
            self.ergon("prep", *flags, env=env)
            argv = json.loads((Path(self.tmp.name) / "grade-argv.json").read_text())
            self.assertEqual(argv[argv.index("--model") + 1], want)
            if not flags:
                self.ergon("set", "T-001", "title=Changed")


class TestDispatchModels(DispatchProject):
    def test_worker_and_reviewer_use_distinct_models(self):
        folder = self.root / ".ergon" / "agents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "task-easy.md").write_text("---\ndescription: worker\nmodel: project\n---\nWork.")
        cfg = self.root / ".ergon/config.toml"
        original = 'review = ["easy"]\n' + cfg.read_text()
        self.ergon("new", "task", "Sample", "--tier", "easy")
        stamp(self.task_file("T-001"))
        cfg.write_text(original)
        dry = self.ergon("dispatch", "--dry-run").stdout
        # T-875: the exact model, as a launch names it; a name the lookup does not list stays as written
        self.assertIn("worker claude project, reviewer claude claude-sonnet-5-5", dry)
        cfg.write_text(original + '\n[tiers.haiku]\nmodel = "first"\n[tiers.medium]\nmodel = "second"\n')
        dry = self.ergon("dispatch", "--dry-run", "--escalate").stdout
        self.assertIn("worker claude first, reviewer claude second", dry)
        self.assertIn("worker claude second, reviewer claude claude-opus-5-5", dry)
        seen = Path(self.tmp.name) / "seen"
        self.ergon("dispatch", env=dict(self.env, FAKE_SEEN=str(seen)))
        self.assertEqual([json.loads(line)["model"] for line in seen.read_text().splitlines()], ["first", "second"])


class TestProjectPaths(Project):
    def test_new_worktree_keeps_trunk_clean(self):
        from ergon import config
        config.configure(self.root)
        self.assertEqual(config.WORKTREES, self.root / ".ergon" / "worktrees")
        self.assertEqual(config.AGENT_DIRS[0], self.root / ".ergon" / "agents")
        wt = config.WORKTREES / "T-001"
        sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(wt), cwd=self.root)
        self.assertTrue((wt / ".git").is_file())
        self.assertEqual(sh("git", "status", "--porcelain", cwd=self.root).stdout, "")

    def test_only_dot_ergon_agents_overrides_the_plugins_agents(self):
        from ergon import breakdown, config, diagnose, review, worker
        config.configure(self.root)
        self.assertEqual(config.WORKTREES, self.root / ".ergon" / "worktrees")
        names = ("task-easy", "task-breakdown", "task-diagnose", "task-review")
        read = lambda: [d["description"] for d in (worker.worker_agents()["task-easy"], breakdown.breakdown_agent(),
                                                   diagnose.agent(), review.review_agent())]
        plugin = read()
        for folder, description in ((".claude", "ignored"), (".ergon", "project")):
            (self.root / folder / "agents").mkdir(parents=True, exist_ok=True)
            for name in names:
                (self.root / folder / "agents" / f"{name}.md").write_text(f"---\ndescription: {description}\n---\nWork.")
            # .claude/agents was the old place: a file there changes nothing
            self.assertEqual(read(), plugin if folder == ".claude" else [description] * len(names))


class TestConfigureGitCalls(Project):
    """T-906: configure() starts at most two git processes in an unshared project, and finds the same
    checkouts, signing table and gitlinks as `git worktree list` and `git ls-files -s` say."""
    GITLINK = "d78645056b0e9a7e20d1de0a5116014799e40fab"

    def git_calls(self, start):
        from ergon import config
        with mock.patch("subprocess.Popen", wraps=subprocess.Popen) as popen:
            config.configure(start)
        return [c.args[0] for c in popen.call_args_list if c.args and c.args[0][0] == "git"]

    def ls_files_gitlinks(self, repo):
        out = sh("git", "ls-files", "-s", cwd=repo).stdout
        return [l.split("\t", 1)[1] for l in out.splitlines() if l.startswith("160000 ")]

    def test_two_git_processes_in_the_trunk_and_a_worktree(self):
        from ergon import config
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace("[signing]", "[old-signing]") + '\n[signing]\napprovers = ".ergon/keys"\n')
        sh("git", "commit", "-qam", "signing", cwd=self.root)
        wt = self.root / ".ergon" / "worktrees" / "T-001"
        sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(wt), cwd=self.root)
        write_config(wt, cfg.read_text().replace("[signing]", "[unsigned]"))
        for start, repo in ((self.root, self.root), (wt, wt)):
            calls = self.git_calls(start)
            self.assertLessEqual(len(calls), 2, calls)
            self.assertEqual((config.REPO, config.HOME), (repo, self.root))
            self.assertEqual(config.SIGNING, {"approvers": ".ergon/keys"})  # the trunk's committed table counts
            self.assertEqual(config.GITLINKS, {})

    def test_main_checkout_is_what_worktree_list_says(self):
        from ergon import config
        sep = Path(self.tmp.name).resolve() / "sep"
        sh("git", "init", "-q", "-b", "main", "--separate-git-dir", str(sep / "repo.git"), str(sep / "wt"), cwd=self.root)
        wt = self.root / ".ergon" / "worktrees" / "T-001"
        sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(wt), cwd=self.root)
        (wt / "sub").mkdir()
        for start in (self.root, wt, wt / "sub", sep / "wt"):
            listed = sh("git", "worktree", "list", "--porcelain", cwd=start).stdout.splitlines()[0]
            top = sh("git", "rev-parse", "--show-toplevel", cwd=start).stdout.strip()
            self.assertEqual(config.git_toplevels(start), (Path(top), Path(listed[len("worktree "):])))

    def test_gitlinks_read_from_the_index_match_ls_files(self):
        from ergon import config
        (self.root / "a b").mkdir()
        (self.root / "a b" / "f").write_text("x")
        sh("git", "add", "a b", cwd=self.root)
        for path in ("lib/nest", "a b/deep", "zz"):
            sh("git", "update-index", "--add", "--cacheinfo", f"160000,{self.GITLINK},{path}", cwd=self.root)
        want = self.ls_files_gitlinks(self.root)
        self.assertEqual(sorted(want), ["a b/deep", "lib/nest", "zz"])
        for version in ("2", "3", "4"):
            sh("git", "update-index", "--index-version", version, cwd=self.root)
            self.assertEqual(config.index_gitlinks(self.root), want, version)
        sh("git", "update-index", "--add", "--cacheinfo", f"160000,{self.GITLINK},ü", cwd=self.root)
        self.assertIsNone(config.index_gitlinks(self.root))  # ls-files quotes this path: git reads it
        sh("git", "update-index", "--force-remove", "ü", cwd=self.root)
        sh("git", "update-index", "--split-index", cwd=self.root)
        self.assertIsNone(config.index_gitlinks(self.root))  # a split index: git reads it
        self.assertEqual(config.gitlink_paths(self.root), want)
        sh("git", "update-index", "--no-split-index", cwd=self.root)
        config.configure(self.root)
        self.assertEqual(config.GITLINKS, dict.fromkeys(want, "missing"))
