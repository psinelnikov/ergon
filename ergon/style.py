"""The writing style check (T-668): long sentences, long paragraphs and nested parentheses.

It reads tracked Markdown, tracked Python outside `tests/`, and open task and epic files.
Its flags are warnings. They never make `ergon check` fail.

What the parsing relies on, so that a run gives the same result every time:
- A block is a paragraph, a list item or a heading. No sentence crosses a block.
- A mask keeps the length of the text it hides, so an offset still names its line.
- A word is a run of non-space characters with a letter or a digit in it. A lone dash is no word.
"""
import ast
import bisect
import io
import re
import tokenize
import warnings
from collections import namedtuple

from . import config as _config
from . import gitops as _gitops
from . import tasks as _tasks

MAX_WORDS = 25
MAX_SENTENCES = 6
MIN_STRING_WORDS = 4
CLOSED = ("done", "dropped")
KINDS = (("sentence", "long sentence", "long sentences"),
         ("paragraph", "long paragraph", "long paragraphs"),
         ("parens", "nested parenthesis", "nested parentheses"))

Flag = namedtuple("Flag", "line kind detail")

FENCE = re.compile(r"\s*(`{3,}(?=[^`]*$)|~{3,})")
HEADING = re.compile(r"\s{0,3}#{1,6}(?:\s+|$)")
RULE = re.compile(r"\s*(?:([-*_])(?:\s*\1){2,}|=+)\s*$")
DELIMITER = re.compile(r"\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*$|\s*\|?\s*:?-+:?\s*\|\s*$")
REFERENCE = re.compile(r"\s{0,3}\[[^\]]+\]:\s+\S+\s*$")
ITEM = re.compile(r"\s*(?:[-*+]|\d{1,3}[.)])\s+(?:\[[ xX]\]\s+)?")
CODE = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
LINK = re.compile(r"\]\((?:[^()\s]|\([^()\s]*\))*(?:\s+\"[^\"]*\")?\)")
URL = re.compile(r"<?\b(?:https?|ftp|ssh|file)://[^\s<>]*[^\s<>.,;:!?'\"()\[\]*_]>?")
END = re.compile(r"[.!?]+[\"'”’)\]*_]*(?=\s|$)")
ABBREVIATION = re.compile(r"(?<![\w.])(?:e\.g|i\.e|etc|vs|cf)\.\W*$", re.I)


def words(text):
    return sum(any(c.isalnum() for c in token) for token in text.split())


def mask(text):
    """`text` with each code span as one word, and with link targets and URLs blanked."""
    text = CODE.sub(lambda m: "c" * len(m.group()), text)
    text = LINK.sub(lambda m: "]" + " " * (len(m.group()) - 1), text)
    return URL.sub(lambda m: " " * len(m.group()), text)


def blocks(lines):
    """(is a heading, [(line number, text)]) for each block of Markdown `lines`, given as
    (line number, text). Fenced code and tables are left out."""
    buf, fence, table = [], "", False
    for n, line in lines:
        line = re.sub(r"^\s{0,3}(?:>\s?)+", "", line)
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            continue
        if table and "|" in line:
            continue
        table = False
        opening = FENCE.match(line)
        heading = HEADING.match(line)
        item = ITEM.match(line)
        delimiter = "|" in line and DELIMITER.match(line)
        if delimiter and buf:
            buf.pop()  # the header row of a table with no leading pipe
        if (opening or heading or item or delimiter or not line.strip() or RULE.match(line)
                or line.lstrip().startswith("|") or REFERENCE.match(line)):
            if buf:
                yield False, buf
                buf = []
        if opening:
            fence = opening.group(1)
        elif delimiter:
            table = True
        elif heading:
            yield True, [(n, line[heading.end():])]
        elif RULE.match(line) or line.lstrip().startswith("|") or REFERENCE.match(line):
            continue
        elif item:
            buf.append((n, line[item.end():]))
        elif line.strip():
            buf.append((n, line))
    if buf:
        yield False, buf


def check_block(heading, lines, max_words):
    """The flags of one block."""
    starts, parts, size = [], [], 0
    for n, line in lines:
        starts.append(size)
        parts.append(line.strip())
        size += len(parts[-1]) + 1
    text = mask(" ".join(parts))

    def line_of(offset):
        return lines[bisect.bisect_right(starts, offset) - 1][0]

    ends = [] if heading else [m.end() for m in END.finditer(text)
                               if not ABBREVIATION.search(text[max(0, m.start() - 8):m.end()])]
    flags, sentences, begin = [], 0, 0
    for end in ends + [len(text)]:
        sentence, offset, begin = text[begin:end], begin, end
        count = words(sentence)
        if not count:
            continue
        sentences += 1
        if count > max_words:
            flags.append(Flag(line_of(offset + len(sentence) - len(sentence.lstrip())),
                              "sentence", f"{count} words"))
    if sentences > MAX_SENTENCES:
        flags.append(Flag(lines[0][0], "paragraph", f"{sentences} sentences"))
    opened, pairs = [], []
    for i, char in enumerate(text):
        if char == "(":
            opened.append(i)
        elif char == ")" and opened:  # an unmatched parenthesis, as in `1)`, opens no nesting
            pairs.append((opened.pop(), i))
    outer_end = -1
    for start, end in sorted(pairs):
        if end < outer_end:
            flags.append(Flag(line_of(start), "parens", ""))
        outer_end = max(outer_end, end)
    return flags


def check_lines(lines, max_words):
    return [f for heading, block in blocks(lines) for f in check_block(heading, block, max_words)]


def check_markdown(text, max_words=MAX_WORDS):
    """The flags of a Markdown file's text, front matter left out."""
    lines = text.split("\n")
    skip = 0
    if lines[0].rstrip() == "---":
        skip = next((i + 1 for i in range(1, len(lines)) if lines[i].rstrip() == "---"), 0)
    return check_lines(list(enumerate(lines, 1))[skip:], max_words)


def comment_blocks(source):
    """[(line number, text)] for each run of comments. A run is made of comments that have a
    line to themselves, on lines one after another. A comment after code is a run of its own."""
    run, own_line = [], False
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        n, col = token.start
        if n == 1 and token.string.startswith("#!"):
            continue
        alone = not token.line[:col].strip()
        if run and not (alone and own_line and run[-1][0] == n - 1):
            yield run
            run = []
        run.append((n, re.sub(r"^#+:? ?", "", token.string)))
        own_line = alone
    if run:
        yield run


def is_raw(literal):
    """Whether a part of this literal, which may join several strings, has an `r` prefix."""
    starts = (tokenize.STRING, getattr(tokenize, "FSTRING_START", None))
    return any(t.type in starts and "r" in re.match(r"[A-Za-z]*", t.string).group().lower()
               for t in tokenize.generate_tokens(io.StringIO(f"({literal})").readline))


def string_blocks(source):
    """[(line number, text)] for each string literal and f-string of MIN_STRING_WORDS words or
    more. Raw strings are left out. Only a triple-quoted string can give a later line than its
    first one."""
    raw_lines = [line.encode() for line in source.split("\n")]

    def segment(node):  # ast counts columns in bytes
        lines = raw_lines[node.lineno - 1:node.end_lineno]
        lines[-1] = lines[-1][:node.end_col_offset]
        lines[0] = lines[0][node.col_offset:]
        return b"\n".join(lines).decode()

    with warnings.catch_warnings():  # a scanned file's bad escape is not this command's to report
        warnings.simplefilter("ignore")
        stack = [ast.parse(source)]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.JoinedStr):  # its placeholders are not walked: each is one word
            text = "".join(v.value if isinstance(v, ast.Constant) else "X" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            stack.extend(ast.iter_child_nodes(node))
            continue
        if words(mask(text)) < MIN_STRING_WORDS:
            continue
        literal = segment(node)
        if is_raw(literal):
            continue
        triple = re.match(r"[A-Za-z]*(\"\"\"|''')", literal)
        yield [(node.lineno + (i if triple else 0), line) for i, line in enumerate(text.split("\n"))]


def check_python(source, max_words=MAX_WORDS):
    """The flags of a Python file's comments and strings, or none if it can't be parsed."""
    try:
        units = list(comment_blocks(source)) + list(string_blocks(source))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return []
    return sorted(f for unit in units for f in check_lines(unit, max_words))


def open_items():
    """The task and epic files that are not closed. They are read from the state folder,
    because git may ignore them."""
    for kind in (_config.ITEMS, _config.EPICS):
        for path in _tasks.files(kind):
            if _tasks.parse(path).get("status") not in CLOSED:
                yield path


def scan(max_words=MAX_WORDS):
    """[(path, flags)] for each file with a flag, sorted by path."""
    state = re.escape(_config.STATE.relative_to(_config.HOME).as_posix())
    item = re.compile(rf"{state}/(?:items/[^/]+|epics/[^/]+/(?:T-[^/]*|{re.escape(_config.EPIC_FILE[:-3])}))\.md$")
    found = {}
    tracked = _gitops.git("ls-files", "-z", "--", "*.md", "*.py", raw=True).split("\0")
    paths = [(name, _config.REPO / name) for name in tracked
             if name and not item.match(name) and not (name.endswith(".py") and name.startswith("tests/"))]
    paths += [(p.relative_to(_config.HOME).as_posix(), p) for p in open_items()]
    for name, path in paths:
        if path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # deleted from the working tree, or not text
            continue
        flags = (check_python if name.endswith(".py") else check_markdown)(text, max_words)
        if flags:
            found[name] = sorted(flags)
    return sorted(found.items())


def summary(found):
    counts = []
    for kind, one, many in KINDS:
        n = sum(f.kind == kind for _, flags in found for f in flags)
        counts.append(f"{n:,} {one if n == 1 else many}")
    files = "1 file" if len(found) == 1 else f"{len(found):,} files"
    return f"style: {files}; {', '.join(counts)}"


def report(listing):
    """Print each flag if `listing`, else one line that counts them all."""
    table = _config.CFG.get("style", {})
    max_words = table.get("max_words", MAX_WORDS) if isinstance(table, dict) else None
    if type(max_words) is not int or max_words < 1:
        raise SystemExit(f"{_config.CONFIG_FILE}: [style] max_words must be a whole number above 0")
    found = scan(max_words)
    if not listing:
        print(f"{summary(found)}; run ergon check --style")
        return
    names = {kind: one for kind, one, _ in KINDS}
    for name, flags in found:
        for f in flags:
            print(f"{name}:{f.line}: {names[f.kind]}" + (f" ({f.detail})" if f.detail else ""))
    print(summary(found))
