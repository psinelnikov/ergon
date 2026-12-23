"""The relative links in docs/dispatch.md and docs/commands.md must point to a file and an anchor that exist (T-877)."""
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKED = [ROOT / "docs" / "dispatch.md", ROOT / "docs" / "commands.md"]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def slug(heading):
    """The GitHub anchor for a heading: lowercase, no punctuation, spaces to hyphens."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def anchors(path):
    """The anchors of every heading in a Markdown file."""
    heads = re.findall(r"^#+\s+(.*)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    return {slug(h) for h in heads}


def broken_links(doc):
    """Each relative link in doc whose file or anchor is missing, as a message."""
    bad = []
    for target in LINK.findall(doc.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        name, _, anchor = target.partition("#")
        dest = (doc.parent / name) if name else doc
        if not dest.exists():
            bad.append(f"{doc.name}: {target} (no such file)")
        elif anchor and dest.suffix == ".md" and anchor not in anchors(dest):
            bad.append(f"{doc.name}: {target} (no such anchor)")
    return bad


class TestDocLinks(unittest.TestCase):
    def test_checked_docs_have_no_broken_links(self):
        for doc in CHECKED:
            with self.subTest(doc=doc.name):
                self.assertEqual(broken_links(doc), [])

    def test_missing_file_and_anchor_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "target.md").write_text("# Real Heading\n", encoding="utf-8")
            doc = tmp / "doc.md"
            doc.write_text(
                "[ok](target.md#real-heading) [gone](nope.md) [anchor](target.md#missing)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                broken_links(doc),
                ["doc.md: nope.md (no such file)", "doc.md: target.md#missing (no such anchor)"],
            )


if __name__ == "__main__":
    unittest.main()
