"""The diagrams of what a task or epic will change: the reply schema and the stored files (T-671).

A reply is {"change": false}, or {"change": true, "diagrams": [...]} with flowchart, state or
sequence diagrams (check_reply). Each file is <state>/runs/diagram/<ID>-<time>.json for a task
T-NNN or an epic E-NNN: {id, hash, generated, model, cost, format, change, diagrams}. A reply of
{"change": false} is stored with no diagrams. The newest valid file wins (latest_diagram).

Invariants:
- The schema is the only thing serve draws. Every field is listed, ids and enums are fixed, and
  free text is capped and holds no markup or script.
- Nothing in this module reads or writes a task or epic file. Callers pass the parsed items in.
- The module writes only inside <state>/runs/diagram. write refuses any other ID shape.
- The hash (diagram_hash) lives only in the runs file, never in the brief digest.
"""
import datetime
import hashlib
import json
import os
import re
import time

from . import concepts as _concepts
from . import config as _config
from . import mock as _mock
from . import serve as _serve
from . import tasks as _tasks

ITEM_ID = re.compile(r"[TE]-[0-9]+")
DIAGRAM_FILE = re.compile(r"([TE]-[0-9]+)-([0-9]{8}-[0-9]{6})\.json")
FORMAT = "diagram/1"  # bump it when check_reply changes shape
FILE_KEYS = {"id", "hash", "generated", "model", "cost", "format", "change", "diagrams"}

MARKS = ("unchanged", "added", "removed", "changed")
SHAPES = ("step", "decision", "start", "end")
NODE_ID = re.compile(r"[A-Za-z][\w-]{0,40}")
MAX_DIAGRAMS = 4
MAX_NODES = 40       # in one diagram, as the next three are
MAX_EDGES = 80
MAX_ACTORS = 10
MAX_MESSAGES = 60
MAX_TEXT = 200       # characters in one string
MAX_BYTES = 64_000   # the reply as JSON
# mock.UNSAFE only sees an event handler inside a tag, so a bare `onclick=` is refused here.
HANDLER = re.compile(r"\bon(click|dblclick|error|load|focus|blur|change|input|submit|toggle"
                     r"|(mouse|key|pointer|touch|drag|animation|transition)\w*)\s*=", re.I)

# kind: (the list whose items hold the ids, its cap, the list that links them, its cap)
KINDS = {
    "flowchart": ("nodes", MAX_NODES, "edges", MAX_EDGES),
    "state": ("nodes", MAX_NODES, "edges", MAX_EDGES),
    "sequence": ("actors", MAX_ACTORS, "messages", MAX_MESSAGES),
}
# (kind, list): (the fields each item must have, the fields it may have)
FIELDS = {
    ("flowchart", "nodes"): (("id", "text", "shape", "mark"), ()),
    ("flowchart", "edges"): (("from", "to", "mark"), ("text",)),
    ("state", "nodes"): (("id", "text", "mark"), ()),
    ("state", "edges"): (("from", "to", "mark"), ("text",)),
    ("sequence", "actors"): (("id", "text", "mark"), ()),
    ("sequence", "messages"): (("from", "to", "text", "mark"), ()),
}


def diagram_dir():
    return _config.RUNS / "diagram"


def check_reply(reply):
    """The problems with a diagram reply, one line each; [] when it holds."""
    if not isinstance(reply, dict):
        return ["the reply isn't a JSON object"]
    change = reply.get("change")
    if not isinstance(change, bool):
        return ["change: not true or false"]
    errs = []
    keys = {"change", "diagrams"} if change else {"change"}
    if set(reply) != keys:
        errs.append(f"the reply has keys {sorted(reply)}, not exactly {sorted(keys)}")

    def text(v, where):
        if not isinstance(v, str):
            errs.append(f"{where}: not a string")
        elif len(v) > MAX_TEXT:
            errs.append(f"{where}: over {MAX_TEXT} characters")
        elif bad := _mock.UNSAFE.search(v) or HANDLER.search(v):
            errs.append(f"{where}: holds markup or script ({bad[0]!r})")

    def fields(v, where, need, may=()):
        if not isinstance(v, dict):
            errs.append(f"{where}: not a JSON object")
            return False
        if extra := set(v) - set(need) - set(may):
            errs.append(f"{where}: unknown fields {sorted(extra)}")
        for k in need:
            if k not in v:
                errs.append(f"{where}: no {k}")
        return True

    def items(d, kind, name, cap, where):
        """(path, item) for each object of d[name], its fields, mark and text checked."""
        v = d.get(name)
        if not isinstance(v, list):
            errs.append(f"{where}.{name}: not a list")
            return
        if len(v) > cap:
            errs.append(f"{where}.{name}: over {cap} {name}")
        need, may = FIELDS[kind, name]
        for i, x in enumerate(v[:cap]):
            at = f"{where}.{name}[{i}]"
            if not fields(x, at, need, may):
                continue
            if "mark" in x and x["mark"] not in MARKS:
                errs.append(f"{at}.mark: {x['mark']!r} isn't one of {', '.join(MARKS)}")
            if "text" in x:
                text(x["text"], f"{at}.text")
            yield at, x

    def diagram(d, where):
        kind = d.get("kind") if isinstance(d, dict) else None
        if not isinstance(kind, str) or kind not in KINDS:
            errs.append(f"{where}.kind: {kind!r} isn't one of {', '.join(KINDS)}")
            return
        where = f"{where} ({kind})"
        name, cap, links, link_cap = KINDS[kind]
        fields(d, where, ("kind", "title", name, links))
        if "title" in d:
            text(d["title"], f"{where}.title")
        ids = set()
        for at, x in items(d, kind, name, cap, where):
            if "shape" in x and kind == "flowchart" and x["shape"] not in SHAPES:
                errs.append(f"{at}.shape: {x['shape']!r} isn't one of {', '.join(SHAPES)}")
            if "id" not in x:
                continue
            i = x["id"]
            if not isinstance(i, str) or not NODE_ID.fullmatch(i):
                errs.append(f"{at}.id: {i!r} isn't an id ({NODE_ID.pattern})")
            elif i in ids:
                errs.append(f"{at}.id: duplicate id {i!r}")
            else:
                ids.add(i)
        for at, x in items(d, kind, links, link_cap, where):
            for end in ("from", "to"):
                if end in x and (not isinstance(x[end], str) or x[end] not in ids):
                    errs.append(f"{at}.{end}: unknown id {x[end]!r}")

    if change:
        v = reply.get("diagrams")
        if not isinstance(v, list) or not v:
            errs.append(f"diagrams: not a list of 1 to {MAX_DIAGRAMS}")
        else:
            if len(v) > MAX_DIAGRAMS:
                errs.append(f"diagrams: over {MAX_DIAGRAMS} diagrams")
            for n, d in enumerate(v[:MAX_DIAGRAMS]):
                diagram(d, f"diagrams[{n}]")
    # surrogatepass: a lone surrogate from a \ud800 escape must not crash the size check
    if len(json.dumps(reply, ensure_ascii=False).encode("utf-8", "surrogatepass")) > MAX_BYTES:
        errs.append(f"the reply is over {MAX_BYTES} bytes as JSON")
    return errs


def diagram_valid(d, id):
    """True for a stored file of item `id`: exactly FILE_KEYS, this format and a reply that holds.
    A file with change false holds an empty diagrams list."""
    if not (isinstance(d, dict) and set(d) == FILE_KEYS and d["id"] == id
            and isinstance(d["hash"], str) and d["format"] == FORMAT):
        return False
    if d["change"] is False:
        return d["diagrams"] == []
    return not check_reply({"change": d["change"], "diagrams": d["diagrams"]})


def write(out, id):
    """Write the file `out` for item `id`, atomically, and return its path."""
    if not ITEM_ID.fullmatch(id):
        raise ValueError(f"{id!r} isn't a task or epic ID")
    folder = diagram_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stem = lambda: f"{id}-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
    path = folder / stem()
    while path.exists():
        time.sleep(1)
        path = folder / stem()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return path


def latest_diagram(id):
    """(file name, its data) for the newest valid diagram file of item `id`, or (None, None).
    Symlinks, other files and malformed JSON are skipped, as mock.latest_mock does."""
    try:
        names = sorted(n for n in os.listdir(diagram_dir())
                       if (m := DIAGRAM_FILE.fullmatch(n)) and m[1] == id)
    except OSError:
        return None, None
    for name in reversed(names):
        p = diagram_dir() / name
        try:
            if p.is_symlink() or not p.is_file():
                continue
            d = json.loads(p.read_text(errors="replace"))
        except (OSError, ValueError, RecursionError):
            continue
        if diagram_valid(d, id):
            return name, d
    return None, None


def diagram_hash(item, tasks):
    """What item's diagrams are drawn from. A task: serve.brief_hash. An epic: sha256 over its
    EPIC.md body and the brief_hash of each of its tasks that isn't dropped."""
    if not _tasks.is_epic(item):
        return _serve.brief_hash(item)
    doc = {"body": (item.get("_body") or "").strip(),
           "tasks": {t["id"]: _serve.brief_hash(t) for t in _concepts.epic_tasks(item["id"], tasks)}}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def diagram_stale(item, tasks, entry):
    """True if there's no entry, or what item's diagrams were drawn from changed since."""
    return not entry or entry.get("hash") != diagram_hash(item, tasks)
