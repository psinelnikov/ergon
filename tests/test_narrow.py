"""`ergon narrow "<idea>"` (T-659): yes/no questions that cut the concept map's components down."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import fake_claude, Project, clean_env, history, own_map  # noqa: E402
from ergon import concepts as _concepts  # noqa: E402
from ergon import narrow as N  # noqa: E402
from ergon import tasks as T  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

MAP = """\
[[concern]]
id = "c"

[[component]]
id = "a.one"
concern = "c"
label = "First"
files = ["x/1.py"]
terms = ["one"]

[[component]]
id = "a.two"
concern = "c"
files = ["x/2.py"]
terms = ["two", "deux"]

[[component]]
id = "a.three"
concern = "c"
label = "Third"
files = ["x/3.py"]
terms = ["three"]
"""

FAKE_CLAUDE = r'''#!PYTHON
"""Stands in for `claude -p` under `ergon narrow`: appends each prompt to $NARROW_TMP/prompts and
replies with $NARROW_REPLY as the result text, or $NARROW_PARTS to the screen-part call (T-661)."""
import json, os, sys
prompt = sys.stdin.read()
with open(os.path.join(os.environ["NARROW_TMP"], "prompts"), "a") as f:
    f.write(prompt + "\0")
reply = os.environ["NARROW_PARTS" if "candidate parts" in prompt else "NARROW_REPLY"]
print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.01, "result": reply}))
'''


WEB = """
[[component]]
id = "ui.serve"
concern = "c"
label = "Web page"
files = ["x/web.py"]
terms = ["web"]
"""


def part(question, node):
    return {"question": question, "node": node}


PARTS = [part("Show a title?", {"type": "heading", "level": 2, "text": "Totals"}),
         part("Run a script?", {"type": "text", "text": "<script>alert(1)</script>"}),
         part("Show a chart?", {"type": "chart", "text": "x"}),
         part("Show a count?", {"type": "badge", "text": "42 open", "tone": "good"}),
         part("Show a list?", {"type": "list", "items": ["T-001 first"]})]


def q(text, *yes):
    return {"text": text, "yes": set(yes), "then": ""}


def cands(ids):
    return [(i, i.upper()) for i in ids]


def run(ids, questions, answers, cap=12):
    """narrow over the letters in `ids` with a fixed question set and scripted answers."""
    script = iter(answers)
    kept, answered, why = N.narrow(cands(ids), lambda *_: questions, lambda *_: next(script), cap)
    return "".join(i for i, _ in kept), [x["text"] for x, _ in answered], why


class TestEngine(unittest.TestCase):
    def test_asks_the_closest_to_half_split(self):
        questions = [q("one", "a"), q("all", *"abcdef"), q("half", *"abc"), q("two", "a", "b")]
        self.assertEqual(N.pick(questions, set("abcdef"))["text"], "half")
        self.assertEqual(N.pick(questions, set("abcdef"), ["half"])["text"], "two")
        # measured on what remains, not on the yes-set's size
        self.assertEqual(N.pick(questions, set("adef"))["text"], "one")
        self.assertIsNone(N.pick([q("all", "a", "b"), q("none", "z")], {"a", "b"}))

    def test_dont_know_leaves_the_set_and_yes_no_cut_it(self):
        questions = [q("half", "a", "b"), q("a", "a"), q("b", "b")]
        kept, asked, _ = run("abcd", questions, ["don't know"], cap=1)
        self.assertEqual((kept, asked), ("abcd", ["half"]))
        self.assertEqual(run("abcd", questions, ["yes"], cap=1)[0], "ab")
        self.assertEqual(run("abcd", questions, ["no"], cap=1)[0], "cd")

    def test_stops_at_the_cap(self):
        questions = [q("ab", *"abcd"), q("a", "a", "b"), q("x", "a")]
        kept, asked, why = run("abcdefgh", questions, ["yes"] * 9, cap=2)
        self.assertEqual((kept, len(asked)), ("ab", 2))
        self.assertIn("cap", why)

    def test_stops_when_no_question_splits(self):
        kept, asked, why = run("abcd", [q("half", "a", "b")], ["yes"] * 9)
        self.assertEqual((kept, asked), ("ab", ["half"]))
        self.assertIn("splits", why)

    def test_one_left_draws_nothing_more(self):
        drawn = []
        N.narrow(cands("ab"), lambda *a: drawn.append(a) or [q("a", "a")], lambda *_: "yes", 12)
        self.assertEqual(len(drawn), 1)

    def test_stops_after_two_answers_in_a_row_with_no_shrink(self):
        questions = [q(f"q{n}", "a", "b") for n in range(5)] + [q("s", "a", "b", "c", "d")]
        kept, asked, why = run("abcdefgh", questions, ["don't know", "don't know", "yes"])
        self.assertEqual((kept, len(asked)), ("abcdefgh", 2))
        self.assertIn("in a row", why)
        # a shrink between them starts the count again
        kept, asked, _ = run("abcdefgh", [q(i, i) for i in "abcdefgh"], ["don't know", "no", "don't know", "don't know"])
        self.assertEqual((kept, len(asked)), ("acdefgh", 4))

    def test_draw_sees_what_is_left_and_what_was_answered(self):
        seen = []

        def draw(kept, answered):
            seen.append((len(kept), [(x["text"], a) for x, a in answered]))
            return [q("ab", "a", "b")] if not answered else [q("a", "a")]
        N.narrow(cands("abcd"), draw, lambda *_: "yes", 12)
        self.assertEqual(seen, [(4, []), (2, [("ab", "yes")])])

    def test_none_kept_says_so(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            N.show([])
        self.assertIn("No component is kept", out.getvalue())

    def test_unknown_ids_are_dropped(self):
        reply = json.dumps({"questions": [{"text": "Known?\x1b[2J", "yes": ["a", "nope", 3], "then": "it works"},
                                          {"text": "Unknown?", "yes": ["nope"]}]})
        self.assertEqual(N.questions_in(reply, {"a", "b"}),
                         [{"text": "Known?[2J", "yes": {"a"}, "then": "it works"}])

    def test_narrow_py_is_covered_by_the_map(self):
        cmap, errs = _concepts.read_map(own_map())
        self.assertEqual(errs, [])
        self.assertEqual(_concepts.uncovered(cmap, ["ergon/narrow.py"]), [])


class TestCommand(Project):
    def setUp(self):
        super().setUp()
        bindir = self.root.parent / "bin"
        bindir.mkdir()
        (bindir / "claude").write_text(fake_claude(FAKE_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}")))
        (bindir / "claude").chmod(0o755)
        self.log = self.root.parent / "prompts"
        self.env = clean_env(PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}", NARROW_TMP=str(self.root.parent),
                             ERGON_ASK_STDIN="1")
        self.reply([{"text": "Is it the first?", "yes": ["a.one", "gone"], "then": "x"}])

    def reply(self, questions):
        self.env["NARROW_REPLY"] = json.dumps({"questions": questions})

    def use_map(self):
        (self.root / ".ergon/concepts.toml").write_text(MAP)
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text('concepts = ".ergon/concepts.toml"\n' + cfg.read_text())

    def calls(self):
        return self.log.read_text().split("\0")[:-1] if self.log.exists() else []

    def narrow(self, answers="", *args, env=None):
        return self.ergon("narrow", "make it better", *args, check=False, env=env or self.env, inp=answers)

    def test_no_concept_map(self):
        r = self.narrow("y\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no concept map", r.stderr)
        self.assertNotIn("[y/n/?]", r.stdout)
        self.assertEqual(self.calls(), [])

    def test_refuses_without_a_person(self):
        self.use_map()
        piped = dict(self.env)
        del piped["ERGON_ASK_STDIN"]  # stdin is a pipe
        for env in (piped, dict(self.env, CLAUDECODE="1"), dict(self.env, AI_AGENT="1")):
            r = self.narrow("y\n", env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("refused", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_asks_and_prints_the_kept_components(self):
        self.use_map()
        r = self.narrow("maybe\nNO\ny\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("Is it the first? [y/n/?]"), 2)  # "maybe" asked again
        self.assertIn("Kept 2:\n  a.two  two, deux\n  a.three  Third\n", r.stdout)
        first, second = self.calls()
        self.assertRegex(first, r"<<<idea (\w+)>>>\nmake it better\n<<<end \1>>>")
        self.assertIn("a.one: First", first)
        self.assertNotIn("a.one: First", second)
        self.assertIn("- Is it the first? no", second)

    def test_cap(self):
        self.use_map()
        r = self.narrow("?\ny\n", "--max-questions", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Kept 3:", r.stdout)
        self.assertEqual(len(self.calls()), 1)

    def test_no_usable_question_shows_the_reply(self):
        self.use_map()
        self.reply([{"text": "Ghost?", "yes": ["not.there"]}])
        r = self.narrow("y\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no usable question", r.stderr)
        self.assertIn("not.there", r.stderr)
        self.assertNotIn("[y/n/?]", r.stdout)

    def test_answers_that_run_out_end_the_run(self):
        self.use_map()
        r = self.narrow("")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no answer", r.stderr)

    # ---------- filing (T-660) ----------

    QUESTIONS = [
        {"text": "Is it about counting?", "yes": ["a.one", "a.two", "x/evil.py"], "then": "counts are right",
         "files": ["x/evil.py"], "touches": ["x/evil.py"]},
        {"text": "Is it the first one?", "yes": ["a.one"], "then": "the first one changes"},
    ]

    def state(self):
        tasks = sorted((self.root / ".ergon/tasks").rglob("T-*.md"))
        epics = sorted((self.root / ".ergon/tasks").rglob("EPIC.md"))
        return tasks, epics

    def test_files_one_proposed_task_from_the_answers(self):
        self.use_map()
        self.reply(self.QUESTIONS)
        r = self.narrow("y\nn\n?\ny\n")  # yes, no, "?" is asked again for task-or-epic, yes
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("Can one worker finish this in one session? [y/n]"), 2)
        tasks, epics = self.state()
        self.assertEqual((len(tasks), epics), (1, []))
        self.assertIn(str(tasks[0].relative_to(self.root)), r.stdout)
        meta = T.parse(tasks[0])
        self.assertEqual((meta["status"], meta["tier"], meta["source"], meta["title"]),
                         ("proposed", "human", "narrow", "make it better"))
        self.assertFalse(meta["approved"])
        self.assertEqual(meta["touches"], ["x/2.py"])  # a.two alone is kept: yes, then "not the first"
        self.assertNotIn("evil", tasks[0].read_text())
        self.assertEqual(T.sections(meta["_body"], "done when").strip(), "- counts are right")
        what = T.sections(meta["_body"], "what")
        self.assertIn("Idea: make it better", what)
        self.assertIn("- a.two: two, deux", what)
        self.assertEqual(what.split("### Questions\n")[1].strip(),
                         "- Is it about counting? yes\n- Is it the first one? no\n"
                         "- Can one worker finish this in one session? yes")
        check = self.ergon("check", check=False)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        rows = [e for e in history(self.root) if e["event"] == "created"]
        self.assertEqual([(e["task"], e["by"]) for e in rows], [(meta["id"], "narrow")])

    def test_touches_are_the_kept_files_in_map_order(self):
        self.use_map()
        cmap = self.root / ".ergon/concepts.toml"
        cmap.write_text(cmap.read_text().replace('["x/2.py"]', '["x/2.py", "x/1.py"]'))
        self.reply(self.QUESTIONS[:1])
        r = self.narrow("y\ny\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(T.parse(self.state()[0][0])["touches"], ["x/1.py", "x/2.py"])

    def test_no_files_a_proposed_epic(self):
        self.use_map()
        self.reply(self.QUESTIONS)
        why = "Users get wrong totals and lose an hour checking them"
        r = self.narrow(f"y\nn\nn\n{why}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        tasks, epics = self.state()
        self.assertEqual((tasks, len(epics)), ([], 1))
        self.assertIn(str(epics[0].relative_to(self.root)), r.stdout)
        meta = T.parse(epics[0])
        self.assertEqual(meta["status"], "proposed")
        self.assertFalse(meta["approved"])
        body = meta["_body"]
        self.assertEqual(T.sections(body, "when it's done").strip(), "- counts are right")
        self.assertIn(why, T.sections(body, "why"))
        goal = T.sections(body, "goal")
        for text in ("Idea: make it better", "- a.two: two, deux", "Files:\n- x/2.py", "### Questions\n"
                     "- Is it about counting? yes\n- Is it the first one? no\n"
                     "- Can one worker finish this in one session? no"):
            self.assertIn(text, goal)
        check = self.ergon("check", check=False)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual([(e["epic"], e["by"]) for e in history(self.root) if e["event"] == "created"],
                         [(meta["id"], "narrow")])

    def test_nothing_kept_files_nothing(self):
        self.use_map()
        (self.root / ".ergon/concepts.toml").write_text('[[concern]]\nid = "c"\n')
        r = self.narrow("")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No component is kept", r.stdout)
        self.assertIn("Nothing filed", r.stdout)
        self.assertEqual(self.state(), ([], []))

    def test_title_with_a_line_break_is_refused(self):
        self.use_map()
        r = self.ergon("narrow", "one\ntwo", check=False, env=self.env, inp="y\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("one line", r.stderr)
        self.assertEqual((self.calls(), self.state()), ([], ([], [])))

    # ---------- wireframe (T-661) ----------

    def visual(self, answers, parts=PARTS, *args):
        """A run over MAP plus ui.serve that answers "is it the web page?" first."""
        self.use_map()
        (self.root / ".ergon/concepts.toml").write_text(MAP + WEB)
        self.reply([{"text": "Is it the web page?", "yes": ["ui.serve"], "then": "the page changes"}])
        self.env["NARROW_PARTS"] = json.dumps({"where": "/stats", "parts": parts})
        r = self.narrow(answers, *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def mocks(self):
        return sorted((self.root / ".ergon/tasks" / "runs" / "mock").glob("*"))

    def test_visible_work_asks_about_parts_and_writes_the_wireframe(self):
        r = self.visual("y\ny\nn\n?\n")
        self.assertNotIn(N.ONE_SESSION, r.stdout)  # always a task
        for text in ("2. Show a title?", "3. Show a count?", "4. Show a list?"):
            self.assertIn(text, r.stdout)
        self.assertNotIn("script?", r.stdout)
        self.assertNotIn("chart?", r.stdout)
        tasks, epics = self.state()
        self.assertEqual((len(tasks), epics), (1, []))
        meta = T.parse(tasks[0])
        self.assertEqual(T.sections(meta["_body"], "what").split("### Questions\n")[1].strip(),
                         "- Is it the web page? yes\n- Show a title? yes\n- Show a count? no\n"
                         "- Show a list? don't know")
        (path,) = self.mocks()
        self.assertIn(path.name, r.stdout)
        d = json.loads(path.read_text())
        self.assertEqual((d["task"], d["model"], d["cost"], d["format"]), (meta["id"], "narrow", 0.01, "layout/1"))
        self.assertEqual(d["body"], {"where": "/stats", "nodes": [PARTS[0]["node"], PARTS[4]["node"]]})
        # read it back as `ergon serve` does, in the project's own config
        code = ("import json, sys; from ergon import config; config.configure(None); "
                "from ergon import mock, serve, tasks; t = tasks.load(config.ITEMS)[sys.argv[1]]; "
                "name, d = mock.latest_mock(sys.argv[1]); "
                "print(json.dumps([name, mock.mock_valid(d, sys.argv[1]), mock.mock_stale(t, d), "
                "serve.task_page(sys.argv[1], 'n')]))")
        out = subprocess.run([sys.executable, "-c", code, meta["id"]], cwd=self.root, check=True, text=True,
                             capture_output=True, env=dict(self.env, PYTHONPATH=str(REPO)))
        name, valid, stale, page = json.loads(out.stdout)
        self.assertEqual((name, valid, stale), (path.name, True, False))
        shown = page.split("<h2>Planned result</h2>")[1]
        self.assertIn("<div class=mockbody>", shown)
        self.assertIn("Totals", shown)
        self.assertIn("T-001 first", shown)
        self.assertNotIn("42 open", shown)

    def test_no_part_kept_still_files_the_task(self):
        r = self.visual("y\nn\nn\nn\n")
        self.assertIn("no wireframe was drawn", r.stdout)
        self.assertEqual((len(self.state()[0]), self.mocks()), (1, []))

    def test_unusable_parts_reply_still_files_the_task(self):
        r = self.visual("y\n", parts=[])
        self.assertIn("no wireframe was drawn", r.stdout)
        self.assertEqual((len(self.state()[0]), self.mocks()), (1, []))

    def test_parts_stop_at_the_question_cap(self):
        r = self.visual("y\ny\n", PARTS, "--max-questions", "1")
        self.assertNotIn("Show a count?", r.stdout)
        self.assertEqual(len(json.loads(self.mocks()[0].read_text())["body"]["nodes"]), 1)

    def test_nothing_visible_asks_no_parts(self):
        self.use_map()
        self.reply(self.QUESTIONS[:1])
        r = self.narrow("y\ny\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c for c in self.calls() if "candidate parts" in c], [])
        self.assertIn(N.ONE_SESSION, r.stdout)
        self.assertEqual(self.mocks(), [])


if __name__ == "__main__":
    unittest.main()
