"""A worker's reply: its FOUND and DECIDED lines, and filing follow-up tasks from them."""
import re
import subprocess

from . import config as _config
from . import harden as _harden
from . import history as _history
from . import tasks as _tasks
from . import weakening as _weakening
from . import worker as _worker


NO_DONE_WHEN_NOTE = "no Done when: the worker gave none; `ergon fill {id}` writes one"


FOUND_TIERS = ("haiku", "sonnet", "opus", "human")


FOUND_CATEGORIES = ("feature", "bugfix", "refactor", "chore")  # tasks.CATEGORIES; a circular import


# A FOUND title that says there is nothing to file: one of these words, alone or followed by sentence
# punctuation (`none.`, `None. The note is covered…`), never followed by more words (`none of the
# entries expire` is a real title). Also the fixed phrase `No FOUND lines.` (T-570 wrote it as a
# sentinel). Invariant: apart from that one phrase, a no-op title is matched on its first word only.
NO_FOUND = re.compile(r"(?:none|nothing|n/a|no|-|no found lines?)(?=[.!?,;:]|$)", re.I)


_LENS_LABELS = (("optimizes for", "optimizes"), ("gives up", "gives_up"), ("regret if", "regret"))


def parse_lens_option(val):
    """The fields() dict of one `<lens>: <approach> — optimizes for … — gives up … — regret if …`
    value. Parts are matched by their label, in any order; a part with no label continues the text
    before it. A value with no `<lens>:` gets an empty lens (lens_problems names it)."""
    parts = re.split(r"\s+[—–]\s+", val)
    lens, colon, approach = parts[0].partition(":")
    if not colon:
        lens, approach = "", parts[0]
    out = {"lens": lens.strip(), "approach": approach.strip(), "optimizes": "", "gives_up": "", "regret": ""}
    key = "approach"
    for part in parts[1:]:
        for label, k in _LENS_LABELS:
            lm = re.match(rf"{label}\b\s*:?\s*(.*)$", part, re.I)
            if lm:
                key, part = k, lm[1]
                break
        out[key] = (out[key] + " " + part).strip()
    return out


def found_field_re():
    """`<label>: <text>` for any OPTION_FIELDS label or `Settled by` (built on use: tasks imports this module)."""
    return re.compile(r"^(" + "|".join(_tasks._label_re(label) for label in
                                       [f.label for f in _tasks.OPTION_FIELDS] + [_tasks.SETTLED_LABEL])
                      + r")\s*:\s*(.*?)\s*$", re.I)


def found_field(cur, val):
    """Read one `OPTION-FIELD: <label>: <text>` value into a FOUND's extra cur: `Settled by:` onto
    its crux (cur["settled_by"]), any other OPTION_FIELDS label onto the last OPTION line's fields
    (a repeated label continues its text). A line with an unknown label, a `Settled by:` after an
    OPTION line or a field before any OPTION line is named in cur["field_problems"], so the options
    aren't filed: a fact may not land on the wrong option or be lost."""
    m = found_field_re().match(val)
    bad = cur.setdefault("field_problems", [])
    if not m:
        bad.append(f"an `OPTION-FIELD: {val[:60]}` line whose label isn't a field (the fields: "
                   f"{', '.join(label for _, label in _tasks.FACT_FIELDS)})")
        return
    label = _tasks._label_key(m[1])
    if label == _tasks._label_key(_tasks.SETTLED_LABEL):
        if cur.get("lens"):
            bad.append(f"an `OPTION-FIELD: {_tasks.SETTLED_LABEL}:` line after an OPTION line: it goes right under CRUX")
        else:
            cur["settled_by"] = (cur.get("settled_by", "") + " " + m[2]).strip()
        return
    if not cur.get("lens"):
        bad.append(f"an `OPTION-FIELD: {m[1]}:` line before any OPTION line: write it under its option")
        return
    key = _tasks.FIELD_BY_LABEL[label].key
    e = cur["lens"][-1]
    e[key] = (e.get(key, "") + " " + m[2]).strip()


def parse_found(text):
    """[(title, why, extra)] from a worker's FOUND: lines. TOUCHES (once), DONE WHEN (repeatable)
    and TIER, CATEGORY, SINGLE and CRUX lines (once each) and OPTION lines (`<lens>: <approach> — optimizes for … —
    gives up … — regret if …`, repeatable), each with its `OPTION-FIELD: <label>: <text>` lines under it
    (found_field), directly after a FOUND line fill `extra`: touches, done, tier, tier_why, category,
    single, crux, settled_by, lens (a list of LensOption fields() dicts, a fact field's key only when given)
    and field_problems. An old `OPTIONS:` line is read and dropped. A line md_trim would empty is
    ignored, and so is a tier or category that isn't one."""
    out, cur, bullets = [], None, False
    for line in text.splitlines():
        if bullets and cur is not None:  # `DONE WHEN:` with nothing after it: its `- item` lines are the items
            b = re.match(r"^\s*[-*•]\s+(.*?)\s*$", line)
            if b:
                if _worker.md_trim(b[1]):
                    cur.setdefault("done", []).append(_worker.md_trim(b[1]))
                continue
        if line.strip():
            bullets = False
        m = re.match(r"^\W*FOUND:\s*(.*?)(?:\s+[—–]\s+(.*))?$", line)
        if m:
            cur = None
            if _worker.md_trim(m[1]) and not NO_FOUND.match(_worker.md_trim(m[1])):
                cur = {}
                out.append((_worker.md_trim(m[1]), _worker.md_trim(m[2]), cur))
            continue
        m = re.match(r"^\W*(TOUCHES|DONE WHEN|TIER|CATEGORY|OPTIONS|SINGLE|CRUX|OPTION-FIELD|OPTION):\s*(.*?)\s*$", line)
        if not m:
            if line.strip():
                cur = None
            continue
        val = _worker.md_trim(m[2])
        if cur is not None and not val and m[1] == "DONE WHEN":
            bullets = True
        if cur is None or not val:
            continue
        if m[1] == "DONE WHEN":
            cur.setdefault("done", []).append(val)
        elif m[1] == "TOUCHES":
            if "touches" not in cur:
                cur["touches"] = [x for x in (_worker.md_trim(x) for x in val.split(",")) if x]
        elif m[1] == "CRUX":
            cur.setdefault("crux", val)
        elif m[1] == "SINGLE":
            cur.setdefault("single", val)
        elif m[1] == "OPTION":
            cur.setdefault("lens", []).append(parse_lens_option(val))
        elif m[1] == "OPTION-FIELD":
            found_field(cur, val)
        elif m[1] == "CATEGORY":
            if "category" not in cur and val.lower() in FOUND_CATEGORIES:
                cur["category"] = val.lower()
        elif "tier" not in cur:
            tm = re.match(r"^(\w+)\s*(?:[—–]\s*(.*))?$", val)
            if tm and tm[1].lower() in FOUND_TIERS:
                cur["tier"], cur["tier_why"] = tm[1].lower(), _worker.md_trim(tm[2])
    return out


def parse_decided(text):
    """[(what, why, evidence)] from a worker's `DECIDED: <what> — <why> — <evidence>` lines: one
    per choice the brief left open that the worker made without asking. Invariants: split on the
    first two em or en dashes set off by spaces (the evidence part keeps any later ones); a line
    with no `what` is dropped; a missing why or evidence is ''."""
    out = []
    for line in text.splitlines():
        m = re.match(r"^\W*DECIDED:\s*(.*?)\s*$", line)
        if not m:
            continue
        parts = [_worker.md_trim(x) for x in re.split(r"\s+[—–]\s+", m[1], maxsplit=2)]
        parts += [""] * (3 - len(parts))
        if parts[0]:
            out.append(tuple(parts))
    return out


def file_found(t, found, epics, vouch=True):
    """Create each FOUND line a worker emitted as a task: its TIER line's tier or the finder's, same epic and a
    source: of the task that found it. It is `proposed`, unless it is approved by inheritance from t
    (tasks.decide_inheritance: a bugfix, refactor or chore, not human, declared touches none of them
    protected, within follow_up_depth; in a signed mode only when t's signed brief delegates its
    category in `follow_ups:`, T-486): then it is `ready` with an `auto …` stamp and an `approved`
    history row by auto (naming the delegated category and t's signed digest, in a signed mode). vouch=False files every one proposed (the run that found them
    didn't finish done or held for accept, so no reviewer passed what it reported). Returns
    [(id, title, status)]. Caller holds the state lock."""
    made = []
    tasks = _tasks.load(_config.ITEMS) if vouch and found else {}
    for title, why, extra in found:
        tid = _tasks.next_id(_config.ITEMS, "T")
        why = why[:1].upper() + why[1:] if why else ""
        if why and why[-1] not in ".!?":
            why += "."
        what = (why + " " if why else "") + \
            f"Found by {t['id']} while working it ({extra.get('log') or 'no log'})."
        body = _tasks.TASK_BODY.replace("## What\n", f"## What\n{what}\n", 1)
        if extra.get("done"):
            body = body.replace("## Done when\n", "## Done when\n" + "".join(f"- {d}\n" for d in extra["done"]), 1)
        else:
            body = body.rstrip("\n") + "\n" + NO_DONE_WHEN_NOTE.format(id=tid) + "\n"
        feature = (extra.get("category") or "feature") == "feature"
        lens = extra.get("lens") or []
        problems, single, single_bad = [], None, []
        if feature and (lens or extra.get("crux")):
            crux = _tasks.Crux(extra.get("crux") or "", extra.get("settled_by"))
            problems = (extra.get("field_problems") or []) + _tasks.lens_problems(crux, lens)
            if not problems:
                body = body.replace("\n## Notes", _tasks.lens_section(crux, lens) + "\n## Notes", 1)
        elif feature and extra.get("single") is not None:  # T-349: one variant meets the smallest-thing rule
            single_bad = _tasks.single_problems(extra["single"])
            single = None if single_bad else " ".join(extra["single"].split())
        sized = extra.get("tier")
        meta = {"id": tid, "title": title, "tier": sized or t["tier"],
                "category": extra.get("category") or "", "status": "proposed",
                "epic": t.get("epic") or "", "depends": [], "touches": extra.get("touches") or [],
                "source": t["id"], "created": _tasks.today(), "approved": "",
                "tier_why": (extra.get("tier_why") or "") if sized else
                f"tier of the task that found it ({t['id']}); size it before approving",
                "_path": _tasks.task_home(t, epics) / f"{tid}-{_tasks.slug(title)}.md", "_body": body}
        if single:
            meta[_tasks.SINGLE_KEY] = single
        # T-498: a feature (CATEGORY feature or none) gets follow_ups_default; decide_inheritance below
        # never lets a feature inherit, so the field never lands on an auto stamp here
        _tasks.preset_follow_ups(meta)
        d = _tasks.decide_inheritance(meta, t, tasks) if vouch else None
        auto = d if d is not None and d.inherits else None
        if auto is not None:
            meta["status"], meta["approved"] = "ready", auto.stamp
            if not sized:  # nobody approves it, so nobody sizes it then
                meta["tier_why"] = f"tier of the task that found it ({t['id']})"
        if feature and problems:
            meta["_body"] = meta["_body"].rstrip("\n") + (
                f"\noptions from {t['id']} not filed: " + "; ".join(problems)
                + ". Choose an approach before approving, or add one with ergon choose --own\n")
        elif feature and single_bad:
            meta["_body"] = meta["_body"].rstrip("\n") + (
                f"\nSINGLE line from {t['id']} not filed: " + "; ".join(single_bad)
                + ". Read its approach before approving it\n")
        elif feature and not lens and not single:
            meta["_body"] = meta["_body"].rstrip("\n") + (
                f"\nneither a SINGLE line nor options from {t['id']}: nobody said whether a second variant "
                "meets the smallest-thing rule. Read its approach before approving it\n")
        _tasks.dump(meta, _tasks.TASK_KEYS)
        # vouch: the finding run passed, so fill may ask decide_inheritance again if it later writes the touches
        # (inherit_after_fill).
        _history.record("created", meta, tier=meta["tier"], title=title, source=t["id"], by="found", vouch=bool(vouch))
        if auto is not None:
            _history.record("approved", meta, by="auto", tier=meta["tier"], category=meta["category"],
                            parent=t["id"], root=auto.root, depth=auto.depth, **auto.record,
                            **_weakening.approval_record(meta))
        made.append((tid, title, meta["status"]))
    return made


def inherit_after_fill(tid):
    """fill just wrote touches: on proposed task tid; give a found follow-up its second chance at
    approval by inheritance. Only a task whose `created` row says by=found, vouch=True qualifies
    (the finding run was done or held, so a reviewer passed it): a vetoed or unfinished run's
    follow-ups stay proposed. The same tasks.decide_inheritance decides, so a protect hit or a depth past
    follow_up_depth still fails. Invariant: the auto stamp then attests touches fill guessed, which
    no human or finder saw. Returns True when it went ready. Caller holds the state lock."""
    if not any(r.get("event") == "created" and r.get("task") == tid and r.get("by") == "found"
               and r.get("vouch") is True for r in _history.read()):
        return False
    tasks = _tasks.load(_config.ITEMS)
    t = tasks.get(tid)
    if not t or t.get("status") != "proposed" or str(t.get("approved") or "").strip():
        return False
    parent = tasks.get(str(t.get("source") or "").strip())
    if not parent:
        return False
    auto = _tasks.decide_inheritance(t, parent, tasks)
    if not auto.inherits:
        return False
    t["status"], t["approved"] = "ready", auto.stamp
    if "size it before approving" in str(t.get("tier_why") or ""):  # as file_found: nobody sizes it then
        t["tier_why"] = f"tier of the task that found it ({parent['id']})"
    # T-498: filed with no category, it read as a feature and may carry follow_ups_default's preset;
    # fill has since labelled it a non-feature, and an auto stamp holds no key to delegate with
    # (`check` flags the field on one), so the preset goes with the approval by inheritance. Only
    # the preset: a list a human wrote that differs from it stays, for `check` to flag, as before.
    if _tasks.delegated(t) and _tasks.delegated(t) == sorted(set(_config.FOLLOW_UPS_DEFAULT)):
        t.pop(_tasks.FOLLOW_UPS_KEY, None)
    _tasks.dump(t, _tasks.TASK_KEYS)
    _history.record("approved", t, by="auto", tier=t["tier"], category=t["category"],
                    parent=parent["id"], root=auto.root, depth=auto.depth, **auto.record,
                    **_weakening.approval_record(t))
    return True


def file_human(t, why, epics, by="blocked", title=None):
    """A worker reported `RESULT: blocked` (or a diagnosis said `NEXT: replan`, by="diagnose"):
    file a proposed human-tier task for what it asked for and make the blocked task depend on it.
    Caller holds the state lock."""
    tid = _tasks.next_id(_config.ITEMS, "T")
    title = title or (why if len(why) <= 100 else why[:97].rstrip() + "...")
    body = _tasks.TASK_BODY.replace("## What\n", f"## What\n{why}\n", 1)
    meta = {"id": tid, "title": title, "tier": "human", "status": "proposed",
            "epic": t.get("epic") or "", "depends": [], "touches": [],
            "source": t["id"], "created": _tasks.today(), "approved": "", "tier_why": "",
            "_path": _tasks.task_home(t, epics) / f"{tid}-{_tasks.slug(title)}.md", "_body": body}
    _tasks.dump(meta, _tasks.TASK_KEYS)
    _history.record("created", meta, tier="human", title=title, source=t["id"], by=by)
    cur = _tasks.load(_config.ITEMS)[t["id"]]
    cur["depends"] = list(cur.get("depends") or []) + [tid]
    _tasks.dump(cur, _tasks.TASK_KEYS)
    return tid, title


def file_gate_fix(t, layer, base, why, log, epics):
    """The trunk's gate is red: file a proposed sonnet task "Make <layer> gate green on <base>"
    and make the blocked task depend on it. An open one for that base and layer (not done or
    dropped) is reused: the blocked task joins its dependents. Returns (id, title, new).
    Caller holds the state lock."""
    title = f"Make {layer} gate green on {base}"
    items = _tasks.load(_config.ITEMS)
    old = next((x for x in items.values() if x.get("title") == title
                and x.get("status") not in ("done", "dropped")), None)
    if old:
        tid, new = old["id"], False
    else:
        tid, new = _tasks.next_id(_config.ITEMS, "T"), True
        what = (f"The {layer} gate is red on {base} itself, found while working {t['id']}. "
                f"Worker's reason: {why}\n\nGate output on a clean worktree of {base}:\n\n```\n{log}\n```")
        body = _tasks.TASK_BODY.replace("## What\n", f"## What\n{what}\n", 1)
        meta = {"id": tid, "title": title, "tier": "sonnet", "status": "proposed",
                "epic": t.get("epic") or "", "depends": [], "touches": [],
                "source": t["id"], "created": _tasks.today(), "approved": "", "tier_why": "",
                "_path": _tasks.task_home(t, epics) / f"{tid}-{_tasks.slug(title)}.md", "_body": body}
        _tasks.preset_follow_ups(meta)  # T-506: no category reads as a feature
        _tasks.dump(meta, _tasks.TASK_KEYS)
        _history.record("created", meta, tier="sonnet", title=title, source=t["id"], by="blocked")
    cur = _tasks.load(_config.ITEMS)[t["id"]]
    if tid not in (cur.get("depends") or []):
        cur["depends"] = list(cur.get("depends") or []) + [tid]
        _tasks.dump(cur, _tasks.TASK_KEYS)
    return tid, title, new


def base_gate_log(t, failed, base):
    """Run the gate `failed` names once on a clean worktree of `base`. Returns (layer, output
    or None if it is green there)."""
    m = re.search(r"verify \((\w+) gate\)", failed)
    cmd = dict(_worker.gate_cmds(t)).get(m and m[1])
    if not cmd:
        return None, None
    with _harden.scratch_tree(t, base) as tree:
        try:
            r = subprocess.run(cmd, shell=True, cwd=tree, capture_output=True, text=True, errors="replace",
                               timeout=_worker.VERIFY_TIMEOUT)  # gate output may not be UTF-8
        except subprocess.TimeoutExpired:
            return m[1], f"`{cmd}` timed out after {_worker.VERIFY_TIMEOUT // 60} min"
    if r.returncode == 0:
        return m[1], None
    return m[1], (r.stdout + r.stderr).strip()[-3000:] or f"`{cmd}` exited {r.returncode}"
