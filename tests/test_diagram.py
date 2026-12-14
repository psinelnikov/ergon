"""ergon/diagram.py (T-671): the diagram reply schema, stored files, hash and staleness."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ergon import config as _config  # noqa: E402
from ergon import diagram as D  # noqa: E402
from ergon import tasks as _tasks  # noqa: E402

FLOW = {"kind": "flowchart", "title": "Dispatch",
        "nodes": [{"id": "a", "text": "Start", "shape": "start", "mark": "unchanged"},
                  {"id": "b-2", "text": "Onboarding = done?", "shape": "decision", "mark": "added"}],
        "edges": [{"from": "a", "to": "b-2", "mark": "added"},
                  {"from": "b-2", "to": "a", "mark": "removed", "text": "no"}]}
STATE = {"kind": "state", "title": "Status",
         "nodes": [{"id": "ready", "text": "ready", "mark": "unchanged"},
                   {"id": "doing", "text": "doing", "mark": "changed"}],
         "edges": [{"from": "ready", "to": "doing", "mark": "changed"}]}
SEQ = {"kind": "sequence", "title": "Review",
       "actors": [{"id": "human", "text": "Human", "mark": "unchanged"},
                  {"id": "serve", "text": "serve", "mark": "changed"}],
       "messages": [{"from": "human", "to": "serve", "text": "open /review", "mark": "added"}]}


def reply(*diagrams):
    return {"change": True, "diagrams": copy.deepcopy(list(diagrams))}


class TestCheckReply(unittest.TestCase):
    def refused(self, r, *words):
        errs = D.check_reply(r)
        self.assertTrue(any(all(w in e for w in words) for e in errs), f"{words} not in {errs}")

    def changed(self, diagram, edit, *words):
        r = reply(diagram)
        edit(r["diagrams"][0])
        self.refused(r, *words)

    def test_valid(self):
        for r in (reply(FLOW), reply(STATE), reply(SEQ), reply(FLOW, STATE, SEQ, FLOW), {"change": False}):
            self.assertEqual(D.check_reply(r), [])

    def test_reply_shape(self):
        self.refused([], "JSON object")
        self.refused({"change": 1, "diagrams": [FLOW]}, "change")
        self.refused({"change": False, "diagrams": []}, "keys")
        self.refused(dict(reply(FLOW), note="x"), "note")
        self.refused(reply(), "diagrams")
        self.refused({"change": True}, "diagrams")

    def test_unknown_key_kind_mark(self):
        self.changed(FLOW, lambda d: d.update(extra=1), "unknown", "extra")
        self.changed(FLOW, lambda d: d["nodes"][0].update(color="red"), "nodes[0]", "color")
        self.changed(STATE, lambda d: d["nodes"][0].update(shape="step"), "nodes[0]", "shape")
        self.changed(SEQ, lambda d: d.update(nodes=[]), "nodes")
        self.changed(FLOW, lambda d: d.update(kind="pie"), "kind", "pie")
        self.changed(FLOW, lambda d: d.update(kind=["x"]), "kind")
        self.changed(FLOW, lambda d: d["edges"][0].update(mark="new"), "edges[0].mark", "new")
        self.changed(SEQ, lambda d: d["actors"][0].update(mark=[]), "actors[0].mark")
        self.changed(FLOW, lambda d: d["nodes"][0].update(shape="oval"), "shape", "oval")

    def test_missing_field(self):
        self.changed(FLOW, lambda d: d["nodes"][0].pop("mark"), "nodes[0]", "no mark")
        self.changed(SEQ, lambda d: d["messages"][0].pop("text"), "messages[0]", "no text")
        self.changed(STATE, lambda d: d.pop("title"), "no title")

    def test_ids(self):
        self.changed(FLOW, lambda d: d["nodes"][1].update(id="a"), "duplicate", "'a'")
        self.changed(SEQ, lambda d: d["actors"][1].update(id="human"), "duplicate", "human")
        self.changed(FLOW, lambda d: d["edges"][0].update(to="zz"), "edges[0].to", "zz")
        self.changed(SEQ, lambda d: d["messages"][0].update({"from": []}), "messages[0].from")
        for bad in ("1a", "a b", "a" * 42, 3):
            self.changed(FLOW, lambda d: d["nodes"][0].update(id=bad), "nodes[0].id")

    def test_caps(self):
        def node(i):
            return {"id": f"n{i}", "text": "x", "mark": "added"}
        edge = {"from": "ready", "to": "doing", "mark": "added"}
        msg = SEQ["messages"][0]
        for diagram, name, cap, make in ((STATE, "nodes", 40, node), (STATE, "edges", 80, lambda i: edge),
                                         (SEQ, "actors", 10, node), (SEQ, "messages", 60, lambda i: msg)):
            d = copy.deepcopy(diagram)
            d[name] = d[name] + [make(i) for i in range(cap - len(d[name]))]
            self.assertEqual(D.check_reply(reply(d)), [], name)
            d[name].append(make(cap))
            self.refused(reply(d), f"over {cap} {name}")
        self.refused(reply(*[FLOW] * 5), "over 4 diagrams")
        self.assertEqual(D.check_reply(reply(dict(FLOW, title="x" * 200))), [])
        self.refused(reply(dict(FLOW, title="x" * 201)), "title", "over 200")
        big = dict(STATE, edges=[dict(edge, text="é" * 200)] * 80)
        self.refused(reply(big, big, big), "over 64000 bytes")

    def test_markup(self):
        for bad in ("<script>alert(1)", "onclick=go()", "<a onfoo=1>", "javascript:x"):
            self.changed(FLOW, lambda d: d.update(title=bad), "title", "markup")
            self.changed(FLOW, lambda d: d["nodes"][0].update(text=bad), "nodes[0].text", "markup")
            self.changed(FLOW, lambda d: d["edges"][1].update(text=bad), "edges[1].text", "markup")
            self.changed(SEQ, lambda d: d["messages"][0].update(text=bad), "messages[0].text", "markup")


class TestFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        patch = mock.patch.object(_config, "RUNS", self.tmp / "state" / "runs", create=True)
        patch.start()
        self.addCleanup(patch.stop)

    def entry(self, id, **kw):
        return {"id": id, "hash": "h", "generated": "2026-01-01", "model": "sonnet", "cost": 0.1,
                "format": D.FORMAT, "change": True, "diagrams": [FLOW], **kw}

    def put(self, name, data):
        D.diagram_dir().mkdir(parents=True, exist_ok=True)
        (D.diagram_dir() / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_latest(self):
        for id, other in (("T-001", "T-0012"), ("E-001", "T-001")):
            self.assertEqual(D.latest_diagram(id), (None, None))
            self.put(f"{id}-20260101-000000.json", self.entry(id, model="old"))
            self.put(f"{id}-20260102-000000.json", self.entry(id, model="new"))
            self.put(f"{id}-20260103-000000.json", "{not json")
            self.put(f"{id}-20260104-000000.json", self.entry(id, format="diagram/0"))
            self.put(f"{id}-20260105-000000.json", self.entry(other))
            self.put(f"{id}-20260106-000000.json", self.entry(id, extra=1))
            self.put(f"{id}-20260107-000000.json", self.entry(id, change=False))
            self.put(f"{other}-20260108-000000.json", self.entry(other))
            target = self.tmp / "elsewhere.json"
            target.write_text(json.dumps(self.entry(id)))
            (D.diagram_dir() / f"{id}-20260109-000000.json").symlink_to(target)
            name, d = D.latest_diagram(id)
            self.assertEqual((name, d["model"]), (f"{id}-20260102-000000.json", "new"))
            for p in D.diagram_dir().iterdir():
                p.unlink()

    def test_write(self):
        for id in ("T-001", "E-002"):
            path = D.write(self.entry(id, change=False, diagrams=[]), id)
            self.assertEqual(path.parent, self.tmp / "state" / "runs" / "diagram")
            self.assertEqual(D.latest_diagram(id)[0], path.name)
        for bad in ("../T-001", "T-001/../../x", "X-1"):
            with self.assertRaises(ValueError):
                D.write(self.entry(bad), bad)
        outside = [p for p in self.tmp.rglob("*") if p.is_file() and p.parent != D.diagram_dir()]
        self.assertEqual(outside, [])
        self.assertEqual([p for p in D.diagram_dir().iterdir() if p.suffix == ".tmp"], [])


class TestStale(unittest.TestCase):
    def setUp(self):
        self.task = {"id": "T-001", "title": "One", "tier": "sonnet", "status": "ready", "epic": "E-001",
                     "_body": "## What\nx\n"}
        self.dropped = dict(self.task, id="T-002", status="dropped")
        self.epic = {"id": "E-001", "title": "Epic", "status": "open", "_body": "## Why\ny\n"}
        self.tasks = {t["id"]: t for t in (self.task, self.dropped)}

    def entry(self, item):
        return {"hash": D.diagram_hash(item, self.tasks)}

    def stale(self, item, entry):
        return D.diagram_stale(item, self.tasks, entry)

    def test_stale(self):
        task, epic = self.entry(self.task), self.entry(self.epic)
        self.assertTrue(self.stale(self.task, None))
        self.assertFalse(self.stale(self.task, task))
        self.assertFalse(self.stale(self.epic, epic))
        for item in (self.task, self.epic):
            item.update(status="doing", approved="someone 2026-01-01")
        self.dropped["_body"] += "edited\n"
        self.assertFalse(self.stale(self.task, task))
        self.assertFalse(self.stale(self.epic, epic))
        self.epic["_body"] += "edited\n"
        self.assertTrue(self.stale(self.epic, epic))
        epic = self.entry(self.epic)
        self.task["_body"] += "edited\n"
        self.assertTrue(self.stale(self.task, task))
        self.assertTrue(self.stale(self.epic, epic))

    def test_digest_ignores_diagram_files(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(_config, "RUNS", Path(tmp.name), create=True):
            before = _tasks.brief_digest(self.task)
            task = copy.deepcopy(self.task)
            D.write({"id": "T-001", "hash": D.diagram_hash(task, self.tasks), "generated": "x",
                     "model": "sonnet", "cost": 0, "format": D.FORMAT, "change": False, "diagrams": []},
                    "T-001")
            self.assertIsNotNone(D.latest_diagram("T-001")[0])
            self.assertEqual(task, self.task)
            self.assertEqual(_tasks.brief_digest(self.task), before)


if __name__ == "__main__":
    unittest.main()
