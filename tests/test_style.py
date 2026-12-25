"""The writing style check (T-668): what ergon/style.py reads, splits, counts and flags."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import Project, sh  # noqa: E402
from ergon import style as S  # noqa: E402


def say(n, first="Word", end="."):
    """A sentence of n words."""
    return " ".join([first] + ["word"] * (n - 1)) + end


def kinds(flags):
    return [f.kind for f in flags]


class TestMarkdown(unittest.TestCase):
    def test_sentence_limit(self):
        self.assertEqual(S.check_markdown(say(25)), [])
        self.assertEqual(S.check_markdown("Short one.\n" + say(26)), [S.Flag(2, "sentence", "26 words")])
        self.assertEqual(kinds(S.check_markdown(say(11), max_words=10)), ["sentence"])

    def test_paragraph_limit(self):
        self.assertEqual(S.check_markdown(" ".join([say(2)] * 6)), [])
        for text in (" ".join([say(2)] * 7), "- " + " ".join([say(2)] * 7)):
            self.assertEqual(S.check_markdown(text), [S.Flag(1, "paragraph", "7 sentences")])
        self.assertEqual(S.check_markdown(" ".join([say(2)] * 4) + "\n\n" + " ".join([say(2)] * 4)), [])

    def test_nested_parentheses(self):
        self.assertEqual(S.check_markdown("One (two (three) four) five."), [S.Flag(1, "parens", "")])
        for text in ("One (two) and (three).", "1) one (two) 2) three", "Run `f(g(x))` (now).",
                     "See (the [page](../a.md#x)) now.", "See (https://x.org/a_(b)) now."):
            self.assertEqual(S.check_markdown(text), [], text)

    def test_skipped_parts(self):
        long = say(40)
        for text in (f"---\ntitle: {long}\n---\nShort.", f"```\n{long}\n```", f"  ~~~~\n{long}\n~~~\n{long}\n  ~~~~",
                     f"| {long} |\n|---|\n| {long} |", f"{long[:-1]} | b\n---|---\n{long} | c",
                     say(25)[:-1] + " https://x.org/a/b?c=1."):
            self.assertEqual(S.check_markdown(text), [], text)
        self.assertEqual(kinds(S.check_markdown(f"```\ncode\n```\n{long}")), ["sentence"])

    def test_the_next_word_does_not_matter(self):
        for first in ("ergon", "`code`", "3", '"Quoted'):
            self.assertEqual(S.check_markdown(say(20) + " " + say(20, first)), [], first)

    def test_abbreviations_do_not_end_a_sentence(self):
        for abbreviation in ("e.g.", "i.e.", "etc.", "vs.", "cf.", "(e.g."):
            text = f"{say(13, end='')} {abbreviation} {say(13)}"
            self.assertEqual(kinds(S.check_markdown(text)), ["sentence"], abbreviation)

    def test_closers_stay_with_their_sentence(self):
        for closer in ('"', ")", "”", "**", ".)"):
            self.assertEqual(S.check_markdown(f"{say(20)}{closer} {say(20)}"), [], closer)

    def test_list_items_and_headings_without_a_period(self):
        items = "\n".join(f"{mark} {say(20, end='')}" for mark in ("-", "*", "1.", "- [ ]"))
        self.assertEqual(S.check_markdown(items), [])
        self.assertEqual(S.check_markdown(f"# {say(20, end='')}\n{say(20)}"), [])
        self.assertEqual(kinds(S.check_markdown(f"# {say(14)} {say(14)}")), ["sentence"])
        self.assertEqual(kinds(S.check_markdown(f"- {say(13, end='')}\n  {say(13)}")), ["sentence"])

    def test_a_code_span_is_one_word(self):
        self.assertEqual(S.check_markdown(say(24, end="") + " `a. b (c (d)) e`."), [])
        self.assertEqual(kinds(S.check_markdown(say(25, end="") + " `a b`.")), ["sentence"])


class TestPython(unittest.TestCase):
    def test_comments_docstrings_and_strings_are_read(self):
        long = say(30)
        for source in (f"# {long}\n", f'"""{long}"""\n', f'def f():\n    """{long}"""\n', f"x = {long!r}\n",
                       f"x = f{long!r}\n", f"x = ({say(15, end=' ')!r}\n     {say(15)!r})\n",
                       f"x = 1  # {long}\n", f"# {say(15, end='')}\n# {say(15)}\n"):
            self.assertEqual(kinds(S.check_python(source)), ["sentence"], source)

    def test_lines(self):
        source = f'x = 1\n\ndef f():\n    """Short.\n\n    {say(30)}\n    """\n# {say(30)}\n'
        self.assertEqual([f.line for f in S.check_python(source)], [6, 8])

    def test_placeholders_count_as_one_word(self):
        self.assertEqual(S.check_python(f'x = f"{say(24, end="")} {{a.b(c, d) + e}}."\n'), [])
        self.assertEqual(kinds(S.check_python(f'x = f"{say(25, end="")} {{a}}."\n')), ["sentence"])

    def test_raw_and_short_strings_are_not_read(self):
        long = say(30)
        for source in (f'x = r"{long}"\n', f'x = rf"{long}"\n', f'x = ("a " r"{long}")\n', 'x = "a (b (c))"\n'):
            self.assertEqual(S.check_python(source), [], source)
        self.assertEqual(kinds(S.check_python('x = "a b (c (d))"\n')), ["parens"])

    def test_a_file_that_does_not_parse_is_skipped(self):
        self.assertEqual(S.check_python(f'# {say(30)}\nx = "open\n'), [])


ITEM = "---\nid: {id}\ntitle: t\ntier: sonnet\nstatus: {status}\n---\n## What\n{text}\n"


class TestCheck(Project):
    def build_template(self, root):
        long = say(30)
        (root / ".gitignore").write_text("tasks/\n")
        (root / "doc.md").write_text(f"{long}\n\n{' '.join([say(2)] * 7)}\n\nOne (two (three)).\n")
        (root / "code.py").write_text(f"# {long}\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_x.py").write_text(f"# {long}\n")
        sh("git", "add", "-A", cwd=root)
        sh("git", "commit", "-qm", "files", cwd=root)
        (root / "untracked.md").write_text(long)
        for n, status in enumerate(("proposed", "done", "dropped"), 1):
            path = root / ".ergon/tasks" / "items" / f"T-00{n}-{status}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(ITEM.format(id=f"T-00{n}", status=status, text=long))
        for n, status in enumerate(("open", "done"), 1):
            path = root / ".ergon/tasks" / "epics" / f"E-00{n}-{status}" / "EPIC.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"---\nid: E-00{n}\ntitle: e\nstatus: {status}\n---\n## Why\n{long}\n")

    def configure_style(self, table):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + table)

    def test_listing_needs_no_table(self):
        r = self.ergon("check", "--style", check=False)
        for line in ("code.py:1: long sentence (30 words)", "doc.md:1: long sentence (30 words)",
                     "doc.md:3: long paragraph (7 sentences)", "doc.md:5: nested parenthesis",
                     ".ergon/tasks/items/T-001-proposed.md:8: long sentence (30 words)",
                     ".ergon/tasks/epics/E-001-open/EPIC.md:7: long sentence (30 words)"):
            self.assertIn(line, r.stdout)
        for name in ("test_x", "untracked", "T-002", "T-003", "E-002"):
            self.assertNotIn(f"{name}", "".join(l for l in r.stdout.splitlines() if ": long " in l))
        self.assertIn("style: 4 files; 4 long sentences, 1 long paragraph, 1 nested parenthesis", r.stdout)

    def test_the_table_turns_on_one_summary_line(self):
        before = self.ergon("check", check=False)
        self.assertNotIn("style:", before.stdout)
        self.configure_style("\n[style]\nmax_words = 25\n")
        after = self.ergon("check", check=False)
        self.assertEqual(after.returncode, before.returncode)
        added = [l for l in after.stdout.splitlines() if l not in before.stdout.splitlines()]
        self.assertEqual(added, ["style: 4 files; 4 long sentences, 1 long paragraph, 1 nested parenthesis; "
                                 "run ergon check --style"])

    def test_max_words(self):
        self.configure_style("\n[style]\nmax_words = 40\n")
        self.assertIn(" 0 long sentences", self.ergon("check", check=False).stdout)
        self.configure_style("oops = 1\n")
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace("= 40", '= "many"'))
        r = self.ergon("check", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("max_words", r.stderr)


if __name__ == "__main__":
    unittest.main()
