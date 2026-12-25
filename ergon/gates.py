"""Approval gates, the Claude Code hooks and the git commit-msg hook."""
import argparse
import datetime
import fcntl
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import namedtuple
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

from . import concepts as _concepts
from . import config as _config
from . import conflicts as _conflicts
from . import gitops as _gitops
from . import history as _history
from . import landing as _landing
from . import nested as _nested
from . import priority as _priority
from . import questions as _questions
from . import report as _report
from . import shared as _shared
from . import tasks as _tasks
from . import weakening as _weakening
from . import worker as _worker


def release_waiting():
    """Release eligible tasks while the caller holds the state lock."""
    from . import diagnose
    tasks = _tasks.load(_config.ITEMS)
    blocked = {i for i, t in tasks.items() if t.get("status") == "blocked"}
    diagnose.release_blocked(tasks)
    for i in sorted(blocked):
        if tasks[i]["status"] == "ready":
            print(f"  ready    {i}  dependencies {', '.join(tasks[i]['depends'])} are done")


def setf(args):
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    item = tasks.get(args.id) or epics.get(args.id)
    if not item:
        raise SystemExit(f"no such id: {args.id}")
    is_task = args.id in tasks
    epic = epics.get(item.get("epic")) if is_task else None
    if any("\n" in kv or "\r" in kv for kv in args.pairs):  # a line break would write a frontmatter line of its own
        raise SystemExit("set takes one line per key=value: no line breaks")
    args.pairs = [kv.partition("=")[0].strip() + "=" + kv.partition("=")[2] for kv in args.pairs]  # the file reads keys stripped
    bad = [kv.partition("=")[0] for kv in args.pairs if not re.fullmatch(r"[A-Za-z_][\w-]*", kv.partition("=")[0])]
    if bad:  # `verify:x=…` would be read back as `verify: x: …`
        raise SystemExit(f"not a field name: {bad[0]!r} (letters, digits, _ and -)")
    new_status = dict(kv.partition("=")[::2] for kv in args.pairs).get("status")
    old_status = item.get("status")
    if new_status and _gitops.current_branch().startswith(_config.TASK_BRANCH):
        raise SystemExit("you're a dispatched worker: the dispatcher owns status. End your "
                         "reply with `RESULT: done`, `RESULT: blocked — <why>`, or `QUESTION:` lines "
                         "and `RESULT: asking`")
    if not is_task and new_status == "done":
        raise SystemExit(f"close epics with `ergon finish {args.id}` (it merges the epic branch)")
    setting = {kv.partition("=")[0] for kv in args.pairs}
    for n, line in item.get("_bad", []):  # a nested list like `depends: [[T-1]]` (T-429) isn't read: name it
        # unless this set replaces that key
        key_of = line.partition(":")[0].strip()
        if re.search(r"\[\s*\[", line) and key_of not in setting:
            raise SystemExit(f"{item['_path'].name}:{n}: nested list can't be read: {line.strip()!r}; "
                             f"fix it by hand, e.g. `{key_of}: [T-1, T-2]`")
    for kv in args.pairs:
        key, _, val = kv.partition("=")
        if key == "approved":
            raise SystemExit("approval is human-only: use `approve` from a real terminal")
        if key == ORDER_KEY:
            raise SystemExit("`order:` is the start order a human sets: use `ergon order` from a real terminal")
        if key == "verify":  # a task's verify: replaces the runtime gate (`verify: true` passes anything)
            raise SystemExit("`verify:` overrides the runtime gate, so set won't write it: a human edits the "
                             "task file (it's in the brief digest, so an approved task needs approving again)")
        if key == "prove" and val.strip().lower() in _tasks.PROVE_NO:
            raise SystemExit("`prove: no` skips the red-on-base proof, so set won't write it: a human edits the "
                             "task file (it's in the brief digest, so an approved task needs approving again)")
        if key in ("harden", "harden_layer"):  # a harden task skips the red-on-base proof; the layer picks its gate
            raise SystemExit(f"`{key}:` decides what a harden task must prove (and a harden task skips the "
                             f"red-on-base proof), so set won't write it: a human edits the task file (it's in "
                             f"the brief digest, so an approved task needs approving again)")
        if key == "suppress_ok":  # the files a task may add a suppression marker to (T-160)
            raise SystemExit("`suppress_ok:` names the files the weakening check lets a task add a suppression "
                             "marker to, so set won't write it: a human edits the task file (it's in the brief "
                             "digest, so an approved task needs approving again)")
        if key == _tasks.FOLLOW_UPS_KEY:  # T-486: delegates approval of follow-ups in a signed mode
            raise SystemExit("`follow_ups:` delegates approval of a task's follow-ups to its signature, so set "
                             "won't write it: a human edits the task file (it's in the brief digest, so an "
                             "approved task needs approving again)")
        if key == _tasks.INTENT_KEY:  # T-642: the classified relation decide_inheritance reads
            raise SystemExit("`intent:` is the classified intent relation approval by inheritance reads, so set "
                             "won't write it: dispatch classifies it when it files a follow-up")
        if is_task and key in ("asking", "answered"):
            raise SystemExit(f"`{key}:` is written by dispatch and a human's `ergon answer` only")
        if is_task and key == _tasks.LANDED_KEY:  # T-887: another clone holds its dependants on this record
            raise SystemExit(f"`{key}:` records where a task's code landed, and only ergon's landing writes it "
                             "(dispatch or `accept`)")
        if is_task and key == "limited":
            raise SystemExit("`limited:` is written by dispatch only: it parks a task the usage limit stopped and "
                             "resumes it after the reset")
        if is_task and key == "status" and item.get("limited") and in_agent_shell():
            # T-379: un-parking is a human's call. A worker must not un-park itself, so inside an
            # agent shell the refusal stays and names the human escape.
            raise SystemExit(f"{args.id} is parked by the usage limit (`limited: {item['limited']}`): the next "
                             f"dispatch at or after the reset resumes it; a human's `ergon set {args.id} "
                             f"status=ready`, run in their own terminal, un-parks it now (`close` gives it up)")
        released = is_task and key == "status" and val == "ready" and item.get("status") == "ready" and item.get("answered")
        if released and in_agent_shell():  # T-574: releasing an answered task held elsewhere is a human's call
            raise SystemExit(f"{args.id} is answered (`answered: {item['answered']}`): a human's `ergon set "
                             f"{args.id} status=ready`, run in their own terminal, drops the mark")
        if is_task and key == "status" and _tasks.is_asking(item):
            raise SystemExit(f"{args.id} waits on an answer to its worker's question: a human runs "
                             f"`ergon answer {args.id}` in their own terminal (or `ergon close` to give it up)")
        # T-733: no open human task holds a task whose diagnosis suggests a close, so this does. Whether to
        # close it or run it again is a human's call.
        if (is_task and key == "status" and val in ("ready", "doing") and in_agent_shell()
                and item.get("status") == "blocked"):
            close_as = _tasks.close_suggestion(item, _history.read())
            if close_as:
                raise SystemExit(f"{args.id}'s diagnosis suggests closing it as {close_as['as']}, so it waits for a "
                                 f"human: `ergon review` shows the close command, and a human's `ergon set {args.id} "
                                 f"status={val}`, run in their own terminal, runs it again instead")
        if is_task and key == "accept" and val.lower() not in _tasks.YES:
            raise SystemExit("set can only turn `accept:` on (accept=yes); a human clears it by editing the file")
        if is_task and key == "status" and not released:
            if val not in _tasks.AGENT_MOVES.get(item["status"], set()):
                raise SystemExit(f"{args.id}: {item['status']} -> {val} not allowed via set"
                                 + (" (needs human approve)" if item["status"] == "proposed" else "")
                                 + (" (a human accepts or rejects it)" if item["status"] == "review" else ""))
        if is_task and key in ("category", "touches") and _tasks.is_auto(item) and in_agent_shell():
            raise SystemExit(f"{args.id} was approved by inheritance (`approved: auto …`), so its `{key}:` is fixed: "
                             f"file a new task, or ask a human to change it")
        # T-649: category is a re-plan field too (the approval signs it); a no-op relabel such as
        # empty -> feature changes no canonical category, so it passes.
        if (is_task and key in ("touches", "tier", "category", "effort") and item.get("status") != "proposed"
                and (key != "category" or _tasks.category({"category": val}) != _tasks.category(item))
                and (in_agent_shell() or _gitops.current_branch().startswith(_config.TASK_BRANCH))):
            raise SystemExit(f"{args.id}: " + replan_reason(key, item.get("status")).replace("<ID>", args.id))
        if is_task and key == "tier":
            val = _config.difficulty(val)
        if is_task and key == "effort" and val and not _config.effort_level(val):
            raise SystemExit("effort must be a level name")
        if is_task and key == "tier" and val not in _tasks.TIERS:
            raise SystemExit(f"tier must be one of {_tasks.TIERS}")
        if is_task and key == "category" and val and val not in _tasks.CATEGORIES:
            raise SystemExit(f"category must be one of {_tasks.CATEGORIES}")
        if not is_task and key == "status" and val not in _tasks.EPIC_STATUSES:
            raise SystemExit(f"epic status must be one of {_tasks.EPIC_STATUSES}")
        if not is_task and key == "status" and "proposed" in (val, item.get("status")) and val != item.get("status"):
            raise SystemExit(f"{args.id}: {item.get('status')} -> {val} not allowed via set: a proposed epic is "
                             f"opened by a human's `ergon approve {args.id}` (dropping one is a human's edit too)")
        if is_task and key == "status" and val == "doing":
            why = _tasks.epic_problem(epic, _gitops.approvals())
            if why:
                raise SystemExit(f"{args.id} can't start: {why}")
        if key in ("depends", "touches"):  # `[T-1, T-2]`, `T-1,T-2` and `[]` alike: the bare items, each stripped
            val = [v.strip() for v in val.strip().strip("[]").split(",") if v.strip()]
        if is_task and key == "touches":  # function-level entries, `path/::fn` (T-145)
            bad = _concepts.touch_problems({"touches": val})
            if bad:
                raise SystemExit(f"{args.id}: touches: " + "; ".join(bad))
            for note in _concepts.fn_notes({"touches": val}, _concepts.fn_map()):
                print(f"{args.id}: touches: {note}", file=sys.stderr)
        item[key] = val
    # T-379: a human's status move on a task the usage limit parked un-parks it. Invariants: only a
    # status move gets here with a mark (the loop refused it in an agent shell only, as T-379 asked:
    # a human's set on a task branch un-parks too; `limited=` is refused outright), so the mark is
    # only ever dropped, never written, by set; the move itself passed AGENT_MOVES (blocked -> ready|doing).
    unparked = item.pop("limited", None) if is_task and new_status else None
    if unparked:
        _worker.add_note(item, f"un-parked from the usage limit (`limited: {unparked}`), now {new_status}",
                         who=f"set by {approver()}")
    # T-574: a human's `status=ready` on a ready task with `answered:` drops the mark (the one move
    # ready -> ready set allows); the answer stays in Notes, so any clone then starts the task afresh.
    # Invariant: only a ready task gets here with the mark (check refuses it elsewhere).
    freed = item.pop("answered", None) if is_task and new_status == "ready" and old_status == "ready" else None
    if freed:
        _worker.add_note(item, f"released from its answer (`answered: {freed}`): any clone may start it afresh",
                         who=f"set by {approver()}")
    # only starting work is tied to the branch's checkout (T-451); un-parking is queue bookkeeping,
    # like `close`, and dispatch's own resume needs no checkout either (T-379)
    if epic and new_status == "doing" and not unparked:
        try:
            _gitops.enter_epic(epic, starting=True)
        except _gitops.GitError as err:
            raise SystemExit(str(err))
    if is_task and any(kv.partition("=")[0] == "epic" for kv in args.pairs):
        if item["epic"] and item["epic"] not in epics:
            raise SystemExit(f"no such epic: {item['epic']}")
        old, item["_path"] = item["_path"], _tasks.task_home(item, epics) / item["_path"].name
        if old != item["_path"]:
            old.rename(item["_path"])
    _tasks.dump(item, _tasks.TASK_KEYS if is_task else _tasks.EPIC_KEYS)
    if new_status and new_status != old_status:  # work moved outside dispatch leaves a row too
        _history.record("status", item, by=approver(), agent=in_agent_shell(),
                        **{"from": old_status, "to": new_status})
    if is_task and new_status == "done":
        release_waiting()
    if freed:
        print(f"{args.id}: dropped `answered: {freed}`; any clone may start it afresh")
    if unparked:
        print(f"{args.id}: un-parked from the usage limit (dropped `limited: {unparked}`); now {new_status}")
    if (epic and new_status == "done" and item["tier"] != "human"
            and _gitops.branch_exists(_gitops.epic_branch(epic))
            and not any(_gitops.cites(c, args.id) for c in _gitops.branch_commits(_gitops.epic_branch(epic)))):
        print(f"warning: no commit on {_gitops.epic_branch(epic)} cites {args.id}; task files are local, "
              f"so put {args.id} in the commit message or the work leaves no record")
    if epic and new_status in ("done", "dropped") and _gitops.epic_complete(epic["id"], _tasks.load(_config.ITEMS)):
        try:
            _gitops.finish_epic(epic["id"])
        except _gitops.GitError as err:
            print(f"{args.id} is {new_status}; {epic['id']} is complete but not merged: {err}")


def in_agent_shell():
    return bool(os.environ.get("CLAUDECODE") or os.environ.get("AI_AGENT"))


def ask(prompt):
    """Speed bump, not security: refuse inside agent shells, ask on the controlling tty."""
    if in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A human approves from their own terminal.")
    if os.environ.get("ERGON_ASK_STDIN"):  # scripted answers (tests); the agent-shell refusal above still holds
        sys.stdout.write(prompt)
        sys.stdout.flush()
        return sys.stdin.readline().strip()
    try:
        with open("/dev/tty", "r") as tin, open("/dev/tty", "w") as tout:
            if _edits_lines():  # stdin and stdout are the terminal: input() edits the line (T-302)
                head, _, last = prompt.rpartition("\n")
                if head:  # readline redraws only the prompt's last line
                    sys.stdout.write(head + "\n")
                    sys.stdout.flush()
                try:
                    return _no_escapes(input(last)).strip()
                except EOFError:
                    return ""
            tout.write(prompt)
            tout.flush()
            return _no_escapes(tin.readline()).strip()
    except OSError:
        raise SystemExit("refused: no terminal to confirm on.")


_ESCAPES = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]?|O.?|.?)")  # CSI (arrow, Home, End...), SS3, or a lone ESC


def _no_escapes(text):
    """text without terminal escape sequences: an arrow key read without line editing arrives as
    ESC [ D, and none of it belongs in an answer."""
    return _ESCAPES.sub("", text)


def _edits_lines():
    """Whether input() reads with line editing: stdin and stdout are a terminal and readline loads
    (it doesn't on Windows). Otherwise ask() reads /dev/tty itself and strips what arrow keys send."""
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
        import readline  # noqa: F401  (importing it is what gives input() editing and history)
    except (ImportError, AttributeError, ValueError):
        return False
    return True


def can_ask():
    """Whether a person is there to answer questions: stdin is a TTY with a terminal behind it for
    ask() to use (or ERGON_ASK_STDIN scripts the answers), and this isn't an agent shell. Reads nothing."""
    if in_agent_shell():
        return False
    if os.environ.get("ERGON_ASK_STDIN"):
        return True
    try:
        with open("/dev/tty", "r"):
            return sys.stdin.isatty()
    except (OSError, AttributeError, ValueError):  # no terminal; no stdin, or a closed one
        return False


def ask_made(make_prompt):
    """ask() for a prompt that costs something to make (a model call). A scripted answer is read
    first, so once the script has run out nothing is made or shown and the answer is ""."""
    if not os.environ.get("ERGON_ASK_STDIN") or in_agent_shell():
        return ask(make_prompt())
    line = sys.stdin.readline()
    if line:
        sys.stdout.write(make_prompt() + "\n")
        sys.stdout.flush()
    return line.strip()


def human_gate(prompt):
    return ask(prompt + " [y/N] ").lower() == "y"


def approver():
    name = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True).stdout.strip()
    return name or os.environ.get("USER", "human")


def targets(ids, tasks, epics, status="proposed"):
    """The tasks ids name; an epic ID names its tasks in `status`."""
    out = []
    for i in ids:
        if i in epics:
            out += [t for t in tasks.values() if t.get("epic") == i and t["status"] == status]
        elif i in tasks:
            out.append(tasks[i])
        else:
            raise SystemExit(f"no such id: {i}")
    return out


def decision_ready():
    """[signing] in local mode (T-229): refuse (SystemExit), before anything is asked or written,
    unless a decision signed here would verify. Nothing to check otherwise."""
    if _config.SIGNING:
        why = _gitops.approve_problem()
        if why:
            raise SystemExit(f"refused: {why}")


def signing():
    """Shared mode, joined: human decisions are SSH-signed state commits. Refuses (SystemExit)
    if this clone can't sign, saying how to set it up. Returns whether to sign a state commit.
    With [signing] in local mode, refuses unless a signed decision would verify (decision_ready)
    and returns False: the command signs its decision itself (gitops.sign_decisions)."""
    decision_ready()
    if not _shared.joined():
        return False
    why = _gitops.signing_problem()
    if why:
        raise SystemExit(f"refused: {why}")
    return True


def approve_ready():
    """Shared mode, or [signing] in local mode: refuse (SystemExit) unless an approval made here
    would verify: (shared) the state is a worktree, signing is set up, and the approvers file on
    the remote's trunk, or (local) on the committed trunk, lists this key."""
    if not _config.signed():
        return
    if not _config.SHARED:
        why = _gitops.approve_problem()
        if why:
            raise SystemExit(f"refused: {why}")
        return
    if _shared.joined():
        _shared.fetch_trunk()  # see the approvers file as the remote has it now
    why = _gitops.approve_problem()
    if why:
        raise SystemExit(f"refused: {why}")


def reread(todo, changed, verb):
    """T-514: each of `todo` as its file reads now, for a command to write onto. Call it holding
    the state lock, and write only what it returns: the copies in `todo` were read before the
    human's prompt, and dumping them would undo whatever another writer (a `set`, dispatch's prep
    running fill, grade and tag, a hand edit) wrote to the file meanwhile. A target that is gone,
    or for which `changed(shown, now)` gives a reason (what the human confirmed no longer applies to it), is
    left out, saying why, as approve's check after its sync does; with none left it refuses
    (SystemExit), having written nothing. Reads each by ID (a file may have moved), not by path."""
    tasks = _tasks.load(_config.ITEMS)
    epics = _tasks.load(_config.EPICS) if any(map(_tasks.is_epic, todo)) else {}
    out, gone = [], []
    for t in todo:
        now = (epics if _tasks.is_epic(t) else tasks).get(t["id"])
        why = "it's gone" if now is None else changed(t, now)
        if why:
            gone.append(f"{t['id']} ({why})")
        else:
            out.append(now)
    if gone:
        print(f"left out, changed since you were shown it: {', '.join(gone)}")
    if not out:
        raise SystemExit(f"nothing left to {verb}")
    return out


def same_status(shown, now):
    """reread's `changed` for close and reject: a decision on `shown` carries over to `now` while its
    status is as shown. Its brief may differ (the prompt showed the task's line, or a brief whose
    change doesn't undo dropping it): what the decision signs is the brief written, read under the lock."""
    return "" if now["status"] == shown["status"] else f"now {now['status']}"


def approve_changed(shown, now):
    """reread's `changed` for approve: why approving `shown` doesn't carry over to `now`, its file as
    it reads under the lock, or "" if it does. It does while the status and the brief digest
    (approve_value, what the approval signs) are as shown; other writers' fields (cod:, concepts:,
    tier_why:, Notes) may differ, and are kept."""
    if now["status"] != shown["status"]:
        return f"now {now['status']}"
    if _gitops.approve_value(now) != _gitops.approve_value(shown):
        return "its brief changed"
    return ""


def stamp_approved(todo, me=None, ratify=frozenset()):
    """Approve `todo`: proposed tasks move to ready, and each gets `approved: <name> <date>`. In
    shared mode the stamp also names its brief digest, and the stamps go in one SSH-signed state
    commit with an `Ergon-Approve: <ID> sha256:<digest>` trailer per task (`sha256v2:` for a v2
    digest, T-071), which is what makes them count. If signing fails, nothing is approved
    (SystemExit). Takes the state lock. With
    [signing] in local mode the stamp names its digest too, and one detached signature over every
    `<ID> sha256:<digest>` goes to <state>/approvals/ before any stamp is written (T-210).

    A task under a [[two_person]] rule only gets its trailer in the signed commit. Then the
    approvals that verify are counted: with as many different principals as its rules ask for
    (apr.needed) it moves to ready and its stamp names them all; with fewer it gets a Note
    (`approved by Pavel (1 of 2)`) and `_count` (`1 of 2`), stays (or goes back to) proposed,
    and its approved: is emptied. What verifies decides, never who this clone
    thinks it is, so a second key of the same person still counts once. Returns the IDs of the
    two-person tasks still waiting for an approval.

    `ratify`: the IDs of done or dropped tasks approved after the fact (ratify_due). Each is stamped
    and signed like any other; its status stays and its `approved` row says `ratified: true`.

    T-889: each target whose approval was signed but doesn't verify gets `_unverified` (why) on its
    copy in `todo`, such as one from a key approve_ready couldn't check first. A two-person task
    with no approval that verifies gets it too, and stays in the returned list as before: it isn't
    waiting for a second approver, as its first one failed. The caller decides what that means.

    T-514: under the lock each target is read again from its file (reread), and the stamp is
    written onto that copy, so a field another writer set while the human read the prompt stays.
    One whose status or brief digest changed meanwhile is left out: the human approved the brief
    they were shown, and the digest and signature are of the brief written, which is that one.
    `todo` is replaced in place by the copies written, so a caller reads what the files say."""
    assert not any(t["id"] in ratify and (t["id"] in two_person_ids(todo) or t["status"] not in ("done", "dropped"))
                   for t in todo), "ratify_due only lets in done or dropped tasks outside a two-person rule"
    me = approver() if me is None else me  # one git config read per approve, passed down (T-459)
    no_choice = [why for t in todo if (why := _tasks.choice_problem(t))]
    if no_choice:  # E-006: a task with options is approved only once a human chose one
        raise SystemExit("refused: " + "; ".join(no_choice))
    shared = _config.SHARED is not None
    signed = _config.signed()
    with _gitops.state_lock():
        if shared:
            _shared.commit_pending()  # hand edits go in a commit of their own, not the signed one
        # same status and brief digest, so the ratify assert and the choice check above still hold
        todo[:] = reread(todo, approve_changed, "approve")
        two = two_person_ids(todo)
        sig = {}
        if signed and not shared:  # local [signing]: sign first, so a failure leaves every file as it was
            sig = {"signature": _gitops.sign_approvals(todo).name}
        trailers, stamp = [], f"{me} {_tasks.today()}"
        for t in todo:
            trailers.append(f"{_gitops.APPROVE_TRAILER}: {_gitops.approve_value(t)}")  # sha256v2: for v2 (T-071)
            if t["id"] in two:
                continue
            epic = _tasks.is_epic(t)  # an epic's brief: proposed -> open
            if t["status"] == "proposed":
                t["status"] = "open" if epic else "ready"
            t["approved"] = f"{stamp} {_gitops.shown(_gitops.brief_key(t))}" if signed else stamp
            _tasks.dump(t, _tasks.EPIC_KEYS if epic else _tasks.TASK_KEYS)
        if shared:
            _gitops.sign_state("approve", trailers, [t["_path"] for t in todo if t["id"] not in two])
        apr = _gitops.approvals() if signed else None
        for t in todo:
            if t["id"] not in two:
                _history.record("approved", t, by=me, tier=t.get("tier") or None, **approved_touches_field(t),
                                **sig,  # [signing]: the <state>/approvals/ file that signs it
                                **({"ratified": True} if t["id"] in ratify else {}))
                continue
            # the files change after the signed commit, from what it verifies as: committed
            # unsigned as the lock is released, like sync's restamp, since they grant nothing
            old = t["status"]
            who = [] if apr.error else apr.signers(t)
            if len(who) >= apr.needed(t):
                t["status"] = "ready" if old == "proposed" else old
                t["approved"] = apr.stamp(t)
                _history.record("approved", t, by=me, tier=t["tier"], approvers=[n for _, n, _ in who],
                                **approved_touches_field(t))
            else:
                if old == "ready":  # approved before, under another brief: it waits for its second approver
                    t["status"] = "proposed"
                t["approved"] = ""
                if who:
                    _worker.add_note(t, f"approved by {', '.join(n for _, n, _ in who)} "
                                          f"({len(who)} of {apr.needed(t)})", who="approve")
                _history.record("approval", t, by=me, tier=t["tier"], count=len(who), needed=apr.needed(t))
                t["_count"] = f"{len(who)} of {apr.needed(t)}"  # for review -i's end summary (T-895)
            _tasks.dump(t, _tasks.TASK_KEYS)
            if old == "ready" and t["status"] == "proposed":
                _history.record("status", t, by=me, **{"from": old, "to": t["status"]})
        if any(t.get("status") == "blocked" for t in todo):
            release_waiting()
    waiting = []
    if signed:  # e.g. a key user.signingkey didn't name, so approve_ready couldn't check it
        for t in todo:
            why = apr.approval_problem(t)
            if why and (t["id"] not in two or apr.error or not apr.signers(t)):
                t["_unverified"] = why
            if t["id"] in two and why:
                waiting.append(t["id"])
            if t["id"] in two and (not why or apr.signers(t)):
                print(f"{t['id']}: two-person rule, {apr.tally(t)}" + (f"; it stays {t['status']}" if why else ""))
            elif why:
                print(f"warning: {t['id']}'s approval doesn't verify: {why}")
    return waiting


def unverified(todo):
    """The IDs in `todo` whose approval stamp_approved signed, but which doesn't verify (T-889). `todo` is
    the list it was given, as it puts fresh copies there. Invariant (T-891): every caller of stamp_approved
    asks this before it counts an approval, and before it reads the waiting list, which holds such a
    two-person task too."""
    return [t["id"] for t in todo if t.get("_unverified")]


def refuse_unverified(failed):
    """End `approve` or `choose` with an error when an approval it signed doesn't verify."""
    if failed:
        raise SystemExit(f"error: the approval of {', '.join(failed)} doesn't verify, so it doesn't count. "
                         f"The warning above says why.")


def two_person_ids(todo):
    return {t["id"] for t in todo if _tasks.two_person(t)}


def ratify_due(named, ids):
    """T-452: {id: why} for each done or dropped task `ids` names whose `approved:` stamp has no
    `approved` history row (stamped by hand, as `check` reports): naming it lets a human approve it
    after the fact. Every other done or dropped task named is left out, saying why.
    Invariants: a ratified task's status never changes (stamp_approved moves only proposed ones);
    its approved: is rewritten only once the human says y at approve's prompt; an auto stamp and a
    task under a [[two_person]] rule are left out, so a short approval count can never empty the
    stamp of a finished task."""
    ended = [t for t in named if t["id"] in ids and t["status"] in ("done", "dropped")]
    have = {r.get("task") for r in _history.read() if r.get("event") == "approved"} if ended else set()
    out = {}
    for t in ended:
        tid, st = t["id"], t["status"]
        why = (f"{tid} is {st} with no `approved:` stamp: nothing to ratify" if not t.get("approved") else
               f"{tid} is {st} and its approval is already recorded" if tid in have else
               f"{tid} is {st} and was approved by inheritance (an auto stamp): nothing to ratify" if _tasks.is_auto(t) else
               f"{tid} is {st} under a two-person rule, which ratifying doesn't cover" if _tasks.two_person(t) else None)
        if why:
            print(f"left out: {why}")
        else:
            out[tid] = f"{st}, its approved: stamp has no `approved` row"
    return out


def approved_touches_field(t):
    """The `touches`, `harden` and `suppress_ok` fields of t's `approved` history row
    (weakening.approved_touches, approved_harden and approved_suppress_ok read them): a task's
    touches:, harden: and suppress_ok: as approved; nothing for an epic."""
    return {} if _tasks.is_epic(t) else _weakening.approval_record(t)


def brief_due(e, apr):
    """Does approving epic e mean approving its brief? It's proposed, or (shared mode) open
    without a signed approval of its brief that verifies: a stamp that doesn't verify, or no stamp
    at all (an old epic, or one a clone pushed). In local mode an open epic is approved already."""
    if e.get("status") == "proposed":
        return True
    return bool(apr and e.get("status") == "open" and apr.problem(e))


def print_brief(e):
    """Print what approving epic e approves: its Why, When it's done, Goal, Out of scope and
    Constraints sections, then any text above the first heading and any other section but Notes
    (the digest covers them all, so none may be signed unseen)."""
    body = e.get("_body") or ""
    show = lambda label, text: print(f"      {label}: " + ("\n        ".join(text.split("\n")) if text else "(empty)"))
    for name in _tasks.EPIC_ANSWER_SECTIONS + _tasks.EPIC_DIGEST_SECTIONS:
        show(name.capitalize(), _tasks.normalised(_tasks.sections(body, name)))
    # the digest's headings (tasks.headings): a `## X` line in a fence or an HTML block is text (T-515)
    hs = list(_tasks.headings(_tasks._body_lines(body)))
    top = []
    for l, h in hs:
        if h is not None:
            break
        top.append(l)
    if "".join(top).strip():
        show("Above the first heading", _tasks.normalised("\n".join(top)))
    shown = set(_tasks.EPIC_V1_SECTIONS)
    for l, h in hs:
        if h is not None and h not in shown:
            shown.add(h)
            show(_tasks.HEADING.match(l).group(1).strip(), _tasks.normalised(_tasks.sections(body, h)))


def approve(args):
    approve_ready()
    # In shared mode, sync before and after: the approval must be of the latest brief, and the
    # others must see it. With [[two_person]] rules, whose approvals a task has is also only known
    # from the latest state.
    count = bool(_config.SHARED)
    if count:
        sync_for_count(args.ids)
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    apr = _gitops.approvals()
    # An epic ID whose brief needs a human's approval (proposed, or in shared mode open without
    # an approval that verifies) approves the brief alone: its tasks are approved by naming the
    # epic again once it's open, so each approval is of something the human has read.
    briefs = [epics[i] for i in dict.fromkeys(args.ids) if i in epics and brief_due(epics[i], apr)]
    named = targets([i for i in args.ids if i not in {e["id"] for e in briefs}], tasks, epics)
    todo = [t for t in named if t["status"] == "proposed"]
    # shared mode: an approved task whose approval no longer verifies (its brief was edited, or it
    # was stamped by hand) is approved again by naming it; its status stays
    again = {t["id"]: why for t in named if apr and t["id"] in args.ids and t["status"] in ("ready", "blocked")
             and (why := apr.approval_problem(t))}
    again.update((e["id"], apr.approval_problem(e)) for e in briefs if e["status"] == "open")
    # Local approvals can renew a changed brief or newly added permission entries.
    if not apr:
        rows = _history.read()
        for t in named:
            if t["id"] in args.ids and t["status"] in ("ready", "blocked"):
                why = [f"{k}: gained {', '.join(new)} since its approval"
                       for k, new in (("touches", _weakening.unapproved_touches(t, rows)),
                                      ("harden", _weakening.unapproved_harden(t, rows)),
                                      ("suppress_ok", _weakening.unapproved_suppress_ok(t, rows))) if new]
                from . import diagnose as _diagnose
                rec = _diagnose.approved_digest(t)
                if rec and rec[1] != _tasks.brief_digest(t):
                    why.append("its brief changed since its approval")
                if why:
                    again[t["id"]] = "; ".join(why)
    ratify = ratify_due(named, args.ids)
    todo += [t for t in named if t["id"] in again or t["id"] in ratify]
    no_choice = [why for t in todo if (why := _tasks.choice_problem(t))]
    todo = [t for t in todo if not _tasks.choice_problem(t)]
    for why in no_choice:
        print(f"left out: {why}")
    if no_choice and not todo and not briefs:
        raise SystemExit("refused: " + "; ".join(no_choice))
    todo = briefs + todo
    run = commands_target(args.ids, tasks)  # T-843: the human task whose Commands block this approve runs
    if run and run["status"] != "proposed" and run["id"] not in {t["id"] for t in todo}:
        return retry_commands(run, tasks)  # its approval stands: ask again, then run or verify again
    if not todo:
        raise SystemExit("nothing in `proposed` among those ids" + (
            ", nor an approved task or epic whose approval doesn't verify" if apr else
            ", nor an approved task whose brief changed or touches:, harden: or suppress_ok: gained an entry since its approval")
            + ", nor a done or dropped task whose approval has no record")
    # shared mode: an unpublished ID can still be renumbered, so sync first (or refuse)
    _shared.ensure_published([t["id"] for t in todo] + [i for i in args.ids if i in epics])
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    now = lambda t: (epics if _tasks.is_epic(t) else tasks).get(t["id"], {})
    gone = [t["id"] for t in todo if now(t).get("status") != t["status"]]  # a sync moved it on
    if gone:
        print(f"left out, their status changed in the sync: {', '.join(gone)}")
    todo = [now(t) for t in todo if t["id"] not in gone]
    if not todo:
        raise SystemExit("nothing left to approve")
    run = next((t for t in todo if run and t["id"] == run["id"]), None)
    if run and os.environ.get(COMMANDS_ENV):  # inside a running Commands block: approve only (T-843)
        run = None
    block = run and _tasks.commands_block(run)
    if block:
        signing()  # refuse before the prompt, not after the commands, if the close couldn't be signed
    else:
        run = None
    apr = _gitops.approvals() if count else apr
    for t in todo:
        if _tasks.is_epic(t):
            print(f"  {t['id']}  epic    {t['title']}  (its brief: Why, When it's done, Goal, Out of scope, Constraints)"
                  + (f"  (approve again: {again[t['id']]})" if t["id"] in again else ""))
            print_brief(t)
            continue
        print(_tasks.line(t, tasks) + (f"  (approve again: {again[t['id']]})" if t["id"] in again else "")
              + (f"  (ratify: {ratify[t['id']]})" if t["id"] in ratify else "")
              + (f"  (two-person: {apr.tally(t)})" if _tasks.two_person(t) else ""))
        if _tasks.signed_mode():  # T-649: the approval signs the canonical category with the digest
            print(f"      category: {_gitops.signed_category(t)}  (signed with the brief: a later change "
                  f"un-approves it)")
        if str(t.get("verify") or "").strip():  # both are signed by the approval, so show them
            print(f"      verify: {str(t['verify']).strip()}  (replaces the runtime gate)")
        if _tasks.prove_off(t):
            print("      prove: no  (skips the red-on-base proof)")
        if _tasks.delegated(t):  # T-486: the delegation is signed with the brief, so show it
            print(f"      follow_ups: {', '.join(_tasks.delegated(t))}  (its follow-ups in these categories "
                  f"inherit this approval)")
        if _tasks.signed_mode() and _tasks.category(t) in _tasks.AUTO_CATEGORIES:  # T-642: the corrective reach
            print(f"      mandate: its {', '.join(_tasks.AUTO_CATEGORIES)} follow-ups classified as "
                  f"{' or '.join(_tasks.INTENT_CHAIN)} inherit this approval, down a chain of such hops within "
                  f"follow_up_depth = {_config.FOLLOW_UP_DEPTH}; {', '.join(_tasks.INTENT_NEVER)} never do")
        if _tasks.choice_text(t):  # the choice is part of what the approval approves
            print(f"      chosen {_tasks.choice_text(t)}")
        if t is run:
            print_commands(t, block)
    n_epics = sum(map(_tasks.is_epic, todo))
    what = " and ".join(x for x in (f"{n_epics} epic brief(s)" if n_epics else "",
                                    f"{len(todo) - n_epics} task(s)" if len(todo) > n_epics else "") if x)
    me = approver()  # read once: the prompt, the stamps and the history rows all name this one (T-459)
    digest = run and _tasks.brief_digest(run)  # the brief the prompt shows: the commands run only for it
    if not human_gate(f"Approve {run['id']} as {me}, {commands_verb(run)}, verify the work and close it on a pass?"
                      if run else f"Approve these {what} as {me}?"):
        raise SystemExit("aborted")
    waiting = stamp_approved(todo, me, ratify=set(ratify))
    # T-889: signed, but the approval doesn't verify, so it doesn't count and isn't "waiting"
    failed = unverified(todo)
    waiting = [i for i in waiting if i not in failed]
    print(f"approved {len(todo) - len(waiting) - len(failed)}"
          + (f"; {len(waiting)} wait for another approver: {', '.join(waiting)}" if waiting else "")
          + (f"; {len(failed)} don't verify: {', '.join(failed)}" if failed else ""))
    batch = [i for i in dict.fromkeys(args.ids) if i in tasks]
    if len(batch) > 1:  # T-775: two or more task IDs on one line set the start order
        placed = {t["id"] for t in todo if not _tasks.is_epic(t) and t["id"] not in waiting + failed}
        batch = [i for i in batch if i in placed and tasks[i]["status"] not in ("done", "dropped")]
        if batch:
            place_order(batch, "back", me)
    tasks = _tasks.load(_config.ITEMS)
    for e in (t for t in todo if _tasks.is_epic(t)):
        left = sum(t.get("epic") == e["id"] and t["status"] == "proposed" for t in tasks.values())
        if left:
            print(f"{e['id']} is {e['status']}; its {left} proposed task(s) aren't approved yet: "
                  f"`ergon approve {e['id']}` again approves them")
    if count:  # publish, so the other clones see this approval
        sync_for_count([t["id"] for t in todo], after=True)
    if run and run["id"] not in failed:
        commands_after_approval(run["id"], digest, block, waiting, me)
    elif not run:
        point_to_commands([t for t in todo if t["id"] not in waiting + failed])
    refuse_unverified(failed)


# ---------- running a human task's Commands block on approval (T-843) ----------

COMMANDS_ENV = "ERGON_COMMANDS"  # the task's ID while its Commands block runs: approve runs no block inside one
COMMANDS_STEP_ENV = "ERGON_COMMANDS_STEP"  # the file each command of the block writes its number to as it starts


def commands_target(ids, tasks):
    """The human task whose Commands block this `ergon approve` runs, or None. It is one task named alone
    by its ID. It is a proposed, ready or blocked human task whose fenced shell block holds a command.
    An epic ID, several IDs and `review -i` run nothing: they name the direct approval (point_to_commands)."""
    ids = list(dict.fromkeys(ids))
    t = tasks.get(ids[0]) if len(ids) == 1 else None
    if not t or _config.difficulty(t.get("tier")) != "human" or t["status"] not in ("proposed", "ready", "blocked"):
        return None
    block = _tasks.commands_block(t)
    return t if block and block_commands(block) else None


def point_to_commands(approved):
    """Name the direct approval that runs the Commands block of each human task in `approved`."""
    for t in approved:
        if (not _tasks.is_epic(t) and t["status"] not in ("done", "dropped")
                and _config.difficulty(t.get("tier")) == "human" and _tasks.commands_block(t)):
            print(f"{t['id']} has a Commands block: `ergon approve {t['id']}` runs it, verifies the work "
                  f"and closes {t['id']} on a pass")


def commands_ran(t):
    """The `commands` history row that says t's block ran to its end for t's brief as it is now, or None."""
    d = _tasks.brief_digest(t)
    return next((r for r in reversed(_history.read()) if r.get("event") == "commands"
                 and r.get("task") == t["id"] and r.get("digest") == d), None)


def commands_verb(t):
    """What y does to t's commands, for the prompt."""
    return "skip its commands, as they ran for this brief already" if commands_ran(t) else "run its commands"


def print_commands(t, block):
    """Show the Commands block that y runs, in full, and what y does."""
    if commands_ran(t):
        print("      commands: this block ran to its end for this brief already; y doesn't run it again:")
    else:
        print(f"      commands: y runs this block with `sh -e` in {_config.HOME}, printing each command first:")
    print(block, end="")
    print(f"      then a read-only agent verifies the work against the brief. Only its pass closes {t['id']} as done.")


def block_commands(block):
    """The commands of a fenced shell block, in order: its logical lines, less blank and comment lines.
    A line ending in a backslash goes on into the next. If one of them isn't a whole command alone (it
    holds a heredoc, or `sh -n` refuses it), the block's whole script is its one command."""
    script = block.rstrip("\n").split("\n")[1:-1]
    cmds, cur = [], []
    for line in script:
        if not cur and (not line.strip() or line.lstrip().startswith("#")):
            continue
        cur.append(line)
        if not line.endswith("\\"):
            cmds.append("\n".join(cur))
            cur = []
    if cur:
        cmds.append("\n".join(cur))
    whole = any("<<" in c or subprocess.run(["sh", "-n", "-c", c], capture_output=True).returncode for c in cmds)
    return ["\n".join(script)] if whole else cmds


def run_block(tid, cmds):
    """Run cmds as one `sh -e` script in the main checkout, on this terminal. The script uses this
    process's stdin, stdout and stderr, so a command's own prompts still ask. Each command is printed as it starts.
    Holds no lock, so an ergon command in the block can take the state lock. Returns (exit code, the
    number of the last command that started)."""
    with tempfile.TemporaryDirectory(prefix="ergon-commands-") as tmp:
        step, script = Path(tmp) / "step", Path(tmp) / "commands.sh"
        script.write_text("".join(f"printf '%s\\n' {n} >\"${COMMANDS_STEP_ENV}\"\n"
                                  f"printf '+ %s\\n' {shlex.quote(c)}\n{c}\n" for n, c in enumerate(cmds, 1)))
        sys.stdout.flush()
        code = subprocess.run(["sh", "-e", str(script)], cwd=_config.HOME,
                              env={**os.environ, COMMANDS_ENV: tid, COMMANDS_STEP_ENV: str(step)}).returncode
        started = step.read_text().strip() if step.exists() else ""
    return code, int(started) if started.isdigit() else 0


def commands_lock(tid):
    """Held while tid's block and its verification run, so a second approve of tid refuses instead of
    running them twice. The caller closes the file it returns."""
    folder = _config.RUNS / "commands"
    folder.mkdir(parents=True, exist_ok=True)
    f = open(folder / tid, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit(f"refused: another `ergon approve {tid}` runs or verifies its commands now; nothing ran")
    return f


def commands_wait(t, tasks):
    """What t waits for before its commands may run, or ""."""
    if t["status"] != "blocked" and _tasks.deps_done(t, tasks):
        return ""
    left = ([d for d in t.get("depends") or [] if tasks.get(d, {}).get("status") != "done"]
            or [f"{d}'s code" for d, _ in _tasks.code_holds(t, tasks)])
    return f"waits for {', '.join(left) or 'its dependencies'}"


def commands_problem(tid, digest, block):
    """Why tid's commands, its verification or its close may not go on now, or "". Reads tid under the lock."""
    with _gitops.state_lock():
        tasks = _tasks.load(_config.ITEMS)
    t = tasks.get(tid)
    if not t:
        return f"{tid} is gone"
    if t["status"] != "ready":
        return f"{tid} is {t['status']}"
    if _tasks.brief_digest(t) != digest or _tasks.commands_block(t) != block:
        return f"{tid}'s brief changed after it was shown"
    return commands_wait(t, tasks) and f"{tid} {commands_wait(t, tasks)}"


def note_failure(tid, note):
    """Write `note` on tid and exit nonzero. tid stays approved and ready."""
    with _gitops.state_lock():
        t = _tasks.load(_config.ITEMS).get(tid)
        if t:
            _worker.add_note(t, note, who="approve")
            _tasks.dump(t, _tasks.TASK_KEYS)
    raise SystemExit(f"{tid}: {note}")


def commands_after_approval(tid, digest, block, waiting, me):
    """After approve stamped tid: run its commands, or say what it waits for."""
    if tid in waiting:
        print(f"{tid} waits for another approver, so nothing ran. "
              f"Once it is approved, `ergon approve {tid}` runs its commands.")
        return
    tasks = _tasks.load(_config.ITEMS)
    wait = tasks.get(tid) and tasks[tid]["status"] == "ready" and commands_wait(tasks[tid], tasks)
    if wait:
        print(f"{tid} {wait}, so nothing ran. Once they are done, `ergon approve {tid}` runs its commands.")
        return
    run_commands(tid, digest, block, me)


def retry_commands(t, tasks):
    """`ergon approve` of a human task approved already. Ask again, then run its commands and verify the
    work. If they ran for this brief, only verify. Close it on a pass. Its approval stands and is reused."""
    tid = t["id"]
    if os.environ.get(COMMANDS_ENV):
        print(f"{tid}: a Commands block is running, so nothing runs here. {tid}'s approval stands.")
        return
    wait = commands_wait(t, tasks)
    if wait:
        raise SystemExit(f"{tid} {wait}, so nothing ran. Once they are done, `ergon approve {tid}` runs its commands.")
    signing()  # refuse before the prompt, not after the commands, if the close couldn't be signed
    block = _tasks.commands_block(t)
    print(_tasks.line(t, tasks) + "  (approved: the approval stands)")
    print_commands(t, block)
    me = approver()
    if not human_gate(f"{tid}: as {me}, {commands_verb(t)}, verify the work and close it on a pass?"):
        raise SystemExit("aborted")
    run_commands(tid, _tasks.brief_digest(t), block, me)


def run_commands(tid, digest, block, me):
    """After y at approve's prompt: run human task tid's Commands block, verify the work and close tid
    on a pass. `digest` and `block` are tid's brief digest and block as the prompt showed them. Returns
    once tid is closed; raises SystemExit on any failure, and tid stays approved and ready.

    Invariants, checked in tests/test_gates.py TestHumanCommands:
    - The block runs only after y for this exact brief, from a human terminal: ask refuses an agent shell.
      It never runs inside a running block (COMMANDS_ENV), and one approve at a time runs it (commands_lock).
    - A `commands` row for this brief digest means the block ran to its end. It never runs again for
      that brief, and a retry goes straight to verification.
    - No state lock is held while the block or the verifier runs.
    - A close inside the block stands: no verification and no second close. Otherwise only the
      verifier's explicit pass closes tid, through close() itself: its signing, history, release of
      waiting tasks and epic check."""
    held = commands_lock(tid)
    try:
        why = commands_problem(tid, digest, block)
        if why:
            raise SystemExit(f"nothing ran: {why}")
        if not commands_ran(_tasks.load(_config.ITEMS)[tid]):
            cmds = block_commands(block)
            code, n = run_block(tid, cmds)
            if code:
                what = (f"command {n} of {len(cmds)}, `{cmds[n - 1]}`," if 0 < n <= len(cmds) else "the block")
                note_failure(tid, f"commands failed: {what} exited {code}, and nothing after it ran. "
                                  f"`ergon approve {tid}` runs the whole block again.")
            with _gitops.state_lock():
                t = _tasks.load(_config.ITEMS).get(tid)
                if t:
                    _history.record("commands", t, by=me, digest=digest, count=len(cmds))
            print(f"{tid}: its Commands block ran to its end")
        t = _tasks.load(_config.ITEMS).get(tid)
        if t and t["status"] in ("done", "dropped"):
            print(f"{tid} was closed as {t['status']} by its Commands block, so nothing verifies or closes it again")
            return
        why = commands_problem(tid, digest, block)
        if why:
            raise SystemExit(f"nothing verified: {why}")
        from . import review as _review
        print(f"{tid}: a read-only agent verifies the work now")
        sys.stdout.flush()
        info = _review.verify_human(_tasks.load(_config.ITEMS)[tid], block)
        if info["verdict"] != "pass":
            note_failure(tid, f"verification failed: {info['reason']} (log: {info['log']}). "
                              f"`ergon approve {tid}` verifies again without running the commands again.")
        why = commands_problem(tid, digest, block)
        if why:
            raise SystemExit(f"verified, but not closed: {why}")
        close(argparse.Namespace(ids=[tid], as_="done", reason=f"the task-verify agent passed its work after its "
                                 f"Commands block ran (log: {info['log']})"), confirmed=True)
    finally:
        held.close()


ORDER_KEY = "order"


def place_order(ids, how, me=None):
    """T-775: set the start order (`order:`, read by priority.sort_key) of tasks `ids`, in that order.
    how: "front" (ahead of every placed task), "back" (behind the placed tasks, ahead of the score:
    an approved batch), "last" (after all others) or "clear". Refuses (SystemExit) the whole
    command for an unknown, done or dropped ID. Needs no signature: order:, like cod:, is not in
    the brief digest, so it moves only work a human approved and never un-approves it. Takes the
    state lock. Invariant: placed tasks hold distinct integers, so a place is never ambiguous."""
    ids = list(dict.fromkeys(ids))
    with _gitops.state_lock():
        tasks = _tasks.load(_config.ITEMS)
        bad = [i for i in ids if i not in tasks or tasks[i]["status"] in ("done", "dropped")]
        if bad:
            raise SystemExit(f"refused: {', '.join(bad)} is not an open task; nothing was ordered")
        me = approver() if me is None else me
        held = [_priority.order_place(t)[1] for t in tasks.values() if t["id"] not in ids
                and t["status"] not in ("done", "dropped") and _priority.order_place(t)[0] == 0]
        for n, i in enumerate(ids):
            t = tasks[i]
            if how == "clear":
                t.pop(ORDER_KEY, None)
            elif how == "last":
                t[ORDER_KEY] = _priority.LAST
            elif how == "front":
                t[ORDER_KEY] = str(min(held, default=0) - len(ids) + n)
            else:
                t[ORDER_KEY] = str(max(held, default=-1) + 1 + n)
            _tasks.dump(t, _tasks.TASK_KEYS)
            _history.record("ordered", t, by=me, order=t.get(ORDER_KEY, ""))


def order(args):
    if in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A human orders tasks from their own terminal.")
    how = "last" if args.last else "clear" if args.clear else "front"
    place_order(args.ids, how)
    tasks = _tasks.load(_config.ITEMS)
    for i in dict.fromkeys(args.ids):
        print(f"{i}: {_tasks.order_text(tasks[i]) or 'no place (the score decides)'}")


def sync_for_count(ids, after=False, what="approval"):
    """Shared mode, around approving two-person tasks: sync, so the count includes approvals other
    clones published, and so they see this one. A failure is reported, not fatal: counting fewer
    approvals than were made only ever leaves a task waiting, and an approval of a stale brief
    doesn't verify once the newer one merges in. Refuses if the sync renumbered one of `ids`, so
    a named ID never comes to mean another task. Refuses in an agent shell or on a task branch
    first, as `ergon sync` does: this runs before approve's prompt, which would refuse an agent
    only after the push."""
    _shared.refuse()
    try:
        moved = _shared.sync_core(quiet=True)
    except SystemExit as err:
        print(f"warning: couldn't sync ({err}); " + (
            f"run `ergon sync` to publish this {what}" if after else
            "approvals published from other clones since the last sync aren't counted" if what == "approval" else
            "acting on the state as last fetched"))
        return
    hit = [f"{o} is now {moved[o]}" for o in ids if o in moved]
    if hit:
        raise SystemExit(f"refused: the sync renumbered {'; '.join(hit)}. Check the new IDs, then run the command again.")


POLICY_HEAD = "# Policies\n\nSettled review findings, written by a human (`ergon review -i`, p). Workers and reviewers read them.\n\n## Stances\n"


def vetoed(t):
    """A task whose findings a human may settle as a policy: held in `review`, or blocked on a review veto."""
    return t["status"] == "review" or (
        t["status"] == "blocked" and re.search(r"\breview \(\w+\) failed:", _report.last_note(t)))


def write_policy(t):
    """Prompt for a policy from t's last review finding and append it to the policies file."""
    finding = _report.last_note(t)
    print(f"\nfinding: {finding or '(the task is held in review)'}")
    title = ask("policy title: ")
    why = ask("why: ") if title else ""
    applies = ask("applies to: ") if title else ""
    if not title:
        print("no title; nothing written")
        return False
    path = _config.POLICIES
    text = path.read_text() if path.exists() else POLICY_HEAD
    n = max([int(m) for m in re.findall(r"^### P-(\d+)\b", text, re.M)] or [0]) + 1
    entry = (f"\n### P-{n} {title}\n- **Why:** {why}\n- **Applies to:** {applies}\n"
             f"- **Examples:** {t['id']}: {finding}\n- **Decided:** {approver()} {_tasks.today()}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + "\n" + entry)
    if ask(f"P-{n} written to {path.relative_to(_config.HOME)}. open $EDITOR to refine it? [y/N] ").lower() == "y":
        subprocess.run([os.environ.get("EDITOR", "vi"), str(path)])
    return True


def review_brief(e, at, tasks, apr, tally):
    """One epic brief in the interactive review, while its approval is due (`brief_due`): show
    its Why, When it's done, Goal, Out of scope and Constraints and offer to approve it, which
    approves the brief alone as `ergon approve E-NNN` does (signed in shared mode; its tasks stay
    proposed), reject it (a proposed brief only: drops it as `ergon reject E-NNN` does), edit it,
    or skip it. Returns False on quit."""
    while brief_due(e, apr):
        why = apr.problem(e) if e["status"] == "open" else ""
        print(f"\n{'=' * 78}\n{at}  {e['id']}  {e['title']}  (epic brief, {e['status']})"
              + (f"\n(approve again: {why})" if why else "") + "\n")
        print_brief(e)
        kids = sum(t.get("epic") == e["id"] and t["status"] == "proposed" for t in tasks.values())
        if kids:
            print(f"\n(approving it approves the brief only: its {kids} proposed task(s) stay proposed)")
        can_reject = e["status"] == "proposed"  # an open epic is already approved: not a drop
        choice = ask(f"\n{e['id']} [epic]  [a]pprove  " + ("[r]eject  " if can_reject else "")
                     + "[e]dit  [s]kip  [q]uit > ").lower()
        if choice == "r" and can_reject:
            try:
                sign = signing()
            except SystemExit as err:
                print(err)
                continue
            reason = ask("reason: ")
            if not reason:
                print("give a reason: a dropped brief keeps why it was dropped")
                continue
            with _gitops.state_lock():
                if sign:
                    _shared.commit_pending()  # hand edits go in a commit of their own
                try:  # T-553: onto its file as it reads now, unless its status moved meanwhile
                    e, = reread([e], same_status, "reject")
                    e["status"] = "dropped"
                    e["_body"] = e["_body"].rstrip() + f"\n\nRejected {_tasks.today()}: {reason}\n"
                    # [signing]: signed before it's written (T-229)
                    sig = _gitops.sign_decisions([("reject", e["id"], _gitops.ended_digest("reject", e))])
                except SystemExit as err:  # nothing written: the brief is as its file says
                    e = _tasks.parse(e["_path"])
                    print(err)
                    continue
                _tasks.dump(e, _tasks.EPIC_KEYS)
                if sign:
                    _gitops.sign_state("reject", [f"{_gitops.REJECT_TRAILER}: {e['id']}"], [e["_path"]])
            _history.record("rejected", e, by=approver(), reason=reason, **{"from": "proposed", "to": "dropped"}, **sig)
            tally["dropped"] += 1
            return True
        if choice == "a":
            try:  # shared mode: refuses, approving nothing, unless the approval would verify
                approve_ready()
                stamped = [e]
                stamp_approved(stamped)
            except SystemExit as err:
                print(err)
                e = _tasks.parse(e["_path"])  # T-514: it may have changed meanwhile; go on with what its file says
                continue
            result = "don't verify" if unverified(stamped) else "approved"  # T-891: stamp_approved said why
            tally[result] = tally.get(result, 0) + 1
            if _config.SHARED and _config.TWO_PERSON:  # publish it, as `approve` does
                sync_for_count([e["id"]], after=True)
            return True
        if choice == "e":
            subprocess.run([os.environ.get("EDITOR", "vi"), str(e["_path"])])
            with _gitops.state_lock():  # shared mode: commits the edit
                e = _tasks.parse(e["_path"])
            if not brief_due(e, apr):
                print(f"{e['id']} is now {e['status']}; moving on")
        elif choice == "s":
            tally["skipped"] += 1
            return True
        elif choice == "q":
            return False
    return True


def review_interactive(args):
    """HUMAN ONLY: walk the proposed queue one item at a time (an epic whose brief is due, by
    `brief_due`, comes before its tasks, offering `a`: approve the brief alone, as approving the
    epic's ID does), then tasks waiting on an answer to their worker's question (offering `a`:
    answer it, as `ergon answer` does), then blocked tasks whose diagnosis suggests closing them
    (review_close), then tasks whose review vetoed them (offering `p`: save the finding as a
    policy). A proposed task with options offers `c`: choose one (the choice
    alone; `a` still approves, and is refused until it has a choice). Every answer lands
    immediately."""
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    held = _shared.unpublished([t["id"] for t in tasks.values() if t["status"] == "proposed"]
                               + [t["epic"] for t in tasks.values() if t["status"] == "proposed" and t.get("epic")]
                               + [e["id"] for e in epics.values() if e.get("status") in ("proposed", "open")])
    if held:  # sync first, then look at the queue again (IDs may have changed)
        print(f"{', '.join(held)} not published yet: syncing first")
        try:
            _shared.sync_core()
        except SystemExit as err:
            print(f"sync failed ({err}); unpublished tasks are left out of this review")
        tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
        held = set(_shared.unpublished(list(tasks) + list(epics)))
        if held:
            print(f"refused, not published to {_shared.remote()}: {', '.join(sorted(held))}")
    else:
        held = set()
        if _config.SHARED:  # see the latest briefs and approvals, as approve does
            sync_for_count([t["id"] for t in tasks.values() if t["status"] == "proposed"]
                           + [e["id"] for e in epics.values() if e.get("status") == "proposed"])
            tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    apr = _gitops.approvals()  # None in local mode; in shared mode, which approvals verify
    pick = lambda t: (t["id"] not in held and (not args.epic or t.get("epic") == args.epic) and (not args.tier or t["tier"] == args.tier))
    # an epic's brief has no tier, and comes before its own tasks: approving it is what opens them
    order = lambda t: (t["id"], "") if _tasks.is_epic(t) else (t.get("epic") or "~", t["id"])
    briefs = [e for e in epics.values() if brief_due(e, apr) and e["id"] not in held
              and (not args.epic or e["id"] == args.epic) and not args.tier]
    queue = sorted(briefs + [t for t in tasks.values() if t["status"] == "proposed" and pick(t)], key=order)
    queue += sorted((t for t in tasks.values() if _tasks.is_asking(t) and pick(t)), key=order)
    rows = _history.read() if any(_tasks.is_blocked(t) for t in tasks.values()) else []
    closing = {t["id"] for t in tasks.values() if _tasks.close_suggestion(t, rows) and pick(t)}
    queue += sorted((tasks[i] for i in closing), key=order)
    queue += sorted((t for t in tasks.values() if vetoed(t) and not _tasks.is_asking(t) and pick(t)
                     and t["id"] not in closing), key=order)
    if not queue:
        raise SystemExit("nothing awaiting approval or an answer")
    tally = {"approved": 0, "dropped": 0, "answered": 0, "skipped": 0, "policies": 0}
    try:
        for i, t in enumerate(queue, 1):
            if _tasks.is_epic(t):
                if not review_brief(t, f"[{i}/{len(queue)}]", tasks, apr, tally):
                    print("  ".join(f"{k} {v}" for k, v in tally.items()))
                    return
                continue
            if _tasks.is_asking(t):
                epic = epics.get(t.get("epic"))
                print(f"\n{'=' * 78}\n[{i}/{len(queue)}]  {t['id']}  {t['title']}  (asking)"
                      f"\n{epic['id'] + '  ' + epic['title'] if epic else '(no epic)'}")
                show_questions(t)
                while True:
                    choice = ask(f"\n{t['id']} [{t['tier']}]  [a]nswer  [s]kip  [q]uit > ").lower()
                    if choice == "a":
                        try:
                            answer_task(t)
                            tally["answered"] += 1
                        except SystemExit as err:  # no answer, not confirmed, or moved on meanwhile: nothing written
                            if str(err).startswith("refused"):  # ask()'s agent-shell / no-tty refusal ends the review
                                raise
                            print(err)
                            tally["skipped"] += 1
                        break
                    if choice == "s":
                        tally["skipped"] += 1
                        break
                    if choice == "q":
                        print("  ".join(f"{k} {v}" for k, v in tally.items()))
                        return
                continue
            if t["id"] in closing:
                if not review_close(t["id"], f"[{i}/{len(queue)}]", tally):
                    print("  ".join(f"{k} {v}" for k, v in tally.items()))
                    return
                continue
            while t["status"] != "proposed":
                print(f"\n{'=' * 78}\n[{i}/{len(queue)}]  {t['id']}  {t['title']}  ({t['status']})\n")
                print(_report.last_note(t) or "(held in review)")
                choice = ask(f"\n{t['id']}  [p]olicy from this finding  [s]kip  [q]uit > ").lower()
                if choice == "p":
                    tally["policies"] += write_policy(t)
                    break
                if choice == "s":
                    tally["skipped"] += 1
                    break
                if choice == "q":
                    print("  ".join(f"{k} {v}" for k, v in tally.items()))
                    return
            while t["status"] == "proposed":
                epic = epics.get(t.get("epic"))
                print(f"\n{'=' * 78}\n[{i}/{len(queue)}]  {epic['id'] + '  ' + epic['title'] if epic else '(no epic)'}\n")
                print(_tasks.rendered_text(t).rstrip())
                from . import serve as _serve  # T-388: an agent's reading of the brief, from `ergon restate`
                restated = _serve.restate_lines(t, indent="")
                if restated:
                    print("\n" + "\n".join(restated))
                waits = [d for d in t.get("depends") or [] if tasks.get(d, {}).get("status") != "done"]
                if waits:
                    print(f"\n(waits on {', '.join(waits)})")
                if apr and _tasks.two_person(t):
                    print(f"\n(two-person: {apr.tally(t)})")
                has_opts = _tasks.has_options(t)
                if has_opts:
                    print("\n" + (f"(chosen {_tasks.choice_text(t)})" if _tasks.choice_text(t) else
                                  "(options and no choice yet: [c]hoose one before approving)"))
                choice = ask(f"\n{t['id']} [{t['tier']}]  [a]pprove  " + ("[c]hoose  " if has_opts else "")
                             + "[r]eject  [t]ier  [e]dit  [s]kip  [q]uit > ").lower()
                if choice == "c" and has_opts:
                    try:
                        choose_task(t)
                        tally["chosen"] = tally.get("chosen", 0) + 1
                    except SystemExit as err:  # nothing picked, not confirmed, or moved on: nothing written
                        if str(err).startswith("refused"):  # ask()'s agent-shell / no-tty refusal ends the review
                            raise
                        print(err)
                    t = _tasks.parse(t["_path"])
                    continue
                if choice == "a":
                    why = _tasks.choice_problem(t)
                    if why:
                        print(f"refused: {why}")
                        continue
                    try:  # shared mode: refuses, approving nothing, unless the approval would verify
                        approve_ready()
                        stamped = [t]
                        waiting = stamp_approved(stamped)
                        failed = unverified(stamped)
                        if not waiting and not failed:  # T-843: review -i runs no commands; it names the approval that does
                            point_to_commands(stamped)
                    except SystemExit as err:
                        print(err)
                        t = _tasks.parse(t["_path"])  # T-514: it may have changed meanwhile; show what its file says
                        continue
                    if failed:  # T-891: signed, but it doesn't count; stamp_approved said why
                        tally["don't verify"] = tally.get("don't verify", 0) + 1
                    elif waiting:  # a two-person task still waiting for another approver: `2 of 3 1`
                        count = stamped[0].get("_count", "waiting")
                        tally[count] = tally.get(count, 0) + 1
                    else:
                        tally["approved"] += 1
                    if _config.TWO_PERSON:  # publish it, so the other approvers see it
                        sync_for_count([t["id"]], after=True)
                    break
                if choice == "r":
                    try:
                        sign = signing()
                    except SystemExit as err:
                        print(err)
                        continue
                    reason = ask("reason: ")
                    if not reason:
                        print("give a reason: a dropped task keeps why it was dropped")
                        continue
                    with _gitops.state_lock():
                        if sign:
                            _shared.commit_pending()  # hand edits go in a commit of their own
                        try:  # T-553: onto its file as it reads now, unless its status moved meanwhile
                            t, = reread([t], same_status, "reject")
                            t["status"] = "dropped"
                            t["_body"] = t["_body"].rstrip() + f"\n\nRejected {_tasks.today()}: {reason}\n"
                            # [signing]: signed before it's written (T-229)
                            sig = _gitops.sign_decisions([("reject", t["id"], _gitops.ended_digest("reject", t))])
                        except SystemExit as err:  # nothing written: the task is as its file says
                            t = _tasks.parse(t["_path"])
                            print(err)
                            continue
                        freed = release_retries({t["id"]}, reason).get(t["id"], [])  # T-361, before t is written
                        _tasks.dump(t, _tasks.TASK_KEYS)
                        if sign:
                            _gitops.sign_state("reject", [f"{_gitops.REJECT_TRAILER}: {t['id']}"],
                                               [t["_path"]] + [d["_path"] for d in freed])
                    _history.record("rejected", t, by=approver(), reason=reason, **{"from": "proposed", "to": "dropped"},
                                    **({"released": [d["id"] for d in freed]} if freed else {}), **sig)
                    for d in freed:
                        print(f"  {d['id']} no longer waits on {t['id']}: its diagnosis's retry runs at the next dispatch")
                    tally["dropped"] += 1
                    break
                if choice == "t":
                    tier = _config.difficulty(ask(f"tier {_tasks.TIERS}: ").lower())
                    if tier not in _tasks.TIERS:
                        print(f"not a tier: {tier!r}")
                        continue
                    t["tier"] = tier
                    t["tier_why"] = ask(f"tier_why (enter keeps {t.get('tier_why')!r}): ") or t.get("tier_why", "")
                    with _gitops.state_lock():
                        _tasks.dump(t, _tasks.TASK_KEYS)
                elif choice == "e":
                    subprocess.run([os.environ.get("EDITOR", "vi"), str(t["_path"])])
                    with _gitops.state_lock():  # shared mode: commits the edit
                        t = _tasks.parse(t["_path"])
                    if t["status"] != "proposed":
                        print(f"{t['id']} is now {t['status']}; moving on")
                        break
                elif choice == "s":
                    tally["skipped"] += 1
                    break
                elif choice == "q":
                    print("  ".join(f"{k} {v}" for k, v in tally.items()))
                    return
    finally:  # publish what was decided, also when the person quits early
        if _config.SHARED and any(v for k, v in tally.items() if k not in ("skipped", "policies")):
            sync_for_count([], after=True, what="decision")
    print("\n" + "  ".join(f"{k} {v}" for k, v in tally.items()))


def review_close(tid, at, tally):
    """HUMAN ONLY: one step of the interactive review, for blocked task tid whose diagnosis suggests
    closing it (tasks.close_suggestion). Offers close as done, close as dropped, retry, skip and quit.
    Returns False on quit. Invariants: a close is `close` itself, so it has one confirmation, one
    signature and the same checks as `ergon close`. A retry is the move `ergon set ID status=ready`
    makes. Both read the task again first."""
    while True:
        tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
        t = tasks.get(tid)
        s = t and _tasks.close_suggestion(t, _history.read())
        if not s:
            print(f"{tid} is now {t['status'] if t else 'gone'}, with no close suggestion; moving on")
            return True
        epic = epics.get(t.get("epic"))
        print(f"\n{'=' * 78}\n{at}  {tid}  {t['title']}  (blocked)"
              f"\n{epic['id'] + '  ' + epic['title'] if epic else '(no epic)'}\n\nclose {_tasks.close_text(s, tasks)}")
        choice = ask(f"\n{tid} [{t['tier']}]  close as [d]one  close as dropped [x]  [r]etry  [s]kip  [q]uit > ").lower()
        if choice in ("d", "x"):
            reason = ask("reason (enter keeps the evidence above): ") or s["evidence"]
            try:
                close(argparse.Namespace(ids=[tid], as_="done" if choice == "d" else "dropped", reason=reason))
            except SystemExit as err:  # not confirmed, no signing key, or moved on meanwhile: nothing written
                print(err)
                continue
            tally["closed"] = tally.get("closed", 0) + 1
            return True
        if choice == "r":
            try:
                with _gitops.state_lock("set"):
                    if not _tasks.close_suggestion(_tasks.load(_config.ITEMS).get(tid) or {}, _history.read()):
                        raise SystemExit(f"{tid} changed meanwhile; nothing written")
                    setf(argparse.Namespace(id=tid, pairs=["status=ready"]))
            except SystemExit as err:
                print(err)
                continue
            waits = [d for d in t.get("depends") or [] if tasks.get(d, {}).get("status") != "done"]
            print(f"{tid}: now ready" + (f"; it still waits on {', '.join(waits)}" if waits else ""))
            tally["retried"] = tally.get("retried", 0) + 1
            return True
        if choice == "s":
            tally["skipped"] += 1
            return True
        if choice == "q":
            return False


def release_retries(dropped, reason):
    """T-361: rejecting a proposed human task that a diagnosis's retry still waits on
    (tasks.retry_waits: the question its block filed) takes it out of that task's depends:, with
    a Note, so the retry runs at the next dispatch. Call it under the state lock, before the
    dropped tasks are written as dropped (retry_waits reads them as proposed). Any other task
    that depends on a dropped one is left as it is. Writes each released task; returns
    {dropped id: [released task, ...]}."""
    out = {}
    if not dropped:
        return out
    tasks, rows = _tasks.load(_config.ITEMS), _history.read()
    for d in sorted(tasks.values(), key=lambda x: x["id"]):
        hid = _tasks.retry_waits(d, tasks, rows)
        if hid not in dropped:
            continue
        d["depends"] = [x for x in d.get("depends") or [] if x != hid]
        _worker.add_note(d, f"{hid}, the question its block filed, was rejected by {approver()} ({reason}); "
                              f"the diagnosis's retry no longer waits on it", who="review")
        _tasks.dump(d, _tasks.TASK_KEYS)
        out.setdefault(hid, []).append(d)
    return out


def reject(args):
    """HUMAN ONLY. A proposed task is dropped. A task in `review` goes back to `ready` with the
    reason in its Notes; its branch and worktree stay, so the next dispatch picks up from them
    and its worker is told why. --reason is required on both: a drop keeps why it was dropped,
    and a send-back is what the next worker is told to fix. An epic ID whose brief is proposed
    drops the brief alone, as approving it approves the brief alone: its proposed tasks stay
    proposed, and aren't offered or started while the epic is dropped (`_tasks.epic_problem`);
    naming the epic again drops them. On any other epic, its ID names its proposed tasks.
    Dropping the human task a diagnosis's retry still waits on releases that retry (release_retries)."""
    if _config.SHARED:  # act on the latest state, and publish the result
        sync_for_count(args.ids, what="rejection")
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    briefs = [epics[i] for i in dict.fromkeys(args.ids) if i in epics and epics[i].get("status") == "proposed"]
    named = targets([i for i in args.ids if i not in {e["id"] for e in briefs}], tasks, epics)
    todo = [t for t in named if t["status"] == "proposed"]
    back = [t for t in named if t["status"] == "review"]
    if not briefs and not todo and not back:
        raise SystemExit("nothing in `proposed` or `review` among those ids")
    # shared mode: the branch is only in the clone dispatch held it on, so only that clone can reject it
    away = {t["id"]: who for t in back
            if (who := _tasks.held_elsewhere(t)) and not _gitops.branch_exists(_config.TASK_BRANCH + t["id"])}
    if away:
        back = [t for t in back if t["id"] not in away]
        said = "\n".join(f"refused: {tid} is held on {who}: reject it there" for tid, who in away.items())
        if not briefs and not todo and not back:
            raise SystemExit(said)
        print(said)
    args.reason = args.reason.strip()
    if not args.reason:
        raise SystemExit("rejecting needs a --reason: a drop keeps why it was dropped, and a send-back "
                         "is what the next worker is told to fix")
    sign = signing()
    named_ids = {t["id"] for t in todo}
    for e in briefs:
        print(f"  {e['id']}  epic    {e['title']}  (its brief: proposed -> dropped)")
        print_brief(e)
        kids = sum(t.get("epic") == e["id"] and t["status"] == "proposed" and t["id"] not in named_ids for t in tasks.values())
        if kids:
            print(f"      (the brief only: its {kids} proposed task(s) stay proposed, and aren't offered or "
                  f"started while it's dropped; naming {e['id']} again drops them)")
    for t in todo + back:
        print(_tasks.line(t, tasks) + ("  (review -> ready)" if t in back else ""))
    what = " and ".join(x for x in (f"drop {len(briefs)} epic brief(s)" if briefs else "",
                                    f"drop {len(todo)} proposed" if todo else "",
                                    f"send {len(back)} in review back to ready" if back else "") if x)
    if not human_gate(f"{what[0].upper() + what[1:]}?"):
        raise SystemExit("aborted")
    with _gitops.state_lock():  # in shared mode, commits the change on the state branch, signed
        if sign:
            _shared.commit_pending()  # hand edits go in a commit of their own, not the signed one
        # T-553 (as T-514 for approve and close): write onto each file as it reads now, not the copy
        # shown at the prompt; one whose status moved meanwhile (dispatch landed it, a `set`) is left
        # out. Its brief may differ: the signed decision below is over the brief written.
        fresh = {t["id"]: t for t in reread(briefs + todo + back, same_status, "reject")}
        briefs, todo, back = ([fresh[t["id"]] for t in ts if t["id"] in fresh] for ts in (briefs, todo, back))
        # T-572: keep the rejected diff (only git diff, offline) before anything is written, and only
        # for a send-back that survived the re-read: one left out has no incident row.
        for t in back:
            try:
                ibase, _wt, ibranch, ipubs = held_branch(t, epics)
                _weakening.save_incident(t, "reject", args.reason, ibase, ibranch, ipubs)
            except _gitops.GitError as err:
                print(f"ergon: no incident saved for {t['id']}: {err}", file=sys.stderr)
        for t in briefs + todo:
            t["status"] = "dropped"
            t["_body"] = t["_body"].rstrip() + f"\n\nRejected {_tasks.today()}: {args.reason}\n"
        for t in back:
            t["status"] = "ready"
            _worker.add_note(t, f"rejected by {approver()}: {args.reason}", who="review")
        # [signing]: one signature over what this rejection writes, before any of it is written (T-229)
        sig = _gitops.sign_decisions([("reject", t["id"], _gitops.ended_digest("reject", t)) for t in briefs + todo]
                                     + [("reject", t["id"], _gitops.sent_back_digest(t)) for t in back])
        freed = release_retries({t["id"] for t in todo}, args.reason)  # before todo is written as dropped
        for t in briefs + todo + back:
            _tasks.dump(t, _tasks.EPIC_KEYS if _tasks.is_epic(t) else _tasks.TASK_KEYS)
        if sign:
            _gitops.sign_state("reject", [f"{_gitops.REJECT_TRAILER}: {t['id']}" for t in briefs + todo + back],
                               [t["_path"] for t in briefs + todo + back]
                               + [d["_path"] for ds in freed.values() for d in ds])
        for t in briefs + todo:
            _history.record("rejected", t, by=approver(), reason=args.reason, **{"from": "proposed", "to": "dropped"},
                            **({"released": [d["id"] for d in freed[t["id"]]]} if t["id"] in freed else {}), **sig)
            for d in freed.get(t["id"], []):
                print(f"  {d['id']} no longer waits on {t['id']}: its diagnosis's retry runs at the next dispatch")
        for t in back:
            _history.record("rejected", t, by=approver(), reason=args.reason, **{"from": "review", "to": "ready"}, **sig)
    print(", ".join(x for x in (f"dropped {len(briefs)} epic brief(s)" if briefs else "",
                                f"dropped {len(todo)}" if todo else "",
                                f"sent {len(back)} back to ready" if back else "") if x))
    if _config.SHARED:
        sync_for_count(args.ids, after=True, what="rejection")


def held_branch(t, epics):
    """(base, worktree, branch, companion worktrees) of a task dispatch held at `review`, as
    land() takes them. Raises GitError if its branch is gone."""
    branch = _config.TASK_BRANCH + t["id"]
    if not _gitops.branch_exists(branch):
        raise _gitops.GitError(f"{t['id']}: no branch {branch} to land; `ergon reject {t['id']} --reason R` "
                       f"sends it back to ready")
    base = _worker.base_branch(t, epics)
    wt = Path(_gitops.worktrees().get(branch) or _config.WORKTREES / t["id"])
    pubs = []
    for c in _config.COMPANIONS:
        if not _nested.companion_touch(t, c):
            continue
        if not _gitops.branch_exists(branch, c["path"]):
            raise _gitops.GitError(f"{t['id']}: no {c['name']} branch {branch}, though its touches: names {c['name']}")
        pubs.append((c, Path(_gitops.worktrees(c["path"]).get(branch) or wt / c["rel"])))
    return base, wt, branch, pubs


def accept(args):
    """HUMAN ONLY: land tasks that dispatch held at `review` the way dispatch would have (companions
    first, then the task branch into its epic branch or the trunk), mark them done, and close an
    epic whose last task this was. A landing that fails marks the task blocked, as in dispatch."""
    if _config.SHARED:  # act on the latest state, and publish the result
        sync_for_count(args.ids, what="acceptance")
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    todo = [t for t in targets(args.ids, tasks, epics, "review") if t["status"] == "review"]
    if not todo:
        raise SystemExit("nothing in `review` among those ids")
    # shared mode: task branches are never pushed, so only the clone dispatch held it on can land it
    away = {t["id"]: who for t in todo
            if (who := _tasks.held_elsewhere(t)) and not _gitops.branch_exists(_config.TASK_BRANCH + t["id"])}
    if away:
        todo = [t for t in todo if t["id"] not in away]
        said = "\n".join(f"refused: {tid} is held on {who}: its branch {_config.TASK_BRANCH}{tid} is in that "
                         f"clone, so accept it there" for tid, who in away.items())
        if not todo:
            raise SystemExit(said)
        print(said)
    sign = signing()
    for t in todo:
        print(_tasks.line(t, tasks) + f"  [{_config.TASK_BRANCH}{t['id']}]")
    if not human_gate(f"Accept and land these {len(todo)} task(s) as {approver()}?"):
        raise SystemExit("aborted")
    # [signing]: one signature over every acceptance, before anything lands (T-229). It covers each
    # task done with its brief as it is now; one that doesn't land after all is simply not done.
    sig = _gitops.sign_decisions([("accept", t["id"], _gitops.ended_digest("accept", dict(t, status="done")))
                                  for t in todo])
    who, failed = f"{approver()} {_tasks.today()}", 0
    for tid in [t["id"] for t in todo]:
        passes, recorded = 0, False
        while True:  # a base that moved since the task was held: a pass on its merge, outside the lock
            moved = None
            with _gitops.state_lock():  # land() and finish_epic() expect it; also keeps dispatch off the trunk
                t, epics = _tasks.load(_config.ITEMS)[tid], _tasks.load(_config.EPICS)
                if t["status"] != "review":
                    print(f"skip {tid}: now {t['status']}")
                    break
                try:
                    base, wt, branch, pubs = held_branch(t, epics)
                    stray = [f"{tree}: {p}" for tree in [wt] + [pub for _, pub in pubs]
                             if tree.exists() for p in _gitops.dirty_paths(tree)]
                except _gitops.GitError as err:
                    print(f"{tid} not landed, still in review: {err}")
                    failed += 1
                    break
                if stray:
                    print(f"{tid} not landed, still in review: uncommitted changes would miss the merge; "
                          "commit or discard them, then accept again:\n  " + "\n  ".join(stray))
                    failed += 1
                    break
                if not recorded:
                    _history.record("accepted", t, by=approver(), **sig)
                    recorded = True
                if _config.CONFLICT_ROUNDS:
                    try:
                        found = _conflicts.find_conflicts(base, wt, branch, pubs)
                    except _gitops.GitError:
                        found = None  # land() reports it, and blocks as before
                    if found:  # the base moved while it waited: a conflict round, then a new accept
                        for s in found:
                            _history.record("conflict", t, files=s["files"], base=s["base"], after="accept",
                                            companion=s["c"]["name"] if s["c"] else None)
                        where = "; ".join(f"{s['base']} in {', '.join(s['files'])}" if s["files"] else s["base"] for s in found)
                        _worker.put_status(tid, "ready", f"accepted by {who}, but it conflicts with {where}; "
                                             f"{_questions.ACCEPT_CONFLICT_MARK}", who="accept")
                        print(f"  ready    {tid}  conflicts with {where}: the next dispatch resolves it")
                        break
                try:
                    moved = _landing.moved_bases(base, wt, branch, pubs)
                except _gitops.GitError:
                    moved = None  # land() reports it
                if moved and all(s["clean"] for s in moved):
                    if passes >= _config.REMERGE_ROUNDS:  # it kept moving: the next dispatch takes it on
                        note = _landing.moving_note(moved, passes)
                        _worker.put_status(tid, "ready", f"accepted by {who}, but {note}; "
                                             f"{_questions.ACCEPT_REMERGE_MARK}", who="accept")
                        print(f"  ready    {tid}  {note}: the next dispatch runs the gates on its merge again")
                        break
                else:  # nothing moved since it was held (or a conflict, which land() blocks on)
                    moved = None
                    verdict, why = _landing.land(t, base, wt, branch, pubs, accepted=who)
                    if verdict != "done":
                        _worker.put_status(tid, "blocked", f"couldn't land it for {who}: {why}", who="accept")
                        _history.record("blocked", t, id=os.urandom(6).hex(), reason=f"couldn't land it for {who}: {why}",
                                        log=None, session=None, asked=False)
                        print(f"  blocked  {tid}  {why}")
                        failed += 1
                        break
                    _worker.put_status(tid, "done", f"accepted by {who}: {why}", who="accept")
                    if sign:  # landed already, so a failure to sign only warns
                        _gitops.sign_state("accept", [f"{_gitops.ACCEPT_TRAILER}: {tid}"], undo=False)
                    release_waiting()
                    print(f"  done     {tid}  {why}")
                    e = epics.get(t.get("epic"))
                    if e and e["status"] == "open" and _gitops.epic_complete(e["id"], _tasks.load(_config.ITEMS)):
                        try:
                            _gitops.finish_epic(e["id"])
                        except _gitops.GitError as err:
                            print(f"  {e['id']} is complete but not merged: {err}")
                    break
            # outside the lock: merge what moved into the branch and run the gates on the merge (T-196)
            passes += 1
            where = _landing.bases_text(moved)
            print(f"  merging  {tid}  {where} moved since it was held: merging it into {branch} and running "
                  f"the gates on the merge (pass {passes}/{_config.REMERGE_ROUNDS})", flush=True)
            heads = _landing.branch_heads(moved)
            try:
                for s in moved:
                    _landing.merge_base_in(t, s, branch, passes, "accept")
                red, _fixable = _landing.merged_gates(t, base, wt, branch, pubs)
            except BaseException as err:  # a Ctrl-C (or a kill) leaves no merge that no gate ran on
                _landing.restore_heads(heads)
                if not isinstance(err, _gitops.GitError):
                    raise

                print(f"{tid} not landed, still in review: {err}")
                failed += 1
                break
            if red:  # back to ready: the next dispatch runs the fix round and holds it at review again
                with _gitops.state_lock():
                    if _tasks.load(_config.ITEMS)[tid]["status"] == "review":
                        _worker.put_status(tid, "ready", f"accepted by {who}, but merged with {where}, which "
                                             f"moved while it waited, its gates went red: {red}; "
                                             f"{_questions.ACCEPT_REMERGE_MARK}", who="accept")
                print(f"  ready    {tid}  red on its merge with {where}: the next dispatch runs a fix round, "
                      "then it waits for your accept again")
                break
            print(f"  merging  {tid}  green on the merge", flush=True)
    if _config.SHARED:
        sync_for_count(args.ids, after=True, what="acceptance")
    if failed or away:
        sys.exit(1)


RE_PLAN = ("An answer steers the work only. It never changes approved:, tier, touches: or accept:. If the "
           "question needs one of those, it's a re-plan: don't answer. Edit the task by hand, or "
           "`ergon close {id} --as dropped --reason R` and file a new one.")


def show_questions(t):
    """Print the question(s) t's worker parked it on, each with its options, and the re-plan rule."""
    for n, (q, opts) in enumerate(_questions.asked(t)[0], 1):
        print(f"\nQ{n}  {q}")
        for i, o in enumerate(opts, 1):
            print(f"    {o}" if _questions.option_lens(o) else f"    {i}. {o}")
    print("\n" + RE_PLAN.format(id=t["id"]))


def answer(args):
    """HUMAN ONLY: answer the question(s) a dispatched worker parked its task on."""
    if _config.SHARED:  # see the latest state before asking, and publish the answer after
        sync_for_count([args.id], what="answer")
    t = _tasks.load(_config.ITEMS).get(args.id)
    if not t:
        raise SystemExit(f"no such task: {args.id}")
    if not _tasks.is_asking(t):
        raise SystemExit(f"{args.id} isn't waiting on an answer (status {t['status']}"
                         + (", answered already: the next dispatch resumes it" if t.get("answered") else "") + ")")
    print(f"{args.id}  {t['title']}")
    show_questions(t)
    answer_task(t, " ".join(args.text).strip() if args.text else "")
    if _config.SHARED:
        sync_for_count([args.id], after=True, what="answer")


def answer_task(t, text=""):
    """HUMAN ONLY, the one path for `ergon answer` and the interactive review: take an answer for
    asking task t (with no text, offer each question's options to pick from) and confirm it; then
    write it to Notes, swap `asking:` for `answered:` and set the task ready, so the next dispatch
    resumes the worker's session with it (or a fresh worker, if the cache is gone). Never touches
    approved:, tier, touches: or accept:. Raises SystemExit, writing nothing, if no answer is
    given or confirmed."""
    tid = t["id"]
    decision_ready()  # [signing]: refuse before asking if the answer couldn't be signed
    if not text:
        qs, parts = _questions.asked(t)[0], []
        for n, (q, opts) in enumerate(qs or [("(no question recorded)", [])], 1):
            got = ask(f"\nQ{n} answer" + (" (a lens name or number to pick, or your own words)" if opts else "") + ": ")
            by_lens = {_questions.option_lens(o): o for o in opts if _questions.option_lens(o)}
            if got.isdigit() and opts and 1 <= int(got) <= len(opts) and not _questions.option_lens(opts[int(got) - 1]):
                got = opts[int(got) - 1]
            elif got.lower() in by_lens:
                got = by_lens[got.lower()]
            if not got:
                raise SystemExit("no answer given; nothing written")
            parts.append(got)
        text = parts[0] if len(parts) == 1 else " ".join(f"Q{n}: {a}." for n, a in enumerate(parts, 1))
    text = _questions.note_line(text)
    print(f"\nanswer: {text}")
    if not human_gate(f"Send this answer to {tid}'s worker as {approver()}?"):
        raise SystemExit("aborted")
    with _gitops.state_lock():
        t = _tasks.load(_config.ITEMS)[tid]
        if not _tasks.is_asking(t):
            raise SystemExit(f"{tid} is now {t['status']}; nothing written")
        session = t.pop("asking")
        t["status"], t["answered"] = "ready", session
        _worker.add_note(t, text, who=f"answer by {approver()}")
        # [signing]: the session and the answer as dispatch will read them back, signed before
        # they're written (T-229)
        sig = _gitops.sign_decisions([("answer", tid, _gitops.answer_digest(t))])
        _tasks.dump(t, _tasks.TASK_KEYS)
        _history.record("answered", t, by=approver(), answer=text,
                        session=None if session == _questions.NO_SESSION else session, **sig)
    print(f"{tid} is ready: the next `ergon dispatch` resumes its worker with your answer")


CHOICE_STEERS = ("A choice steers only: it never changes tier, touches: or accept:. If the chosen "
                 "option needs a different tier or touches:, edit those before approving.")


def choose(args):
    """HUMAN ONLY: pick one of a proposed task's options: a lens on a lens section
    (`ergon choose ID minimal`), a number on a numbered one (`ergon choose ID N`). With none,
    offers the options to pick from. A confirmed choice approves the task: `approve`'s checks run
    before asking, and its stamp lands with the choice."""
    if in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A human chooses from their own terminal.")
    t = _tasks.load(_config.ITEMS).get(args.id)
    if not t:
        raise SystemExit(f"no such task: {args.id}")
    # choosing approves: what `approve` checks before its prompt, checked before asking anything
    approve_ready()
    count = bool(_config.SHARED)  # sync before and after, as `approve` does
    if count:
        sync_for_count([args.id])
    _shared.ensure_published([args.id])  # an unpublished ID can still be renumbered by a sync
    t = _tasks.load(_config.ITEMS).get(args.id)
    if not t:
        raise SystemExit(f"no such task: {args.id}")
    failed = choose_task(t, args.picks, approves=True)
    if count:  # publish, so the other clones see this approval
        sync_for_count([args.id], after=True)
    refuse_unverified(failed)  # after the sync, as in `approve`: the choice itself stands


def choose_task(t, picks=None, approves=False):
    """HUMAN ONLY, the one path for `ergon choose` and `c` in the interactive review: check that t
    is proposed and has a well-formed `## Options` section, take the choice (exactly one lens name
    on a lens section, or one number on a numbered one; with none, ask), print it and confirm; then
    write or replace the section's `Chosen:` line and record a `chosen` row (`option` and `text`,
    plus `options`, the one lens, for a lens choice). There is no other way to say what to build
    (T-706): when no option fits, the human asks the agent to rewrite them.
    With `approves` (`ergon choose`) the confirmation covers the approval too, and once the choice
    is written the task is stamped as `approve` would stamp it;
    returns the IDs whose approval doesn't verify (`unverified`), and a stamping failure leaves the
    choice written.
    Never touches tier, touches: or accept:. Raises SystemExit, writing nothing, if any of that
    fails or isn't confirmed."""
    picks = [str(x).strip() for x in ([picks] if isinstance(picks, (str, int)) else picks or []) if str(x).strip()]
    tid = t["id"]
    if t["status"] != "proposed":
        raise SystemExit(f"{tid} is {t['status']}: a choice is made on a proposed task only, before it is "
                         f"approved (after that it's a re-plan: edit the task by hand and approve it again)")
    if not _tasks.has_options(t):
        raise SystemExit(f"{tid} has no ## Options section to choose from")
    opts, chosen = _tasks.options(t)
    if len(opts) < 2:
        raise SystemExit(f"{tid}: {_tasks.options_problems(t)[0]}; fix the section first")
    by_lens = {o.lens: o for o in opts} if opts.crux is not None else {}
    print(f"{tid}  {t['title']}\n\nOPTIONS")
    _tasks.print_options(t)
    if chosen:
        print(f"\n(replaces the current choice: {chosen['line']})")
    how = f"one of {', '.join(by_lens)}" if by_lens else f"one number from 1 to {len(opts)}"
    refusal = f"name one option ({how}), or ask the agent to rewrite the options"
    if not picks:
        got = ask(f"\nchoice ({how}): ").strip()
        if not got:
            raise SystemExit("no choice given; nothing written")
        picks = got.split()
    lens = None
    if len(picks) != 1:
        raise SystemExit(f"{tid}: {refusal}; nothing written")
    if by_lens:
        lens = picks[0].lower()
        if lens.isdigit():
            raise SystemExit(f"{tid}: its options are lens options, chosen by name, not number: {refusal}")
        why = _tasks.lens_choice_problems(opts, [lens])
        if why:
            raise SystemExit(f"{tid}: {'; '.join(why)}: {refusal}")
        option, text = lens, by_lens[lens]
        what = f"{option}\n  {text}"
    else:
        if not picks[0].isdigit():
            raise SystemExit(f"{tid}: its options are a numbered list, chosen by number, not lens: {refusal}")
        if not 1 <= int(picks[0]) <= len(opts):
            raise SystemExit(f"{tid}: {refusal}")
        option, text = int(picks[0]), opts[int(picks[0]) - 1]
        what = f"{option}. {text}"
    print(f"\nchoice: {what}\n\n{CHOICE_STEERS}")
    if not human_gate(f"Choose this{' and approve ' if approves else ' for '}{tid} as {approver()}?"):
        raise SystemExit("aborted")
    with _gitops.state_lock():  # shared mode: the write is a state commit, like a `set`
        t = _tasks.load(_config.ITEMS).get(tid)
        if not t or t["status"] != "proposed" or not _tasks.has_options(t):
            raise SystemExit(f"{tid} is now {t['status'] if t else 'gone'}; nothing written")
        if lens and _tasks.lens_choice_problems(_tasks.options(t)[0], [lens]):
            raise SystemExit(f"{tid}'s options changed meanwhile; nothing written")
        t["_body"] = _tasks.set_chosen(t["_body"], _tasks.chosen_line(option, approver(), _tasks.today()))
        _tasks.dump(t, _tasks.TASK_KEYS)
        _history.record("chosen", t, by=approver(), option=option, text=text,
                        **({"options": [lens]} if lens else {}))
    if not approves:
        print(f"{tid}: chose {option if lens else what} — approve it with `ergon approve {tid}` "
              "or [a] in `review -i`")
        return []
    stamped = [t]
    try:
        waiting = stamp_approved(stamped)
    except SystemExit as err:
        raise SystemExit(f"{err}\n{tid}: the choice is written; approve it from your own terminal: "
                         f"ergon approve {tid}")
    failed = unverified(stamped)
    print(f"{tid}: chose {option if lens else what}"
          + ("; your approval doesn't verify" if failed else
             "; your approval is in — it waits for another approver" if waiting else ", approved"))
    return failed


def close(args, confirmed=False):
    """HUMAN ONLY: close approved tasks (ready / blocked / doing) whose work already landed
    elsewhere (--as done) or that no longer apply (--as dropped). `confirmed`: the human said y to
    this close already, at approve's prompt for a human task's commands (T-843). Skips the epic-branch check
    on purpose: the work isn't happening on the branch. Proposed tasks go through `reject`.
    Takes the state lock itself (the CLI doesn't), so the shared-mode syncs run outside it.
    A `doing` task's run goes on until dispatch next takes that lock to land or settle it: there
    it reads the status this wrote and ends, landing nothing and writing no status (T-507)."""
    if _config.SHARED:  # act on the latest state, and publish the result
        sync_for_count(args.ids, what="close")
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    apr = _gitops.approvals() if _config.SIGNING else None
    todo = []
    for i in args.ids:
        t = tasks.get(i)
        if not t:
            raise SystemExit(f"no such task: {i}")
        if t["status"] == "proposed":
            raise SystemExit(f"{i} is proposed: use `ergon reject {i}` (nobody approved it)")
        # [signing]: a task already done or dropped whose decision doesn't verify (written by hand)
        # is closed again as it is, which signs it (T-229)
        if t["status"] in ("done", "dropped") and not (apr and t["status"] == args.as_ and apr.decision_problem(t)):
            print(f"skip {i}: already {t['status']}")
            continue
        todo.append(t)
    if not todo:
        raise SystemExit("nothing to close")
    args.reason = args.reason.strip()
    if not args.reason:
        raise SystemExit("closing needs a --reason: the evidence a closed task keeps")
    sign = signing()
    for t in todo:
        print(_tasks.line(t, tasks))
    if not confirmed and not human_gate(f"Close these {len(todo)} task(s) as {args.as_}?"):
        raise SystemExit("aborted")
    with _gitops.state_lock():
        if sign:
            _shared.commit_pending()  # hand edits go in a commit of their own, not the signed one
        # T-514: write onto each file as it reads now, not the copy shown at the prompt; one whose
        # status moved meanwhile (dispatch landed it, a `set`) is left out. Its brief may differ:
        # the prompt showed the task, not its brief, and the signature below is over the brief written.
        todo = reread(todo, same_status, "close")
        for t in todo:
            t["status"] = args.as_
            t.pop("asking", None)
            t.pop("answered", None)
            t.pop("limited", None)
            t["_body"] = t["_body"].rstrip() + f"\n\nClosed {_tasks.today()} as {args.as_}: {args.reason}\n"
        # [signing]: one signature over every task closed, before any is written (T-229)
        sig = _gitops.sign_decisions([("close", t["id"], _gitops.ended_digest("close", t)) for t in todo])
        for t in todo:
            _tasks.dump(t, _tasks.TASK_KEYS)
        if sign:
            _gitops.sign_state("close", [f"{_gitops.CLOSE_TRAILER}: {t['id']} {args.as_}" for t in todo],
                               [t["_path"] for t in todo])
        for t in todo:
            _history.record("closed", t, by=approver(), reason=args.reason, **{"as": args.as_}, **sig)
        if todo and args.as_ == "done":
            release_waiting()
    print(f"closed {len(todo)} as {args.as_}")
    # finish_epic() expects state_lock (like accept and dispatch's scan); the shared-mode
    # sync below must stay outside it.
    with _gitops.state_lock():
        for eid in sorted({t["epic"] for t in todo if t.get("epic") in epics}):
            if epics[eid]["status"] == "open" and _gitops.epic_complete(eid, _tasks.load(_config.ITEMS)):
                try:
                    _gitops.finish_epic(eid)
                except _gitops.GitError as err:
                    print(f"{eid} is complete but not merged: {err}")
    if _config.SHARED:
        sync_for_count(args.ids, after=True, what="close")



# ---------- Claude Code hooks ----------
# The plugin wires these (hooks/hooks.json); dispatch also injects the guard into every worker.
# Like human_gate, a speed bump: it stops an agent drifting into approving its own work, not one
# set on getting around it. In a human's own session a crash fails open so a bug here never wedges
# it; a dispatched agent's guard (--worker, --read-only) refuses instead (guard_hook, T-546). A
# project with no ergon config is left alone entirely. One whose config can't be read is refused (T-772, T-918).

# A redirect that may write a file: `>`, `>>`, `>|`, `<>`, `>&file` and `&>`, after any fd (`1>`, `2>`), as
# what precedes the `>` doesn't matter (`echo x2>f` writes f). Not one to /dev/null or one that copies or
# closes an fd (`2>&1`, `>&2`, `>&-`), which writes no file (T-529).
_REDIRECT_WRITE = r"(?<!>)>(?![>|]?[ \t]*(?:/dev/null|&[ \t]*(?:[0-9]+-?|-))(?![^\s;&|()<>]))"
# wget's short switches that take no value, so a bundle of them can end in -O/-P/-o/-a (`-qO`, `-nvP`).
_WGET_FLAGS = r"-[46bcdEFhHkKLmnNpqrSvVx]*"
# sed's in-place switch.
_SED_I = r"(?<!\S)(?:-[a-zA-Z]*i|--in-place(?![\w-]))"
# One quoted or escaped piece of a command, and the text that may stand between a writer's name and the option
# that makes it write, with such pieces kept whole, so a `;`, `&` or `|` in one doesn't end the command
# (`sed 's|a|b|' -i f`, T-629; `curl -H 'a;b' -o f u`, T-632). Invariant: each alternative starts with a
# different character, so matching never backtracks between them.
_QUOTED = r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]"""
_CMD_WORDS = r"(?:" + _QUOTED + r"""|[^;&|\n'"\\])*"""


# One character, or one quoted or escaped piece, of a shell word (T-635). The same invariant as _CMD_WORDS.
_WORD_PART = r"(?:" + _QUOTED + r"""|[^\s;&|()<>'"\\])"""

# `uniq [OPTION]... [INPUT [OUTPUT]]` writes its second operand (T-568). An operand is a word that isn't an
# option, `-` included (stdin as INPUT), ending where the word does: `2` in `uniq f 2>/dev/null` is an fd, not
# OUTPUT. -f/-s/-w N and their long forms take the next word as their value, so `uniq -f 2 f` has one operand.
_UNIQ_VAL = r"(?:-[cdDiuz]*[fsw]|--(?:skip-fields|skip-chars|check-chars))(?=[ \t])"


def _uniq_write(part):
    """uniq with two operands, its words made of `part`."""
    opts = r"(?:[ \t]+(?:" + _UNIQ_VAL + r"[ \t]+" + part + r"+|(?!" + _UNIQ_VAL + r")-" + part + r"+))*"
    # The last operand may end at the quote that closes a string run as code (`bash -c "uniq 'a;b' f"`).
    operand = opts + r"[ \t]+(?:-|(?!-)" + part + r"""+)(?=[\s;&|()"']|$)"""
    return r"(?<![\w.-])uniq" + operand + operand


def _git_apply(part):
    """git apply/am, past git's own options (-C dir, -c k=v), its words made of `part`."""
    return r"\bgit\b(?:\s+-" + part + r"+(?:\s+(?!-)" + part + r"+)?)*\s+(?:apply|am)\b"


def _writer(name, option):
    """A writer's name, then later in the same command the option that makes it write. Tried twice: quotes
    read as plain text (the name itself inside quotes: `ssh h "sed" -i f`), then as quoting. Invariant:
    a writer that may have any words between its name and that option goes through here."""
    return name + r"[^;&|\n]*" + option + "|" + name + r"""["']?""" + _CMD_WORDS + option


# Shell writes: in-place editors, redirects, here-docs, inline code (python -c, node/bun -e, ruby -e, php -r,
# deno eval), and programs that write a file they're given: tee, mv/cp/rm, ln, rsync, patch, git apply/am,
# dd of=, sort -o, uniq IN OUT, curl -o, wget -O/-P/-o/-a, the ed/ex/vi editors (each scripted from stdin
# or -c), awk -i inplace, perl/ruby -i.
# Invariant: a match on the text, not a parse. It may count a writer's name in quoted text
# (`grep 'rm ' f`), so the rules that use it pair it with a path the command must also name; a form
# it misses is a write the guard lets through. tests/test_gates.py TestTaskFileShellWrites holds the
# forms it must catch and the reads it must not (T-529, T-568). Known misses, kept so common reads pass:
# `ruby -ne`/`-pe` (a filter over the files it's given, like `perl -ne`, T-568) whatever its code does, and
# a bare `wget URL`, which saves into the current directory (`grep wget <task file>` must stay a read).
SHELL_WRITE = re.compile("|".join((
    _writer(r"\bsed\b", _SED_I),
    r"\bperl\s+-\w*i", _REDIRECT_WRITE,
    r"\btee\b|\b(mv|cp|rm|truncate|install)\s|python[0-9.]*\s+-c|<<",
    r"(?<![\w.-])(?:ln|rsync|patch|ed|ex|n?vim?)(?=[\s<]|$)",
    # git and uniq read their words twice, as in _writer: quotes as plain text, then as quoting.
    _git_apply(r"\S"), _git_apply(_WORD_PART),
    _writer(r"\bdd\b", r"\bof="),
    _writer(r"\bsort\b", r"\s(?:-[a-zA-Z]*o|--output\b)"),
    _writer(r"\bcurl\b", r"\s(?:-[0-6aBfgGIijJklLnNpqRsSvZ#]*[oO]|"  # -o / -O after curl's flags that take no value
                         r"--(?:output|output-dir|remote-name|remote-name-all)(?![\w-]))"),
    _writer(r"\b[gmn]?awk\b", r"\binplace\b"),
    _writer(r"\b(?:perl|ruby)\b", r"(?<!\S)-[acdlnpsStTuUvwWXy0-9]*i"),  # an -i after other switches (-p -i, -pi)
    _writer(r"\b(?:node(?:js)?|bun)\b", r"(?<!\S)(?:-[ep]+|--eval|--print)(?![\w-])"),
    # ruby -e CODE, unless a -n/-p switch before it makes it a filter over files (`ruby -ne 'puts $_' f`).
    # Its words are read twice, as in _writer.
    *(r"\bruby[0-9.]*(?:[ \t]+(?!-[acdlnpsSvwy]*[np])" + word + r")*?[ \t]+-[acdlsSvwy]*e"
      for word in (r"[^\s;&|]+", r"(?:" + _QUOTED + r"""|[^\s;&|'"\\])+""")),
    _writer(r"\bphp[0-9.]*(?=\s)", r"(?<!\S)(?:-[aCehHilmnqsvw]*r|--run(?![\w-]))"),  # php -r CODE
    _writer(r"\bdeno\b", r"(?<!\S)-{0,2}eval(?![\w-])"),  # deno eval CODE, deno repl --eval CODE
    _uniq_write(r"[^\s;&|()<>]"), _uniq_write(_WORD_PART),
    _writer(r"\bwget\b", r"(?<!\S)(?:" + _WGET_FLAGS + r"O|--output-document(?![\w-]))"
                         r"(?![= \t]*-(?![^\s;&|()<>]))"),  # -O FILE, not -O - (stdout)
    _writer(r"\bwget\b", r"(?<!\S)(?:" + _WGET_FLAGS + r"[Poa]|"
                         r"--(?:directory-prefix|output-file|append-output)(?![\w-]))"),
)))
_TAR_MODE = r"(\s-\w*[xcru]|--(extract|create|append|update|get))"
# Read twice, as in _writer. The quote-aware reading takes `tar` as a program's name only, not a file's suffix
# (`ls 'a.tar' -r` is a read).
TAR_WRITE = re.compile(r"\btar\s+[xcru]|\btar\s[^;&|]*" + _TAR_MODE +
                       r"""|(?<![\w.-])tar(?=["']?\s)["']?""" + _CMD_WORDS + _TAR_MODE)
# The human-only commands as plain text. human_cmd falls back to it for text it can't split into
# words and for strings handed to a program that runs them as code (bash -c, python -c, ssh, ...).
HUMAN_CMD = re.compile(r"\bergon(?:\.py)?[\"']?\s+(approve|reject|close|accept|answer|sync|choose|order|init)\b|"
                       r"\breview\s+(-i|--interactive)\b")
HUMAN_VERBS = {"approve", "reject", "close", "accept", "answer", "sync", "choose", "order"}
# Human-only verbs that count only after a program the text names as ergon (T-447). `init` is git's
# verb too (and many tools'), so a program that's still an expansion ahead of it (`$GIT init`) is let
# through, unlike one ahead of a HUMAN_VERBS verb (`$E approve`, T-249). The CLI's own refusal
# (in_agent_shell) sees only CLAUDECODE / AI_AGENT; this holds in every harness in EDGES.
ERGON_ONLY_VERBS = {"init"}
# Programs that run a string argument or their stdin as code: what's quoted for them is a command.
CODE_RUNNER = re.compile(r"(?:ba|da|z|k|mk|c|tc|fi|a)?sh|busybox|eval|env|ssh|su|watch|script|tmux|screen|"
                         r"parallel|flock|expect|osascript|python[0-9.]*|pypy[0-9.]*|perl|ruby|node|nodejs|"
                         r"deno|bun|php|lua|tclsh|[gmn]?awk")
GUARD_TOOLS = "Edit|Write|MultiEdit|NotebookEdit|Bash"
# A dispatched worker's guard also sees Monitor (a shell command, judged as Bash) and every MCP
# tool (unmapped, so refused: _claude_map), T-634. The plugin's own matcher stays GUARD_TOOLS.
WORKER_GUARD_TOOLS = GUARD_TOOLS + "|Monitor|mcp__.*"
GIT_WRITE = re.compile(r"\bgit\b[^;&|]*\s(add|commit|checkout|switch|reset|restore|merge|rebase|"
                       r"cherry-pick|revert|stash|apply|am|pull|push|fetch|branch|tag|worktree|"
                       r"clean|update-ref|commit-tree|notes|gc|prune)\b")


def shell_commands(s, i=0, close=None, top=None, levels=None):
    """Split shell text into simple commands, each (its words after quote removal, its heredoc
    bodies as (text, expands)). A command piped from one with heredocs shares them (`cat <<EOF | sh`
    runs the body). The commands inside $(...), `...` and (...) come out as commands of
    their own; a word holding a substitution keeps its source text. Returns (commands, the index
    after `close`). Raises ValueError on text it can't split (an open quote, an unclosed paren).
    A list given as top gets (words, before, after) for each command at this level, not inside
    $(...), `...` or (...): the operators around it (";", "\n", "&&", "||", "|", "&", "(", ")", None
    at either end). An operator ahead of an empty command (`a &&` + newline) carries over to the next.
    A list given as levels gets, for each $(...), `...` and (...), a (top, commands) pair: its own
    commands' top list and the commands it holds, nested ones too (T-274)."""
    cmds, words, docs, word, pending, n = [], [], [], [], [], len(s)
    inword, before = False, None

    def end_word():
        nonlocal inword
        if inword:
            words.append("".join(word))
        word.clear()
        inword = False

    def end_cmd(after=None):  # a command with no words keeps its heredocs for the next (`cat <<EOF |` + newline)
        nonlocal words, docs, before
        end_word()
        if words:
            cmds.append((words, docs))
            if top is not None:
                top.append((words, before, after))
            words, docs = [], []
            before = after
        elif before not in ("&&", "||", "|", "&"):
            before = after

    def nested(text, at, close):  # the commands of a $(...), `...` or (...), with its own top list in levels
        inner = None if levels is None else []
        found, j = shell_commands(text, at, close, inner, levels)
        if levels is not None:
            levels.append((inner, found))
        return found, j

    def sub(i):  # s[i:] starts with "$(": the commands up to its ")" are commands too
        found, j = nested(s, i + 2, ")")
        cmds.extend(found)
        word.append(s[i:j])
        return j

    def tick(i):  # s[i] opens a `...` substitution
        j = i + 1
        while j < n and s[j] != "`":
            j += 2 if s[j] == "\\" else 1
        if j >= n:
            raise ValueError("open backtick")
        cmds.extend(nested(re.sub(r"\\([`$\\\"])", r"\1", s[i + 1:j]), 0, None)[0])
        word.append(s[i:j + 1])
        return j + 1

    def dquote(i):  # s[i] is the char after an opening "
        while i < n and s[i] != '"':
            if s[i] == "\\" and i + 1 < n:
                if s[i + 1] in '$`"\\':
                    word.append(s[i + 1])
                elif s[i + 1] != "\n":
                    word.append(s[i:i + 2])
                i += 2
            elif s.startswith("$(", i):
                i = sub(i)
            elif s[i] == "`":
                i = tick(i)
            else:
                word.append(s[i])
                i += 1
        if i >= n:
            raise ValueError("open double quote")
        return i + 1

    def heredoc(i):  # s[i] is the char after "<<"
        strip = s.startswith("-", i)
        i += strip
        while i < n and s[i] in " \t":
            i += 1
        j = i
        while j < n and s[j] not in " \t\n;&|<>()":
            j += 1
        delim = re.sub(r"[\"'\\]", "", s[i:j])
        if not delim:
            raise ValueError("heredoc without a delimiter")
        pending.append((delim, delim == s[i:j], strip, docs))
        return j

    def bodies(i):  # s[i] starts the line after one that opened heredocs
        while pending:
            delim, expands, strip, into = pending.pop(0)
            lines = []
            while True:
                if i >= n:
                    raise ValueError("open heredoc")
                j = s.find("\n", i)
                j = n if j < 0 else j
                line, i = s[i:j], j + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                lines.append(line)
            into.append(("\n".join(lines), expands))
        return i

    while i < n:
        c = s[i]
        if c == "\\":
            if not s.startswith("\n", i + 1):
                word.append(s[i + 1:i + 2])
                inword = True
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise ValueError("open single quote")
            word.append(s[i + 1:j])
            inword, i = True, j + 1
        elif s.startswith("$'", i):
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise ValueError("open $' quote")
            word.append(s[i + 2:j])
            inword, i = True, j + 1
        elif c == '"':
            inword, i = True, dquote(i + 1)
        elif s.startswith("$(", i):
            inword, i = True, sub(i)
        elif c == "`":
            inword, i = True, tick(i)
        elif c == "#" and not inword:
            j = s.find("\n", i)
            i = n if j < 0 else j
        elif c in " \t":
            end_word()
            i += 1
        elif c == "\n":
            end_cmd("\n")
            i = bodies(i + 1)
        elif s.startswith("||", i) or s.startswith("&&", i):
            end_cmd(s[i:i + 2])
            i += 2
        elif c == "|":  # a pipe: the heredocs read so far feed the next command's stdin too
            piped = docs
            end_cmd("|")
            docs = piped
            i += 2 if s.startswith("|&", i) else 1
        elif c in ";&":
            end_cmd(c)
            i += 1
        elif c == "(":
            end_cmd("(")
            found, i = nested(s, i + 1, ")")
            cmds.extend(found)
        elif c == ")":
            if close != ")" or pending:
                raise ValueError("unmatched )")
            end_cmd(")")
            return cmds, i + 1
        elif c in "<>":
            end_word()
            if s.startswith("<<", i) and not s.startswith("<<<", i):
                i = heredoc(i + 2)
            else:
                i += 1
                while i < n and s[i] in "<>&|":
                    i += 1
        else:
            word.append(c)
            inword, i = True, i + 1
    if close or pending:
        raise ValueError("unclosed " + (close or "heredoc"))
    end_cmd()
    return cmds, i


def _program(word):
    return word.rstrip("/").rsplit("/", 1)[-1]


# git's global options that take the next word as their value (git -C dir, git -c key=value).
GIT_OPT_ARG = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
               "--attr-source"}
# The config keys whose value git runs as a command (from git-config(1) and the commands' own pages),
# lowercased: section and variable names are case-insensitive. git_config_command reads a value
# as the command line it becomes; T-060 refuses a definition of one of these whose value it can't see.
# Paths to a tool's binary (difftool.<tool>.path, ...) name a program, not a command line, so aren't here.
GIT_COMMAND_KEYS = re.compile(
    r"alias\..+"                                       # a `!` alias is shell text, any other a git call
    r"|core\.(editor|pager|sshcommand|fsmonitor|askpass|gitproxy|alternaterefscommand)"
    r"|sequence\.editor|pager\..+|interactive\.difffilter"
    r"|diff\.external|diff\..+\.(textconv|command)"
    r"|(diff|merge)tool\..+\.cmd|merge\..+\.driver"
    r"|filter\..+\.(clean|smudge|process)"
    r"|credential\.(.+\.)?helper"                      # run as `git credential-<value>` unless `!` or a path
    r"|gpg\.program|gpg\..+\.program|gpg\.ssh\.defaultkeycommand"
    r"|remote\..+\.(uploadpack|receivepack)|uploadpack\.packobjectshook"
    r"|submodule\..+\.update"                          # only a `!` value is a command
    r"|tar\..+\.command|trailer\..+\.(command|cmd)|hook\..+\.command"
    r"|sendemail\.(.+\.)?(smtpserver|sendmailcmd|tocmd|cccmd|headercmd)|imap\.tunnel"
    r"|(browser|man)\..+\.cmd|guitool\..+\.cmd|instaweb\.httpd")
# The environment variables whose value git runs as a command (git(1), git-var(1)): its editor and
# pager, falling back to VISUAL/EDITOR and PAGER; ssh, askpass and proxy programs; an external diff.
# The askpass and ssh programs are run as a path, not shell text, but are read as commands anyway.
# less, git's default pager, runs LESSOPEN / LESSCLOSE (a leading `|`, `||` or `-` is a mode flag).
GIT_COMMAND_ENV = {"GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "VISUAL", "EDITOR", "GIT_PAGER", "PAGER",
                   "GIT_SSH_COMMAND", "GIT_SSH", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_PROXY_COMMAND",
                   "GIT_EXTERNAL_DIFF", "LESSOPEN", "LESSCLOSE"}
# Programs whose NAME=value arguments set a variable a later command inherits.
SHELL_DECLARE = {"export", "declare", "typeset", "local", "readonly"}
# Per git subcommand, the options whose value git runs as a command ("cmd"; "cmd=" when the value
# must be attached, as for an optional one) or sets as config ("config", key=value): long options as
# "<shortest abbreviation>|<rest>", then short letters, then the other short letters that take a value
# (the rest of a cluster is theirs).
GIT_CMD_OPTS = {
    "rebase": ({"--ex|ec": "cmd"}, {"x": "cmd"}, "sXCS"),
    "difftool": ({"--e|xtcmd": "cmd"}, {"x": "cmd"}, "t"),
    "filter-branch": ({f"--{o}|": "cmd" for o in ("setup", "env-filter", "tree-filter", "index-filter",
                                                  "parent-filter", "msg-filter", "commit-filter",
                                                  "tag-name-filter")}, {}, ""),
    "clone": ({"--u|pload-pack": "cmd", "--c|onfig": "config"}, {"u": "cmd", "c": "config"}, "obj"),
    "fetch": ({"--u|pload-pack": "cmd"}, {}, "jo"),
    "pull": ({"--u|pload-pack": "cmd"}, {}, "josX"),
    "ls-remote": ({"--u|pload-pack": "cmd", "--e|xec": "cmd"}, {"u": "cmd"}, "o"),
    "fetch-pack": ({"--u|pload-pack": "cmd", "--e|xec": "cmd"}, {}, ""),
    "push": ({"--r|eceive-pack": "cmd", "--e|xec": "cmd"}, {}, "o"),
    "send-pack": ({"--r|eceive-pack": "cmd", "--e|xec": "cmd"}, {}, ""),
    "archive": ({"--e|xec": "cmd"}, {}, "o"),
    "grep": ({"--o|pen-files-in-pager": "cmd="}, {"O": "cmd="}, "efABCm"),
    "send-email": ({"--to-c|md": "cmd", "--cc-c|md": "cmd", "--header-c|md": "cmd", "--sendmail-c|md": "cmd",
                    "--smtp-server|": "cmd"}, {}, ""),
    "instaweb": ({"--h|ttpd": "cmd"}, {"d": "cmd"}, "bpm"),  # run as `$httpd conf`, word-split
}
# Config keys whose value is a remote's URL, and the url.<base>.insteadOf keys whose <base> is one:
# an ext:: URL there is a command git runs (ext_command) on the next fetch or push.
GIT_URL_KEYS = re.compile(r"remote\..+\.(url|pushurl)|submodule\..+\.url")
GIT_INSTEADOF_KEY = re.compile(r"url\.(.+)\.(push)?insteadof", re.I | re.S)
# protocol.allow and protocol.ext.allow (the `ext` subsection is case-sensitive): `always`, or `user`, re-enables
# the ext:: transport, whose URL runs as a command, so a value other than `never` the text shows is refused.
GIT_PROTOCOL_KEY = re.compile(r"(?i:protocol)\.(?:ext\.)?(?i:allow)")


def ext_command(url):
    """The command line git runs for an ext:: URL (git-remote-ext(1)), or None if url isn't one.
    Its argv is the text after `ext::` split at each unescaped space, with `% ` a literal space,
    `%%` a percent, `%s`/`%S` the service name, and an argument starting `%G` or `%V` dropped.
    The transport name is matched case-blind; an escape git would reject is read leniently."""
    m = re.match(r"(?is)ext::(.*)", url)
    if not m:
        return None
    args, cur, keep, text, i = [], "", True, m.group(1), 0
    while i <= len(text):
        c = text[i] if i < len(text) else " "
        if i == len(text) or c == " ":
            if keep:
                args.append(cur)
            cur, keep = "", True
        elif c == "%" and i + 1 < len(text):
            i, e = i + 1, text[i + 1]
            if e in "GV" and cur == "":
                keep = False
            cur += {"s": "upload-pack", "S": "git-upload-pack"}.get(e, e)
        else:
            cur += c
        i += 1
    return shlex.join(args)


# Config keys whose value names a file git reads as more config (git-config(1), INCLUDES), lowercased.
INCLUDE_KEY = re.compile(r"include\.path|includeif\..+\.path", re.S)


def config_key_runs(key):
    """Whether git can run a command from config key's value: a GIT_COMMAND_KEYS key (or the
    insteadOf key of an ext:: base), or a URL key (GIT_URL_KEYS), whose value runs as a command when
    it's an ext:: URL. A value that isn't one gives git_config_command None, so `!` can't probe it.
    An include key (INCLUDE_KEY) counts too: the file it names can define any of them (T-224). So does
    a protocol allow key (GIT_PROTOCOL_KEY): `always` or `user` there re-enables ext::."""
    k = key.lower()
    return (git_config_command(key, "!") is not None or bool(GIT_URL_KEYS.fullmatch(k) or INCLUDE_KEY.fullmatch(k))
            or bool(GIT_PROTOCOL_KEY.fullmatch(key)))


def git_config_command(key, val):
    """The command line git runs from config key = val, or None if it runs none: a `!` alias as shell
    text and any other as the git call it expands to, a credential helper as `git credential-<val>`
    unless it's `!` text or an absolute path, a submodule's update only if it's `!` text, an ext::
    URL as a remote's or submodule's URL or as the <base> an insteadOf rewrites to (ext_command),
    and the value itself for the other GIT_COMMAND_KEYS."""
    k = key.lower()
    if GIT_URL_KEYS.fullmatch(k):
        return ext_command(val)
    if m := GIT_INSTEADOF_KEY.fullmatch(key):
        return ext_command(m.group(1))
    if not GIT_COMMAND_KEYS.fullmatch(k):
        return None
    if k.startswith("alias."):
        return val[1:] if val.startswith("!") else "git " + val
    if k.startswith("credential."):
        return val[1:] if val.startswith("!") else val if val.startswith("/") else "git credential-" + val
    if k.startswith("submodule."):
        return val[1:] if val.startswith("!") else None
    return val


# Per git subcommand that takes a repository URL as an argument (T-236): the long options and short
# letters that take the next word as their value when it isn't attached (from `git <sub> --help-all`
# and the shell scripts' own parsers, git 2.54; an option whose value is optional never takes the
# next word), the options whose value is itself a URL, and, per verb (None for a command with none),
# which positional argument after it is the URL. git's builtins read options after positionals too.
GIT_URL_ARGS = {
    "clone": ({"--upload-pack", "--template", "--reference", "--reference-if-able", "--origin", "--branch",
               "--revision", "--depth", "--shallow-since", "--shallow-exclude", "--separate-git-dir",
               "--ref-format", "--config", "--server-option", "--filter", "--bundle-uri", "--jobs"},
              "jobuc", set(), {None: 0}),
    "fetch": ({"--upload-pack", "--jobs", "--depth", "--shallow-since", "--shallow-exclude", "--deepen",
               "--submodule-prefix", "--recurse-submodules-default", "--refmap", "--server-option",
               "--negotiation-tip", "--filter"}, "jo", set(), {None: 0}),
    "pull": ({"--cleanup", "--strategy", "--strategy-option", "--upload-pack", "--depth", "--shallow-since",
              "--shallow-exclude", "--deepen", "--refmap", "--server-option", "--negotiation-tip"},
             "sXo", set(), {None: 0}),
    "push": ({"--repo", "--receive-pack", "--exec", "--push-option"}, "o", {"--repo"}, {None: 0}),
    "ls-remote": ({"--upload-pack", "--exec", "--sort", "--server-option"}, "o", set(), {None: 0}),
    "archive": ({"--format", "--prefix", "--add-file", "--add-virtual-file", "--output", "--mtime", "--remote",
                 "--exec"}, "o", {"--remote"}, {}),
    "remote": ({"--track", "--master"}, "tm", set(), {"add": 1, "set-url": 1}),
    "submodule": ({"--branch", "--reference", "--ref-format", "--name", "--depth"}, "b", set(),
                  {"add": 0, "set-url": 1}),
    "request-pull": (set(), "", set(), {None: 1}),  # runs `git ls-remote <url>`
    "subtree": ({"--prefix", "--message", "--annotate", "--onto", "--branch"}, "Pmb", set(),
                {"add": 0, "pull": 0, "push": 0}),  # each runs `git fetch` or `git push` on it
}


def _takes_next(a, longs, shorts):
    """The steps past option word a to the next word to read, as git's option parser may take it: 2
    when it takes the next word as its value, 1 when not, both when a is an abbreviation that may
    name a valued option or a flag that starts the same way (git refuses an ambiguous one)."""
    name, eq, _ = a.partition("=")
    if a.startswith("--"):
        if eq or a == "--" or not any(o.startswith(name) for o in longs):
            return {1}
        return {2} if name in longs else {1, 2}
    for p, c in enumerate(a[1:], 2):  # -j4, -qj 4: a valued letter takes the rest of the cluster or the next word
        if c in shorts:
            return {1} if a[p:] else {2}
    return {1}


def git_url_args(sub, rest):
    """The words of a git call (subcommand sub, the words after it) that git may read as a repository
    URL: the clone / fetch / pull / push / ls-remote repository, `remote add` / `set-url`'s URL,
    `submodule add` / `set-url`'s, request-pull's, `subtree add` / `pull` / `push`'s, any of `fetch
    --multiple`'s, and push --repo's or archive --remote's value. Where an option may or may not take
    the next word (_takes_next), both readings count, so a word that is the URL under either is here."""
    if sub not in GIT_URL_ARGS:
        return []
    longs, shorts, url_opts, slots = GIT_URL_ARGS[sub]
    multiple = sub == "fetch" and any(len(a) > 3 and "--multiple".startswith(a) for a in rest)
    out = set()
    for j, a in enumerate(rest):  # push --repo <url>, archive --remote=<url>, or an abbreviation
        name, eq, val = a.partition("=")
        if a.startswith("--") and len(name) > 2 and any(o.startswith(name) for o in url_opts):
            if eq:
                out.add(val)
            elif j + 1 < len(rest):
                out.add(rest[j + 1])
    # (word index, positionals read since the verb, the verb or None, past `--`) for each reading
    todo, done, verbed = [(0, 0, None, False)], set(), None not in slots
    while todo:
        state = todo.pop()
        if state in done or state[0] >= len(rest):
            continue
        done.add(state)
        i, n, verb, dashed = state
        a = rest[i]
        if not dashed and a == "--":
            todo.append((i + 1, n, verb, True))
        elif not dashed and a.startswith("-") and a != "-":
            todo += [(i + s, n, verb, dashed) for s in _takes_next(a, longs, shorts)]
        elif verbed and verb is None:
            if a in slots:
                todo.append((i + 1, 0, a, dashed))
        else:
            slot = slots[verb]
            if n == slot or (multiple and n >= slot):
                out.add(a)
            if n < slot or multiple:  # past the slot, --multiple's count no longer matters
                todo.append((i + 1, min(n + 1, slot + 1), verb, dashed))
    return sorted(out)


def _option_values(rest, longs, shorts, valued):
    """(kind, value) for each option of GIT_CMD_OPTS' kinds in rest, up to `--`: `--opt value`,
    `--opt=value`, or an abbreviation of it; `-x value`, `-xvalue`, or x late in a cluster."""
    j = 0
    while j < len(rest):
        a, j = rest[j], j + 1
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            kind = next((kd for o, kd in longs.items()
                         if name.startswith(o.split("|")[0]) and o.replace("|", "").startswith(name)), None)
            if kind and eq:
                yield kind.rstrip("="), val
            elif kind and not kind.endswith("=") and j < len(rest):
                yield kind, rest[j]
                j += 1
        elif re.match(r"-[^-]", a):  # a cluster of short options: -x cmd, -xcmd, -ix cmd
            for p, c in enumerate(a[1:], 2):
                if c in shorts:
                    kind = shorts[c]
                    if a[p:]:
                        yield kind.rstrip("="), a[p:]
                    elif not kind.endswith("=") and j < len(rest):
                        yield kind, rest[j]
                        j += 1
                    break
                if c in valued:  # takes the rest of the word as its value
                    break


def _git_calls(words):
    """Each git call among words, as (the settings its -c and --config-env options make, its
    subcommand, the words after it). A setting is (key, value, variable); --config-env's value is
    None, as git reads it from the environment variable it names, and -c's variable is None."""
    for k, w in enumerate(words):
        prog, i, sets = _program(w), k + 1, []
        if prog == "git":
            while i < len(words) and words[i].startswith("-"):
                a = words[i]
                if a.startswith("--config-env="):
                    key, _, var = a[len("--config-env="):].partition("=")
                    sets.append((key, None, var))
                elif a in GIT_OPT_ARG and i + 1 < len(words):
                    i += 1
                    key, eq, val = words[i].partition("=")
                    if a == "-c" and eq:
                        sets.append((key, val, None))
                    elif a == "--config-env":
                        sets.append((key, None, val))
                i += 1
            sub, rest = (words[i], words[i + 1:]) if i < len(words) else ("", [])
        elif prog.startswith("git-"):  # a dashed form: $(git --exec-path)/git-filter-branch
            sub, rest = prog[4:], words[i:]
        else:
            continue
        yield sets, sub, rest


def git_config_sets(words):
    """(key, value) for each config entry a git call among words sets: `git -c key=value`,
    `git --config-env key=VAR` (value None: it's in the environment), `git config key value` (any
    adjacent pair, so every form of it) and `git clone -c/--config key=value`."""
    out = []
    for sets, sub, rest in _git_calls(words):
        out += [(key, val) for key, val, _ in sets]
        if sub == "config":
            out += [(a, rest[j + 1]) for j, a in enumerate(rest[:-1]) if "=" not in a]
        elif sub == "clone":
            out += [tuple(v.split("=", 1)) for kind, v in _option_values(rest, *GIT_CMD_OPTS[sub])
                    if kind == "config" and "=" in v]
    return out


def git_commands(words):
    """The command lines a git call among words runs from its own arguments, which the lexer saw
    as data: the value of each GIT_CMD_OPTS option (rebase --exec, filter-branch's filters, difftool
    --extcmd, instaweb --httpd, ...), `submodule foreach`'s command, the command of each ext:: URL
    among its arguments (clone, fetch, push, ls-remote, remote add, archive --remote=...; any
    subcommand, as a word or an --option= value), and each GIT_COMMAND_KEYS or URL value it sets
    (git_config_sets) as git_config_command reads it. A later `git x` or `git fetch x` names no
    verb, so an alias or a remote is checked where it is defined; one whose value the text doesn't
    hold is git_config_reason's."""
    out = [c for key, val in git_config_sets(words)
           if val is not None and (c := git_config_command(key, val)) is not None]
    for _, sub, rest in _git_calls(words):
        for a in rest:  # an ext:: URL is a command wherever git takes a URL
            if (c := ext_command(re.sub(r"^--[^=]+=", "", a))) is not None:
                out.append(c)
        if sub in ("submodule", "submodule--helper"):
            j = next((m for m, a in enumerate(rest) if not a.startswith("-") or a == "--"), len(rest))
            if rest[j:j + 1] == ["foreach"]:  # one word is shell text, more are a command and its args
                args = rest[j + 1:]
                while args and args[0].startswith("-"):
                    args, dashdash = args[1:], args[0] == "--"
                    if dashdash:
                        break
                if args:
                    out.append(args[0] if len(args) == 1 else shlex.join(args))
        elif sub in GIT_CMD_OPTS:
            out += [val for kind, val in _option_values(rest, *GIT_CMD_OPTS[sub]) if kind == "cmd"]
    return out


def _env_config_commands(vals, name):
    """The command lines git runs from the config the GIT_CONFIG_* variable name sets, given the
    values vals holds so far: each GIT_CONFIG_PARAMETERS entry ('key'='value' ...), or the
    GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n> pair it is half of, as git_config_command reads them
    (so a URL key's ext:: value too). A half the text doesn't hold, or a value that can't be split,
    gives none: git_config_reason refuses those."""
    if name == "GIT_CONFIG_PARAMETERS":
        try:
            pairs = [e.partition("=")[::2] for e in shlex.split(vals[name])]
        except ValueError:
            return []
    else:
        n = name.rsplit("_", 1)[1]
        pairs = [(vals.get(f"GIT_CONFIG_KEY_{n}"), vals.get(f"GIT_CONFIG_VALUE_{n}"))]
    return [c for key, val in pairs
            if key is not None and val is not None and (c := git_config_command(key, val)) is not None]


def _assigning_words(words):
    """The words of a simple command that set the environment of what it runs or of later commands
    when they are assignments: ahead of its program (or all of them), the arguments of export /
    declare, or the words ahead of a git call behind a wrapper (sudo, env, nice). Anywhere else
    (after git, as echo's argument) an assignment-shaped word is data. The program is found past
    reserved words and wrappers (_command_head: `{ export X=v; }`, `builtin export X=v`), T-249."""
    git_at = next((k for k, w in enumerate(words) if _program(w) == "git" or _program(w).startswith("git-")), -1)
    head = _command_head(words)
    declares = head < len(words) and _program(words[head]) in SHELL_DECLARE
    return [w for k, w in enumerate(words) if k < head or declares or k < git_at]


def _env_assignments(words):
    """(name, "+" or "", value) of each NAME=value or NAME+=value among a simple command's words that
    sets the environment of what it runs or of later commands (_assigning_words)."""
    for w in _assigning_words(words):
        if m := re.match(r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)", w, re.S):
            yield m.groups()


def _subscript_assignments(words):
    """(name, word) of each NAME[subscript]=value or NAME[subscript]+=value where _env_assignments
    reads a NAME=value (T-271). In zsh one sets part of a scalar and keeps the rest (`X[1]=v`,
    `export 'X[1]=v'`, ahead of a program too); in bash `X[0]=v` sets X's value, as an array."""
    for w in _assigning_words(words):
        if m := SUBSCRIPT_ASSIGNMENT.match(w):
            yield m.group(1), w


def env_commands(cmds):
    """The command lines git runs from the environment a list of shell commands sets, in order: the
    GIT_COMMAND_ENV variables, and the command-valued config of GIT_CONFIG_PARAMETERS and of each
    GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n> pair (_env_config_commands). Set as `GIT_PAGER=x git
    log`, `sudo GIT_EDITOR=x git commit` (an assignment ahead of a git call), or a lone `PAGER=x` or
    `export PAGER=x` a later git call inherits. `NAME+=x` appends to the value set earlier in the
    text. An assignment-shaped word after git, or as another program's argument (echo, a commit
    message), is data."""
    vals, out = {}, []
    for words, _ in cmds:
        for name, append, val in _env_assignments(words):
            if not (name in GIT_COMMAND_ENV or GIT_CONFIG_ENV.fullmatch(name)):
                continue
            vals[name] = (vals.get(name, "") if append else "") + val
            if name.startswith("GIT_CONFIG_"):
                out += _env_config_commands(vals, name)
            else:
                out.append(vals[name].lstrip("|-") if name.startswith("LESS") else vals[name])
    return out


# A parameter expansion the guard resolves from a value assigned earlier in the same text: $NAME, ${NAME}.
VAR_REF = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})")
# How much text expand_vars substitutes for one command line (`V=x; V=$V$V; ...` doubles it each time).
# Past it, what's left stays an expansion: the guard reads that as text it can't see.
MAX_EXPANDED = 1 << 20
# How many times expand_vars reads a loop's body, each with the values the one before left (T-274): past
# it, the body is read once more with no values at all.
MAX_LOOP_READS = 32


def _resolvable(m, vals, budget):
    """The value VAR_REF match m resolves to, charged to budget ([chars left]), or None: a name the
    text didn't set, or a value past what's left of the budget."""
    val = vals.get(m.group(1) or m.group(2))
    if val is None or len(val) > budget[0]:
        return None
    budget[0] -= len(val)
    return val


def _expand_text(text, vals, budget):
    """text with each VAR_REF to a name in vals replaced by its value, unsplit (an assignment's value,
    a heredoc body the shell expands before the program reads it). Other expansions stay as they are."""
    return VAR_REF.sub(lambda m: v if (v := _resolvable(m, vals, budget)) is not None else m.group(0), text)


def _expand_word(word, vals, budget, split):
    """The words one word becomes once each VAR_REF to a name in vals is replaced by its value: split
    at blanks as an unquoted value is (`$V` with V='a b' is two words) if split, else one word as a
    quoted one is. An assignment's value is never split (`GIT_PAGER=$P`); a word the split leaves
    empty is dropped."""
    if "$" not in word:
        return [word]
    if not split or ASSIGNMENT.match(word):
        return [_expand_text(word, vals, budget)]
    fields, cur, pos = [], "", 0
    for m in VAR_REF.finditer(word):
        val = _resolvable(m, vals, budget)
        if val is None:
            continue
        pieces = re.split(r"[ \t\n]+", val)
        cur += word[pos:m.start()] + pieces[0]
        for piece in pieces[1:]:
            fields.append(cur)
            cur = piece
        pos = m.end()
    if pos == 0:
        return [word]
    fields.append(cur + word[pos:])
    return [f for f in fields if f]


def expand_vars(cmds, split=True, kept=None, flow=None):
    """The commands of shell_commands with the variables assigned earlier in the same text resolved
    (T-228): `V=x; prog $V` reads as `prog x`, and `P='prog x'; GIT_PAGER=$P git log` sets GIT_PAGER
    to `prog x`. The lexer has dropped the quotes, so it can't tell `$V` from `"$V"`: split says how
    to read each (_expand_word), and human_cmd reads the text both ways. Each NAME=value that sets
    the shell's or a program's environment (_env_assignments) is recorded once its own command's
    expansions are resolved, in text order. A `+=` onto a name the text didn't set keeps the outside
    part as `${NAME}`, and a value holding an expansion the guard can't resolve keeps it, so what it
    can't see still reads as an expansion. A variable the text never sets ($HOME) stays as it is, and
    so does everything past MAX_EXPANDED.
    With kept None, every assignment is recorded, even where the shell doesn't keep it (a subshell,
    `X=1 cmd`, a branch that may not run): that value may be the one a program inherits (env_commands).
    With kept, the ids of the commands whose assignments the shell keeps (_kept_commands), only a
    lone NAME=value or an option-less export / declare / typeset / readonly of one of those is
    recorded, and any other assignment makes the name unknown again, as the shell reads it: in
    `(E=echo); $E approve` or `X=1 E=echo true; $E approve`, $E keeps its outside value (T-270).
    With kept, a name a command sets to a value the guard doesn't read (`read E`, `for E in ...`,
    `printf -v E`, `unset E`: _unread_sets) is unknown again from there on, wherever that command
    runs (T-272). With kept None it keeps its value: where the command doesn't run in this shell
    (`(read P); bash -c "$P"`) that value is the one the shell uses, and what it refuses stays refused.
    So too, with kept, every name is unknown again after a command that runs text as code in this shell
    (`eval E=x`, `source f`: _runs_text_here), and a command that sets a name forgets the names a
    nameref or zsh tie made earlier links it to (`declare -n R=F; R=x` or `F=x`, `typeset -T E e;
    e=(x)`: _ref_links, _forget_linked). After `eval` / `source`, or a nameref whose name is an
    expansion, any name may be one, so a command that sets a name forgets all the others (T-273).
    With kept, flow (_shell_flow) has bodies read as they run, not once in text order (T-274): a
    while / until / for / select body is read again with the values its later commands left, until
    they stay (`E=echo; for x in 1 2; do $E approve; E=ergon; done`: $E is unknown); a function's body
    is read with only the values the text sets once (`E=echo; f() { $E approve; }; E=ergon; f`), and
    what it, and the functions it calls, may set is unknown after a call, its definition, a command
    whose program is an expansion, or any command once a hook or trap may run a function
    (`f() { E=ergon; }; E=echo; f; $E approve`).
    human_cmd reads the text both ways: a value resolved where the shell has none can hide a refusal
    as well as add one (`$E` as the program or the verb is refused only while it can't be seen)."""
    vals, out, budget = {}, [], [MAX_EXPANDED]
    links, any_link = {}, False  # what namerefs and ties link each name to (T-273), and whether any name may be
    flow = flow if kept is not None else None

    def forget(names):  # what a function call may set (_shell_flow's "sets"), None for any name
        nonlocal vals, any_link
        if names is None:
            vals, any_link = {}, True
        for name in names or ():
            vals = _forget_linked(vals, links, any_link, name)
            vals.pop(name, None)

    def step(words, docs):
        nonlocal vals, any_link
        if flow and flow["hooks"]:  # a function may run ahead of this command
            forget(flow["any"])
        keeps = kept is None or _keeps_assignments(words, kept)
        if vals:
            words = [f for w in words for f in _expand_word(w, vals, budget, split)]
            docs = [(_expand_text(d, vals, budget) if expands else d, expands) for d, expands in docs]
        for name, append, val in _env_assignments(words):
            if kept is not None:
                vals = _forget_linked(vals, links, any_link, name)
            if keeps:
                vals[name] = (vals.get(name, "${" + name + "}") if append else "") + val
            else:
                vals.pop(name, None)
        if kept is not None:
            runs_text = _runs_text_here(words)
            for name in list(vals) if runs_text else _unread_sets(words, docs, vals):
                vals = _forget_linked(vals, links, any_link, name)
                vals.pop(name, None)
            new_links = _ref_links(words)
            any_link = any_link or runs_text or new_links is None
            for x, y in new_links or ():
                links.setdefault(x, set()).add(y)
                links.setdefault(y, set()).add(x)
        if flow:  # a call of a function the text defines, or of any an expansion may name
            head = _command_head(words)
            if head < len(words) and (words[head] in flow["sets"] or _unseen(words[head])):
                forget(flow["sets"].get(words[head], flow["any"]))
        out.append((words, docs))

    def state():
        return dict(vals), {k: set(v) for k, v in links.items()}, any_link

    def run(lo, hi, entered=0):  # cmds[lo:hi + 1], inside the first `entered` of the bodies starting at lo
        nonlocal vals, links, any_link
        j = lo
        while j <= hi:
            bodies = (flow["starts"].get(j, []) if flow else [])[entered if j == lo else 0:]
            if not bodies:
                step(*cmds[j])
                j += 1
                continue
            kind, end, word, name = bodies[0]
            end = min(end, hi)
            inner = (entered if j == lo else 0) + 1
            if kind == "func":  # it runs where it's called: read it with only the values set once
                saved = vals, links, any_link
                vals, links = {k: v for k, v in vals.items() if k in flow["stable"]}, state()[1]
            if word in SHELL_LOOPS:  # again with the values its later commands leave, until they stay
                for _ in range(MAX_LOOP_READS):
                    before = state()
                    run(j, end, inner)
                    if (vals, links, any_link) == before:
                        break
                else:
                    vals = {}
                    run(j, end, inner)
            else:
                run(j, end, inner)
            if kind == "func":  # defining it may run it (a hook), as a call does
                vals, links, any_link = saved
                forget(flow["sets"].get(name, flow["any"]))
            j = end + 1

    run(0, len(cmds) - 1)
    return out


def _forget_linked(vals, links, any_link, name):
    """vals without the names a nameref or zsh tie links to name, directly or through others (links,
    from _ref_links), which a command setting name sets too (T-273): every name but name itself where
    one of them is a nameref whose target the text doesn't show, or where any name may be one (any_link)."""
    if not any_link and name not in links:
        return vals
    seen, todo = {name}, [name]
    while todo and not any_link:
        for m in links.get(todo.pop(), ()):
            if m is None:
                any_link = True
            elif m not in seen:
                seen.add(m)
                todo.append(m)
    return {k: v for k, v in vals.items() if k == name or (not any_link and k not in seen)}


def _runs_text_here(words):
    """Whether a simple command runs text as code in this shell, where it may set any name or make one
    a nameref (T-273): `eval`, `source` / `.` (a file the guard doesn't read), zsh's `emulate -c`."""
    head = _command_head(words)
    if head == len(words):
        return False
    prog, args = words[head], words[head + 1:]
    return prog in ("eval", "source", ".") or (prog == "emulate" and any(a.startswith("-") and "c" in a for a in args))


def _ref_links(words):
    """The pairs of names a simple command links so that setting one sets the other (T-273): a nameref
    and its target (bash's `declare -n R=F`, `local -n`, `typeset -n`, ksh's `nameref`; None for a
    target the text doesn't show, `declare -n R` or `declare -n R=$x`), and the names zsh's `typeset
    -T E e` ties. None where an option or a name is an expansion (`declare -$o R=F`, `declare "$o"
    R=F`): any name may be one from there on."""
    head = _command_head(words)
    if head == len(words) or words[head] not in ("declare", "typeset", "local", "nameref"):
        return []
    prog, args = words[head], words[head + 1:]
    opts = "".join(a[1:] for a in args if a.startswith("-"))
    pairs = [(n.removesuffix("+").partition("[")[0], t if eq else None) for a in args
             if not a.startswith(("-", "+")) for n, eq, t in [a.partition("=")]]
    if _unseen(opts) or any(_unseen(n) for n, _ in pairs):
        return None
    if prog == "nameref" or "n" in opts:
        return [(n, None if t is None or _unseen(t) else t.partition("[")[0]) for n, t in pairs]
    if "T" in opts:
        return list(zip([n for n, _ in pairs], [n for n, _ in pairs][1:]))
    return []


def _unread_sets(words, docs, vals):
    """The names among vals a simple command (its variables resolved) may give a value expand_vars
    doesn't read, so that it reads them as unknown again (T-272): `read` / `mapfile` / `readarray`
    (_read_names), `printf -v` / zsh's `print -v` (_print_var), `getopts`, a `for` / `select` /
    `foreach` loop's names, `unset` (not `-f`), zsh's setters (NAME_SETS_ANY) handed the name, a
    subscript assignment (`E[1,-1]=x`, which may keep part of the value), and `${NAME:=value}` /
    `${NAME=value}` / zsh's `${NAME::=value}`, in a word or a heredoc the shell expands. Where the name
    such a command sets is itself an expansion (`read "$x"`, `unset -m 'E*'`, `${!x:=v}`), or a word
    holds zsh's `${(flags)...}`, which may set any name, all of vals."""
    names = [n for n, _ in _subscript_assignments(words)]
    for t in words + [d for d, expands in docs if expands]:
        if INDIRECT_SET.search(t) or "${(" in t or t.endswith("${"):  # the lexer splits zsh's `${(L)E:=x}` at `(`
            return list(vals)
        names += re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:\[[^]}]*\])?:{0,2}=", t)
    head = _command_head(words)
    prog, args = (_program(words[head]), words[head + 1:]) if head < len(words) else ("", [])
    if prog in NAME_READS:
        names += _read_names(prog, args)
    elif prog in PRINT_OPT_ARGS:
        names += [n for n in [_print_var(prog, args)] if n is not None]
    elif prog == "getopts":
        names += args[1:2]
    elif prog in ("for", "select", "foreach"):
        names += [a for a in args[:next((j for j, a in enumerate(args) if a in ("in", "do", "(")), len(args))]
                  if not a.startswith("((")]
    elif prog == "unset":
        opts = "".join(a[1:] for a in args if a.startswith("-"))
        if "m" in opts:
            return list(vals)
        if "f" not in opts:
            names += [a for a in args if not a.startswith("-")]
    elif prog in NAME_SETS_ANY:
        if any(_unseen(a) for a in args):
            return list(vals)
        names += [n for n in vals if any(re.fullmatch(r"(?:-[A-Za-z]*|[^=]*=)?" + n + r"(?:\[.*)?", a, re.S)
                                         for a in args)]
    if any(_unseen(n) for n in names):
        return list(vals)
    return [n.partition("[")[0] for n in names]


# The builtins whose NAME=value arguments set a variable for the rest of the text when run at the top
# level (local only sets one in a function).
SHELL_KEEPS = {"export", "declare", "typeset", "readonly"}
# The reserved words that open a block whose body may not run, may run more than once, or (a function's)
# runs later or never: what's assigned in it may not be what the rest of the text sees. And what ends one.
SHELL_BLOCKS = {"if", "while", "until", "for", "select", "case"}
SHELL_BLOCK_ENDS = {"}", "fi", "done", "esac"}
# The blocks among those whose body runs again, with the values set later in it (T-274).
SHELL_LOOPS = {"while", "until", "for", "select"}
# The functions the shell runs itself, not where the text calls them: zsh's hooks and traps (TRAPDEBUG
# runs ahead of every command), and bash's and zsh's handler for a command not found.
SHELL_HOOK_FUNCS = re.compile(r"chpwd|precmd|preexec|periodic|zshaddhistory|zshexit|TRAP[A-Z0-9]+"
                              r"|command_not_found_handler?")


def _keeps_assignments(words, kept):
    """Whether the shell keeps the NAME=value words of a command among kept (_kept_commands) for the
    rest of the text: they are all its words (`E=echo`, `{ E=echo; }`), or the arguments of an
    export / declare / typeset / readonly with no options and no NAME=value ahead of it. Ahead of a
    program (`X=1 E=echo true`, `E=x export F=y`) they only set that program's environment."""
    if id(words) not in kept:
        return False
    head = _command_head(words)
    if head == len(words):
        return True
    return (_program(words[head]) in SHELL_KEEPS and not any(ASSIGNMENT.match(w) for w in words[:head])
            and not any(a[:1] in "-+" for a in words[head + 1:]))


def _kept_commands(top):
    """The ids of the words of the commands whose assignments the shell keeps for the rest of the text,
    from shell_commands' top list: at the top level (not in (...), $(...) or `...`, which are subshells),
    not piped or put in the background, not behind && / || (`P=x && ...` is fine), led by no reserved word
    but `{`, and not inside an if / while / until / for / select / case block or a function's body
    (`f() { ...; }`, `function f { ...; }`). A plain `{ ...; }` group runs in this shell and keeps them,
    unless it is itself piped, put in the background or behind && / ||. A block left open is read as
    one that doesn't keep them."""
    opens, kept, stack = _shell_blocks(top), set(), []
    for i, (words, before, after) in enumerate(top):
        if words[0] in SHELL_BLOCK_ENDS and stack:
            stack.pop()
        stack += opens[i]
        lead = words[:_command_head(words)]
        if (before in SHELL_OK_BEFORE and after in SHELL_OK_AFTER and all(b[0] == "group" for b in stack)
                and all(w == "{" or ASSIGNMENT.match(w) for w in lead)):
            kept.add(id(words))
    return kept


# The operators around a command (shell_commands' top list) that leave it run in this shell, as it is.
SHELL_OK_BEFORE, SHELL_OK_AFTER = (None, ";", "\n"), (None, ";", "\n", "&&", "||")


def _shell_blocks(top):
    """Per command of shell_commands' top list, the blocks it opens, outermost first, each [kind, the index
    of the command opening it, of the one ending it (None if left open), its opening word]: kind "func" for
    a function's body (`f() { ...; }`, `function f { ...; }`, `f() for ...`), "group" for a `{ ...; }` the
    shell runs as it is, in this shell (not piped, put in the background or behind && / ||), "{" for any
    other `{`, "block" for an if / while / until / for / select / case."""
    opens, stack, func = [], [], False
    for i, (words, before, after) in enumerate(top):
        if words[0] in SHELL_BLOCK_ENDS and stack:
            stack.pop()[2] = i
        mine, k = [], 0
        while k < len(words):
            w = words[k]
            if w == "{" or w in SHELL_BLOCKS:
                block, func = ["func" if func else w if w == "{" else "block", i, None, w], False
                mine.append(block)
                stack.append(block)
            elif w == "function":
                func, k = True, k + 1  # `function f {`: f is its name
            elif w not in SHELL_LEADS:
                break
            k += 1
        opens.append(mine)
        func = after == "(" or (words[0] == "function" and not mine)  # `f() {`, `f()` + newline + `{`, `function f` + newline + `{`
    for block in [b for mine in opens for b in mine]:  # a group the shell runs as it is, in this shell
        if (block[0] == "{" and block[2] is not None and top[block[1]][1] in SHELL_OK_BEFORE
                and top[block[2]][2] in SHELL_OK_AFTER):
            block[0] = "group"
    return opens


def _shell_flow(cmds, top, levels=()):
    """What expand_vars needs, reading only the assignments the shell keeps, to read loop and function
    bodies as the shell runs them (T-274), from shell_commands' commands, top list and levels: "starts",
    per index into cmds, the loop and function bodies starting there, outermost first, each (kind as
    _shell_blocks gives it, the index of its last command, its opening word, the function's name);
    "sets", per name the text defines a function by, the names its bodies, and the functions they call,
    may set (_may_set), None for any; "any", what any of them may set; "stable", the names the text sets
    in one command alone, whose value a function body has wherever it's called once that one ran, but
    the shell's own (SHELL_SET_NAMES); "hooks", whether a function may run ahead of any command (a zsh
    hook or trap function, bash's command_not_found_handle, `trap`, `add-zsh-hook`, a zsh
    `*_functions` hook array)."""
    at = {id(words): j for j, (words, _) in enumerate(cmds)}
    starts, sets, calls, bodies = {}, {}, {}, []
    for lvl, found in [(top, cmds)] + list(levels):
        if not lvl:
            continue
        idx = [at[id(words)] for words, _, _ in lvl]
        first = [at[id(found[0][0])]] + [j + 1 for j in idx]  # where each command's own substitutions start
        for words, _, after in lvl:
            head = _command_head(words)
            named = [words[k + 1] for k in range(min(head, len(words) - 1)) if words[k] == "function"]
            if after == "(" and IDENT.fullmatch(words[-1]) and words[-1] not in SHELL_BLOCKS | SHELL_LEADS:
                named.append(words[-1])  # `f() ...`
            sets.update({n: set() for n in named})
        for mine in _shell_blocks(lvl):
            for kind, s, e, w in mine:
                if kind == "func" or w in SHELL_LOOPS:
                    end, name = idx[len(lvl) - 1 if e is None else e], None
                    if kind == "func":
                        name = _function_name(lvl, s)
                        bodies.append((name, first[s], end))
                    starts.setdefault(first[s], []).append((kind, end, w, name))
    for found in starts.values():  # the outermost, ending last, first
        found.sort(key=lambda b: -b[1])
    names = dict.fromkeys({n for words, _ in cmds for n, _, _ in _env_assignments(words)} | {""})

    def join(a, b):  # None is any name
        return None if a is None or b is None else a | b

    for name, lo, hi in bodies:
        for words, docs in cmds[lo:hi + 1]:
            sets[name] = join(sets.get(name, set()), _may_set(words, docs, names))
            head = _command_head(words)
            if head < len(words) and words[head] in sets:
                calls.setdefault(name, set()).add(words[head])
    unnamed = sets.pop(None, set())  # a body whose name wasn't read: any call may run it
    sets = {n: join(v, unnamed) for n, v in sets.items()}
    changed = True
    while changed:  # what the functions a function calls set, it sets
        changed = False
        for n in sets:
            for m in calls.get(n, ()):
                if (new := join(sets[n], sets.get(m, set()))) != sets[n]:
                    sets[n], changed = new, True
    every = unnamed
    for v in sets.values():
        every = join(every, v)
    counts = {}
    for words, docs in cmds:
        got = _may_set(words, docs, names)
        if got is None:
            counts = None
            break
        for n in got:
            counts[n] = counts.get(n, 0) + 1
    stable = set() if counts is None else {n for n, c in counts.items() if c == 1 and n not in SHELL_SET_NAMES
                                            and not n.startswith(("BASH", "ZSH"))}
    hooks = any(SHELL_HOOK_FUNCS.fullmatch(f) for f in sets) or any(
        any(re.search(r"_functions\b", w) for w in words)
        or ((h := _command_head(words)) < len(words) and _program(words[h]) in ("trap", "add-zsh-hook"))
        for words, _ in cmds)
    return {"starts": starts, "sets": sets, "any": every, "stable": stable, "hooks": hooks}


def _function_name(lvl, s):
    """The name of the function whose body command s of a top list opens: `function f {` names it on
    that line, `f() {` and `function f` + newline + `{` on the one before. None if neither does."""
    words = lvl[s][0]
    lead = range(min(_command_head(words), len(words) - 1))
    name = next((words[k + 1] for k in lead if words[k] == "function"), None)
    if name is None and s:
        prev, _, after = lvl[s - 1]
        if after == "(":
            name = prev[-1]
        elif prev[0] == "function" and len(prev) > 1:
            name = prev[1]
    return name


def _may_set(words, docs, names):
    """The names a simple command, as the text shows it, may set (T-274), or None for any: its
    assignments and what _unread_sets finds (names, a dict holding "", to match zsh's setters
    against: "" back means any), or any where it runs text as code in this shell, makes a nameref or
    a tie, sets a name built at run time (_dynamic_name), or its program is an expansion."""
    head = _command_head(words)
    if (_runs_text_here(words) or _ref_links(words) != [] or _dynamic_name(words)
            or (head < len(words) and _unseen(words[head]))):
        return None
    got = {n for n, _, _ in _env_assignments(words)} | set(_unread_sets(words, docs, names))
    return None if "" in got else got


def human_cmd(cmd):
    """Whether a shell command runs a human-only ergon command: approve, reject, close, accept,
    answer, sync, choose, or the interactive review. Only a real call counts: `ergon` (ergon.py, the package's
    folder or __main__.py) as a word of a simple command followed by the verb, wherever that
    command sits (after &&, inside $(...), behind sudo or xargs, in a heredoc or pipe fed to a shell:
    _piped_stdin). The verbs inside a quoted grep pattern or commit message are data and pass. Strings
    given to a program that runs them as code are checked as text, as is anything that can't be split. The
    commands git runs from its own arguments (git_commands: rebase --exec, submodule foreach, an
    alias or a command-valued config key it sets) are checked as commands, as are the ones it runs
    from the environment a command line sets for it (env_commands: GIT_PAGER=..., GIT_EDITOR=...,
    GIT_CONFIG_PARAMETERS=..., GIT_CONFIG_KEY_<n>=... GIT_CONFIG_VALUE_<n>=...). A variable assigned
    earlier in the same text is read as its value (expand_vars: `V=approve; ergon $V`), once with
    every assignment and once with only those the shell keeps (`(E=echo); $E approve`, T-270); an ergon
    call whose verb is still an expansion (`ergon $X`, `ergon $(cat f)`), or a command whose program
    is one ahead of a human-only verb (`$E approve`), runs a verb the guard can't see and counts. A path
    ending in `ergon` that a Python script takes as an argument is no such call (_python_script_arg), nor is
    one that a read-only program takes (_read_only_arg)."""
    top, levels = [], []
    try:
        cmds = shell_commands(cmd, top=top, levels=levels)[0]
    except (ValueError, RecursionError):
        return bool(HUMAN_CMD.search(cmd))
    kept, flow, seen = _kept_commands(top), _shell_flow(cmds, top, levels), []
    cmds = _piped_stdin(cmds, top, levels)  # the same words lists, in the same order: kept and flow hold
    # `$V` and `"$V"`: either may be meant. Every assignment, and only those the shell keeps (T-270),
    # with loop and function bodies read as the shell runs them (T-274).
    for split, keep in ((True, None), (False, None), (True, kept), (False, kept)):
        try:
            view = expand_vars(cmds, split, keep, flow)
        except RecursionError:  # loop and function bodies nested too deep to read: what they run is unseen
            return True
        if view not in seen:
            if _runs_human(cmd, view):
                return True
            seen.append(view)
    return False


def _python_script_arg(words, head, k):
    """Whether words[k] is a path that a Python script takes as an argument, as in
    `python3 -I sim.py /code/ergon $PWD` (T-719). There the path is data, so the expansion after it
    isn't an ergon verb. The script may still run its arguments, so _runs_human asks this only about
    a verb it can't see: a human-only verb in plain text still counts.
    These invariants keep a real ergon call refused:
    - Python is the command's own program, and only options that take no value come before the script.
      So `python3 -m ergon $X` and `python3 -W x.py ergon $X` never match.
    - The text shows the script's name. It ends in `.py` and isn't `ergon.py`.
    - words[k] comes after the script and holds a `/`. A bare `ergon` may be a command's name."""
    if head >= len(words) or not re.fullmatch(r"python[0-9.]*", _program(words[head])):
        return False
    at = head + 1
    while at < len(words) and re.fullmatch(r"-[bBdEiIOPqRsSuvx]+", words[at]):
        at += 1
    if at >= k or "/" not in words[k] or words[at].startswith("-"):
        return False
    script = _program(words[at])
    return script != "ergon.py" and re.fullmatch(r"[\w.-]+\.py", script) is not None


def _read_only_arg(cmd, words, head, k):
    """Whether words[k] is an argument of a program that only reads, as in `ls /code/ergon $PWD` (T-720).
    There it is data, so the expansion after it isn't an ergon verb. As with _python_script_arg,
    _runs_human asks this only about a verb it can't see.
    These invariants keep a real ergon call refused:
    - The command's own program is a bare name that _read_only_words passes with these options.
      So `sudo`, `xargs`, `./ls`, `find -exec` and `rg --pre` never match.
    - The program isn't ergon. It isn't echo or printf either: `echo /code/ergon $X | sh` runs what they print.
    - For find, no word ahead of words[k] is an expansion, which may hold `-exec`.
    - Nothing in cmd can make the program's name run something else (SHELL_REDEFINES)."""
    if k <= head or words[head] in ("ergon", "echo", "printf") or _read_only_words(words[head:]) is not None:
        return False
    if words[head] == "find" and any(_unseen(w) for w in words[head + 1:k]):
        return False
    return not SHELL_REDEFINES.search(re.sub(r"[\\'\"]", "", cmd))  # as in git_config_reason


def _runs_human(cmd, cmds):
    """human_cmd for cmd lexed (and its variables resolved) as cmds."""
    if any(human_cmd(t) for t in env_commands(cmds)):
        return True
    for words, docs in cmds:
        if any(CODE_RUNNER.fullmatch(_program(w)) for w in words):
            if any(HUMAN_CMD.search(t) or (t != cmd and human_cmd(t)) for t in words + [d for d, _ in docs]):
                return True
        if any(expands and re.search(r"\$\(|`", d) and HUMAN_CMD.search(d) for d, expands in docs):
            return True
        if any(human_cmd(t) for t in git_commands(words)):
            return True
        head = _command_head(words)  # `{ $E approve; }`, `builtin $E approve` (T-249)
        for k, w in enumerate(words):
            ergon = _program(w) in ("ergon", "ergon.py") or w.endswith("ergon/__main__.py")
            if not ergon and not (k == head and _unseen(w)):
                continue
            rest = words[k + 1:]
            at = next((m for m, a in enumerate(rest) if not a.startswith("-")), None)
            if at is None:
                continue
            if rest[at] in HUMAN_VERBS or (ergon and rest[at] in ERGON_ONLY_VERBS):
                return True
            if ergon and _unseen(rest[at]) and not (_python_script_arg(words, head, k)
                                                    or _read_only_arg(cmd, words, head, k)):
                return True
            if rest[at] == "review" and any(a == "-i" or (a.startswith("--i") and "--interactive".startswith(a))
                                            for a in rest[at + 1:]):
                return True
    return False


def _piped_stdin(cmds, top, levels):
    """cmds (shell_commands' commands, with its top list and levels) with what a pipe may feed each code
    runner added to its heredoc bodies, as text the shell expands (T-528): `echo 'ergon approve T-1' | sh`
    runs the echoed words as `cat <<EOF | sh` runs the body, and the callers read both alike. Pipelines
    are read per level (the text's own, each $(...), `...` and (...)): a (...) group, or a { ...; } / if /
    while / for / case block piped from or into, is one member. Each command in a pipeline's stretch of
    cmds is fed the words and heredoc bodies of every command ahead of it in that stretch, as written and
    with printf's / echo -e's \\n and \\t read as the characters (`printf 'x\\nergon approve T-1' | sh`).
    Only a command with a CODE_RUNNER word, or whose program is an expansion (`| $S`), is fed, so a
    pipe into anything else (`| cat`, `| grep`) reads as before. It over-reads rather than under:
    inside a piped block, what runs earlier in its body counts as fed to what runs later.
    Invariants: the result holds cmds' own words lists in cmds' order (only fed commands' docs grow),
    so _kept_commands' ids and _shell_flow's indices hold for it; an upstream command is read only from
    its words, so `cat f | sh` passes, as `sh f` does."""
    at = {id(words): k for k, (words, _) in enumerate(cmds)}
    feeds = {}
    for lvl, found in [(top, cmds), *levels]:
        if not lvl:
            continue
        pos = [at[id(words)] for words, _, _ in lvl]
        first, end = at[id(found[0][0])], at[id(found[-1][0])] + 1  # this level's stretch of cmds
        spans = []  # [first entry, last entry] of lvl that a pipeline covers
        for i, (_, before, after) in enumerate(lvl):
            if before == "|":  # from the entry ahead, or a (...) group between that one and this
                spans.append([i, i])
            if after == "|":  # into the next entry, or a (...) group after this one
                spans.append([i, min(i + 1, len(lvl) - 1)])
        for i, mine in enumerate(_shell_blocks(lvl)):
            for _, _, last, _ in mine:
                last = len(lvl) - 1 if last is None else last
                if lvl[i][1] == "|" or lvl[last][2] == "|":
                    spans.append([i, last])
        merged = []
        for span in sorted(spans):
            if merged and span[0] <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], span[1])
            else:
                merged.append(span)
        for a, b in merged:
            # from past the entry ahead of a (so a (...) group ahead of a is in) to b, or to the level's
            # end where b pipes into a (...) group the level ends with
            ahead = []
            for k in range(pos[a - 1] + 1 if a else first, end if lvl[b][2] == "|" else pos[b] + 1):
                words, docs = cmds[k]
                head = _command_head(words)
                if ahead and (any(CODE_RUNNER.fullmatch(_program(w)) for w in words)
                              or (head < len(words) and _unseen(words[head]))):
                    feeds.setdefault(k, []).extend(ahead)
                ahead += words + [d for d, _ in docs]
    out = []
    for k, (words, docs) in enumerate(cmds):
        if k in feeds:
            texts = dict.fromkeys(f for t in feeds[k] for f in (t, t.replace("\\n", "\n").replace("\\t", "\t")))
            docs = docs + [(t, True) for t in texts]
        out.append((words, docs))
    return out


HUMAN_MSG = ("approve / reject / close / accept / answer / sync / choose / init / review -i are human-only; ask the "
             "user to run them in their own terminal")
# The sections GIT_COMMAND_KEYS names keys in: `git config --rename-section user alias` turns keys the
# guard never read as commands (user.name) into ones git runs. The include sections too: renaming one
# into them makes git read a file the guard never checked as config.
GIT_COMMAND_SECTIONS = {"alias", "core", "sequence", "pager", "interactive", "diff", "difftool", "mergetool", "merge",
                        "filter", "credential", "gpg", "remote", "uploadpack", "submodule", "tar", "trailer", "hook",
                        "sendemail", "imap", "browser", "man", "guitool", "instaweb", "include", "includeif",
                        "protocol"}  # protocol: `[s] allow = always` renamed to `protocol.ext` enables ext:: (T-248)
# git's config from the environment: GIT_CONFIG_PARAMETERS ('key'='value' ...) and the GIT_CONFIG_COUNT
# entries GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n>. Group 1 the name, 2 the <n>, 3 `=value` (or `+=...`).
GIT_CONFIG_ENV = re.compile(r"(GIT_CONFIG_PARAMETERS|GIT_CONFIG_(?:KEY|VALUE)_([0-9]+))(\+?=.*)?", re.S)
# One of those names anywhere in a word, and what before it makes a mention a read: `$NAME`, `${NAME}`,
# `${!NAME}`, `${#NAME}`, `env -uNAME`, `env --unset=NAME`. A `${NAME:=value}` sets it.
GIT_CONFIG_ENV_IN = re.compile(r"GIT_CONFIG_(?:PARAMETERS|KEY_|VALUE_)")
GIT_CONFIG_ENV_READ = re.compile(r"(?:\$|\$\{[!#]?|-u|--unset=)$")
# What after a name in `${NAME...}` sets it: `=`, `:=`, zsh's `::=` (the name ends at a non-word character).
GIT_CONFIG_ENV_SETS = re.compile(r"\w*:{0,2}=")
# Programs whose arguments name an environment variable without setting it: `git grep NAME`,
# `git log -S NAME`, `rg NAME`. The shell still expands their words, so `${NAME:=value}` in one sets it.
ENV_READERS = {"printenv", "echo", "grep", "egrep", "fgrep", "rg", "unset", "git"}
# Text that may make a program's name run something else in this shell (a function, an alias, a
# zsh functions[]/aliases[] entry, an autoloaded function, a loaded builtin), which can set the
# variable it is handed. Where it shows, ENV_READERS' arguments are read like any program's.
SHELL_REDEFINES = re.compile(r"\(\s*\)|\b(?:function|functions|alias|aliases|galiases|autoload|enable)"
                             r"(?=[\s\[;&|)]|$)")  # `alias git=read`, `functions[git]=`, not `alias.x`
DYNAMIC_ENV_MSG = ("this command sets a GIT_CONFIG_* variable whose name the guard can't read (an expansion in the "
                   "name, a nameref, `${NAME:=value}`): git can read an alias or command-valued key from it, so it's "
                   "refused. Write `git -c <key>=<value> ...` out in full, or ask the user")


def _unseen(val):
    """Whether a config value isn't all in the text: a `$` or backtick expands it, in the shell now
    or, for a value git runs as shell text, when git runs it (`!$V` reads V then, `!$1` the alias's
    arguments)."""
    return "$" in val or "`" in val


def _unseen_value(key, val):
    """Whether a value for config key hides the command git may run from it (_unseen). For a URL key
    (GIT_URL_KEYS) only an ext:: URL is a command, and git reads the transport from the URL's start:
    a value whose text up to its first expansion can't begin `ext::` (`https://$HOST/r.git`) runs none."""
    if GIT_PROTOCOL_KEY.fullmatch(key):
        return _unseen(val) or val.strip().lower() in ("always", "user")
    if not _unseen(val):
        return False
    return not GIT_URL_KEYS.fullmatch(key.lower()) or _may_be_ext(val)


def _may_be_ext(url):
    """Whether an expansion in url may make it an ext:: URL: git reads the transport from the URL's
    start, so one whose text up to its first expansion can't begin `ext::` (`https://$HOST/r.git`)
    can't be one."""
    head = re.split(r"[$`]", url, maxsplit=1)[0].lower()
    return head.startswith("ext::") or "ext::".startswith(head)


def unseen_url_msg(sub, url):
    return (f"git runs an ext:: URL given to `git {sub}` as a command, and the guard checks that command, but "
            f"here it can't see the URL: `{url}` holds a `$` or backtick expansion. So it's refused. Write the "
            f"URL or the remote's name out in full (`git {sub} https://...`, `git {sub} origin`), or ask the user")


def unseen_config_msg(key, why):
    if GIT_PROTOCOL_KEY.fullmatch(key):
        return (f"`{key}` set to `always` or `user`, or to a value the guard can't see, re-enables git's ext:: "
                f"transport, whose URL runs as a command: {why}. So the setting is refused. Leave it unset or "
                f"set it to `never`, or ask the user")
    if INCLUDE_KEY.fullmatch(key.lower()):
        return (f"git reads the file `{key}` names as more config, and the guard reads that file before git "
                f"does, but here it can't see which file: {why}. So it's refused. Write the path out in full "
                f"(`git -c {key}=<path> ...` or `git config {key} <path>`), or ask the user")
    if GIT_URL_KEYS.fullmatch(key.lower()):
        return (f"git runs an ext:: URL set as `{key}` as a command, and the guard checks that command where it "
                f"is set, but here it can't see the URL: {why}. So the setting is refused. Write the URL out in "
                f"full (`git -c {key}=<url> ...` or `git config {key} <url>`), or ask the user")
    return (f"git runs the value of `{key}` as a command, and the guard checks that command where it is "
            f"defined, but here it can't see it: {why}. So the definition is refused. Write the value out "
            f"in full (`git -c {key}=<command> ...` or `git config {key} <command>`), or ask the user")


def _allow_protocol_reason(words, vals):
    """Why a simple command's GIT_ALLOW_PROTOCOL assignment must not run (T-248), or None: git reads the
    variable as a `:` list of the protocols it allows, so `ext` in it (or a value the text doesn't hold)
    turns the ext:: transport on. It counts where git inherits it: ahead of a git call, alone or
    exported, or ahead of a shell that may run one; ahead of another program it's data. vals holds
    the value set so far, for `+=`. The program is found past reserved words and wrappers
    (_command_head: `{ export GIT_ALLOW_PROTOCOL=ext; }`, `builtin export ...`), T-268."""
    head = _command_head(words)
    prog = _program(words[head]) if head < len(words) else ""
    inherits = (head == len(words) or prog in SHELL_DECLARE or (CODE_RUNNER.fullmatch(prog) is not None and prog != "env")
                or any(True for _ in _git_calls(words)))
    for name, append, val in _env_assignments(words):
        if name != "GIT_ALLOW_PROTOCOL":
            continue
        cur = (vals.get(name, None) if append else "")
        vals[name] = None if cur is None or _unseen(val) else cur + val
        if inherits and (vals[name] is None or "ext" in vals[name].lower().split(":")):
            return ("`GIT_ALLOW_PROTOCOL` listing `ext`, or a value the guard can't see, re-enables git's ext:: "
                    "transport, whose URL runs as a command. So it's refused. List the protocols without `ext` "
                    "(`GIT_ALLOW_PROTOCOL=file:https:ssh`), or ask the user")
    return None


def git_config_reason(cmd):
    """Why a shell command defines a git alias or GIT_COMMAND_KEYS key in a way human_cmd can't
    check, or None: with `git --config-env` (the value is in an environment variable), with a `$` or
    backtick in the value, by renaming a section into or out of one that holds such keys, or through
    GIT_CONFIG_PARAMETERS / GIT_CONFIG_KEY_<n> + GIT_CONFIG_VALUE_<n>; or gives git a repository URL
    (git_url_args) that an expansion may make an ext:: URL, whose command git runs. A value the text holds there
    is read like `git -c`'s, a human-only verb in it refused; a key or value set by an earlier command
    can't be seen, so its other half is refused. Strings run as code are checked too. So is a
    variable set through a name the text doesn't show (indirect_set_msg, _dynamic_name), whatever it is."""
    if why := indirect_set_msg(cmd):
        return why
    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        if re.search(r"--config-env|rename-section|GIT_CONFIG_(PARAMETERS|KEY_|VALUE_)", cmd):
            return ("this command sets git config through --config-env, a section rename or GIT_CONFIG_*, and "
                    "the guard can't split it to see what it defines, so it's refused")
        return None
    env = []  # (name, n, value or None) of each GIT_CONFIG_* any of its commands sets
    protocols = {}  # GIT_ALLOW_PROTOCOL as the text has set it so far (_allow_protocol_reason)
    redefines = SHELL_REDEFINES.search(re.sub(r"[\\'\"]", "", cmd))  # quotes can't hide `function`
    for words, docs in cmds:
        # bash -c '...', a heredoc fed to sh. env's own words are read below; so is a lone NAME=value.
        if any(CODE_RUNNER.fullmatch(_program(w)) and _program(w) != "env" for w in words):
            for t in words + [d for d, _ in docs]:
                if t == cmd or (GIT_CONFIG_ENV.fullmatch(t) and not re.search(r"\s", t)):
                    continue
                if why := git_config_reason(t):
                    return why
        if how := _dynamic_name(words):
            return DYNAMIC_NAME_MSG.format(how=how)
        if why := _allow_protocol_reason(words, protocols):
            return why
        for key, val in git_config_sets(words):
            if val is not None and config_key_runs(key) and _unseen_value(key, val):
                return unseen_config_msg(key, f"`{val}` holds a `$` or backtick expansion"
                                         if _unseen(val) else f"it is set to `{val}`")
        # --config-env's value is an environment variable's. A URL key's is read where this same simple
        # command sets it ahead of git (`U=https://... git --config-env=remote.o.url=U fetch o`).
        shown = {}  # each variable this command sets, to its value, or None where the text can't show it
        for name, append, v in _env_assignments(words):
            if append and shown.get(name) is None:  # `+=` onto a value set outside this command
                shown[name] = None
            else:
                shown[name] = (shown[name] if append else "") + v
        for sets, _, _ in _git_calls(words):
            for key, val, var in sets:
                if val is not None or not config_key_runs(key):
                    continue
                v = shown.get(var) if GIT_URL_KEYS.fullmatch(key.lower()) or GIT_PROTOCOL_KEY.fullmatch(key) else None
                if v is None or _unseen_value(key, v):
                    return unseen_config_msg(key, "`--config-env` has git read it from an environment variable")
                if (c := git_config_command(key, v)) is not None and human_cmd(c):
                    return HUMAN_MSG
        for _, sub, rest in _git_calls(words):
            # a repository argument (`git fetch "$U"`, `git clone "$U" d`, `git remote add o "$U"`): T-236
            for url in git_url_args(sub, rest):
                if _unseen(url) and _may_be_ext(url):
                    return unseen_url_msg(sub, url)
            at = next((j for j, a in enumerate(rest) if a in ("--rename-section", "rename-section")), None)
            if sub != "config" or at is None:
                continue
            names = [a for j, a in enumerate(rest[at + 1:]) if not a.startswith("-")
                     and (j == 0 or rest[at + j] not in ("-f", "--file", "--blob"))]
            if any(_unseen(a) or a.partition(".")[0].lower() in GIT_COMMAND_SECTIONS for a in names):
                return ("`git config --rename-section` into or out of a section that holds git aliases or "
                        "command-valued keys turns values the guard never read as commands into ones git "
                        "runs, so it's refused; ask the user")
        words = _without_messages(words)
        # The program after any NAME=value words. An ENV_READERS one is handed the names after it as
        # text (`git grep NAME`, `echo NAME=value`), unless the text may have made it a function.
        head = next((k for k, w in enumerate(words) if not ASSIGNMENT.match(w)), len(words))
        reader = head < len(words) and _program(words[head]) in ENV_READERS and not redefines
        for k, w in enumerate(words):
            m = GIT_CONFIG_ENV.fullmatch(w)
            if m:
                if reader and k > head:
                    continue
                if (m.group(3) or k > 0) and (k == 0 or words[k - 1] not in ("-u", "--unset")):
                    # NAME=value; or `read NAME`, `printf -v NAME`, `export NAME`, NAME+=...: a value the text doesn't hold
                    val = m.group(3)[1:] if m.group(3) and m.group(3).startswith("=") else None
                    env.append((m.group(1), m.group(2), val))
                continue
            for h in GIT_CONFIG_ENV_IN.finditer(w):
                # `GIT_CONFIG_KEY_$i=...`, `declare -n r=GIT_CONFIG_KEY_0`, `${GIT_CONFIG_KEY_0:=...}`
                # (zsh: `${NAME::=...}`, `${(L)NAME:=...}`). A reader's word only sets it the last way.
                sets = GIT_CONFIG_ENV_SETS.match(w, h.end())
                if reader and k > head:
                    if sets and "${" in w[:h.start()]:
                        return DYNAMIC_ENV_MSG
                    continue
                read = GIT_CONFIG_ENV_READ.search(w[:h.start()])
                if not read or (read.group(0).startswith("${") and sets):
                    return DYNAMIC_ENV_MSG
    keys = {n: v for name, n, v in env if name.startswith("GIT_CONFIG_KEY_")}
    for name, n, val in env:
        if name == "GIT_CONFIG_PARAMETERS":
            if val is None or _unseen(val):
                return unseen_config_msg(name, "its value comes from the environment or an expansion")
            try:
                entries = [e.partition("=")[::2] for e in shlex.split(val)]
            except ValueError:
                return unseen_config_msg(name, "the guard can't split its value")
            for key, v in entries:
                if GIT_PROTOCOL_KEY.fullmatch(key) and _unseen_value(key, v):
                    return unseen_config_msg(key, f"{name} sets it to `{v}`")
                if (c := git_config_command(key, v)) is not None and human_cmd(c):
                    return HUMAN_MSG
        elif name.startswith("GIT_CONFIG_KEY_"):
            if val is None or _unseen(val):
                return unseen_config_msg(name, "the key comes from the environment or an expansion, so git may "
                                         f"run GIT_CONFIG_VALUE_{n}")
            if config_key_runs(val) and not any(
                    nm.startswith("GIT_CONFIG_VALUE_") and m == n for nm, m, _ in env):
                return unseen_config_msg(val, f"its value, GIT_CONFIG_VALUE_{n}, is set by another command")
        else:  # GIT_CONFIG_VALUE_<n>: read as its key, or as any command when the key isn't in the text
            key = keys.get(n)
            if key is not None and not config_key_runs(key):
                continue
            if val is None or _unseen_value(key or "", val):
                return unseen_config_msg(key or name, f"{name} comes from the environment or an expansion")
            runs = [git_config_command(key, val)] if key else [val, val[1:], "git " + val, ext_command(val)]
            if any(c and human_cmd(c) for c in runs):
                return HUMAN_MSG
    return None


# ---------- the remotes approvals trust (T-069) ----------
# In shared mode approvals verify against the approvers file on the trunk as fetched from the
# [shared] remote (gitops.approvers_text); in local mode the trunk a human pulls comes from the remote
# it tracks. An agent that repoints either remote (`git remote set-url`, `remote.<name>.url`, a
# `url.<base>.insteadOf` rewrite) makes the next fetch bring a forged trunk whose approvers file
# verifies. Like the rest of the guard this is a speed bump, not a wall: a write straight into
# .git/config is T-060's, and the structural fix, config an agent can't rewrite, is T-073.
# A remote's URL key, group 1 its name: the section and key are case-blind, the name isn't.
REMOTE_URL_KEY = re.compile(r"(?i:remote)\.(.+)\.(?i:url|pushurl)", re.S)
REMOTE_SECTION = re.compile(r"(?i:remote)\.(.+)", re.S)
URL_SECTION = re.compile(r"(?i:url)\..+", re.S)  # url.<base> and its insteadOf / pushInsteadOf keys
# `git remote` verbs that change a remote's URL or which remote a name means; `add` too, as with
# remove refused it only adds a name that isn't a remote yet. Their options that take the next word.
REMOTE_URL_VERBS = {"set-url", "rename", "remove", "rm", "add"}
REMOTE_VALUED = {"-t", "-m", "--track", "--master"}
# `git config` words that make a call a write, and ones that make it a read. With neither, a key
# followed by a value is a write (`git config remote.origin.url <url>`) and a lone key a read.
CONFIG_WRITE_WORDS = {"--unset", "--unset-all", "--add", "--replace-all", "--remove-section", "--rename-section",
                      "set", "unset", "remove-section", "rename-section"}
CONFIG_READ_WORDS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "get", "list"}
# T-479: which remote and branch the trunk tracks are approvals' input too: an agent that adds a remote
# and points branch.<trunk>.remote (or .merge) at it sends the human's next `git pull` of the trunk
# there, so the trusted names above would no longer be the ones fetched from. A branch's tracking key,
# group 1 the branch name (section and key case-blind, the name not), and its whole section.
TRACK_KEY = re.compile(r"(?i:branch)\.(.+)\.(?i:remote|merge)", re.S)
BRANCH_SECTION = re.compile(r"(?i:branch)\.(.+)", re.S)
# A command that may run git somewhere other than the guard's cwd, so "the current branch" is unknown.
MOVES_GIT = re.compile(r"\b(cd|pushd)\b|(^|\s)-C\b|--git-dir|--work-tree|\bGIT_(DIR|WORK_TREE)\b")
# The short options of these subcommands that take a value (the rest of the word or the next one), and
# the long options of `git branch` that list or delete rather than set a branch's upstream.
TRACK_VALUED = {"branch": "u", "checkout": "bB", "switch": "cC", "worktree": "bB", "push": "o"}
BRANCH_NOT_SETTING = {"--delete", "--list", "--all", "--remotes", "--verbose", "--contains", "--no-contains",
                      "--merged", "--no-merged", "--points-at", "--show-current", "--edit-description"}


def tracking_targets(sub, rest):
    """The local branches whose tracking config (branch.<name>.remote / merge) a git call may write, as
    written (a name, `refs/heads/<name>`, HEAD; "" is the current branch, "*" many): `branch
    -u/--set-upstream-to/--unset-upstream [<branch>]`, the new name of `branch -m/-M/-c/-C` (which move
    or copy the old one's tracking), the name `branch [-f] [-t] <name> [<start>]` creates or resets (a
    start on a remote sets its upstream, by --track or branch.autoSetupMerge), `checkout -b/-B`, `switch
    -c/-C` and `worktree add -b/-B`'s name, `checkout/switch --track <remote>/<name>`'s <name>, and the
    source of each refspec of `push -u/--set-upstream` (every branch with --all, --branches, --mirror).
    It errs toward naming a branch: a long option it doesn't know is read as a flag, so its value may
    be taken for one."""
    opts, pos, dashed = [], [], False
    for k, a in enumerate(rest):
        if not dashed and a == "--":
            dashed = True
        elif not dashed and len(a) > 1 and a.startswith("-"):
            opts.append((k, a))
        else:
            pos.append(k)
    valued = TRACK_VALUED.get(sub, "")
    names = {a.partition("=")[0] for _, a in opts if a.startswith("--")}
    short = "".join(re.match(r"-[^%s]*[%s]?" % (valued, valued) if valued else "-.*", a).group(0)[1:]
                    for _, a in opts if not a.startswith("--"))

    def value(longs):
        """The value of the first of longs (or an abbreviation of one) or of the valued short letters,
        or None; a value in the next word is taken out of the positionals."""
        for k, a in opts:
            if a.startswith("--"):
                word, eq, val = a.partition("=")
                hit = len(word) > 3 and any(f.startswith(word) for f in longs)
            else:
                m = re.match(r"-[^%s]*[%s](.*)" % (valued, valued), a, re.S) if valued else None
                hit, val = bool(m), m.group(1) if m else ""
                eq = bool(val)
            if hit:
                if not eq and k + 1 in pos:
                    pos.remove(k + 1)
                    return rest[k + 1]
                return val
        return None

    def first():
        return [rest[pos[0]] if pos else ""]

    if sub == "branch":
        if value({"--set-upstream-to"}) is not None or "--unset-upstream" in names:
            return first()
        if set("mMcC") & set(short) or names & {"--move", "--copy"}:
            return [rest[pos[-1]]] if pos else []
        if set("dDlarv") & set(short) or names & BRANCH_NOT_SETTING:
            return []
        return first() if pos else []
    if sub in ("checkout", "switch") or (sub == "worktree" and pos and rest[pos[0]] == "add"):
        new = value({"--create", "--force-create"} if sub == "switch" else set())
        if new is not None:
            return [new]
        if sub != "worktree" and ("--track" in names or "t" in short):
            start = first()[0]
            return [start.partition("/")[2] or start]
        return []
    if sub == "push" and ("u" in short or any(len(n) > 6 and "--set-upstream".startswith(n) for n in names)):
        if names & {"--all", "--branches", "--mirror"}:
            return ["*"]
        repo_and_refs = [rest[k] for k in pos if not (k and rest[k - 1] in
                                                       ("--repo", "--receive-pack", "--exec", "-o", "--push-option"))]
        srcs = [r.lstrip("+").partition(":")[0] for r in repo_and_refs[1:]]
        return ["*" if "*" in s else s for s in srcs if s] if srcs else [""]
    return []


def _current_may_be_trunk(cmd, cwd):
    """Whether the branch checked out where cmd's git runs may be the trunk: yes when cmd may move
    (cd, -C, --git-dir, GIT_DIR) or git can't be asked, else whether cwd's HEAD is the trunk."""
    if MOVES_GIT.search(cmd):
        return True
    try:
        r = subprocess.run(["git", "-C", cwd or str(_config.HOME), "symbolic-ref", "-q", "--short", "HEAD"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.stdout.strip() == _config.MAIN


def trusted_remotes():
    """The remote names whose URL approvals trust: the [shared] remote when it's a name (not a URL or
    path) and the remote the trunk tracks (branch.<trunk>.remote), or `origin`, git's default, when
    it tracks none. None when git can't be asked: then every remote counts (fail closed)."""
    out = set()
    if _config.SHARED and not re.search(r"[:/\\]", _config.SHARED["remote"]):
        out.add(_config.SHARED["remote"])
    try:
        r = subprocess.run(["git", "-C", str(_config.HOME), "config", "--get", f"branch.{_config.MAIN}.remote"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    tracked = r.stdout.strip() if r.returncode == 0 else ""
    out.add(tracked if tracked not in ("", ".") else "origin")
    return out


def remote_url_reason(cmd, _trusted=None, cwd=None, _top=None):
    """Why a shell command must not run because it changes where a trusted remote (trusted_remotes)
    fetches from, or which remote and branch the trunk tracks (T-479), or None: `git remote set-url |
    rename | remove | add` naming one, `git config` setting, adding, replacing or unsetting
    `remote.<name>.url` / `pushurl` or `branch.<trunk>.remote` / `merge`, or removing or renaming onto
    their section, any `url.<base>.insteadOf` / `pushInsteadOf` write (it may rewrite any remote's
    URL), a git call that sets or moves the trunk's upstream (tracking_targets: `branch -u <up> <trunk>`,
    `push -u <remote> <trunk>`, ...; one naming the current branch counts when cwd's checkout is on the
    trunk or the command may run git elsewhere), and the same keys set with `git -c`, `--config-env`,
    GIT_CONFIG_PARAMETERS or GIT_CONFIG_KEY_<n>. A name or key with
    a `$` or backtick expansion counts as a trusted one, but as the new name of `remote add` or
    `rename`, which can't take an existing remote's. Reads (`git remote -v`, `get-url`, `git config
    --get`, `-l`) pass. Strings run as code, and the commands git runs from an alias or the environment
    a command sets (git_commands, env_commands), are checked too; text it can't split is refused if
    it looks like one of these."""
    trusted = _trusted if _trusted is not None else [None]  # computed once, on the first candidate
    top = _top or cmd  # the whole command, for whether it may run git outside cwd

    def is_trusted(name):
        if trusted[0] is None:
            trusted[0] = trusted_remotes() or "*"
        return _unseen(name) or trusted[0] == "*" or name in trusted[0]

    def is_trunk(name):  # a branch name as written: "" or HEAD is the current branch, "*" any
        name = name[len("refs/heads/"):] if name.startswith("refs/heads/") else name
        if name in ("", "HEAD", "@"):
            return _current_may_be_trunk(top, cwd)
        return name == "*" or _unseen(name) or name == _config.MAIN

    def key_reason(key, what):  # the refusal for writing key, or None
        m, b = REMOTE_URL_KEY.fullmatch(key), TRACK_KEY.fullmatch(key)
        if b and b.group(1) and is_trunk(b.group(1)):
            return refuse_track(what)
        if (m and is_trusted(m.group(1))) or GIT_INSTEADOF_KEY.fullmatch(key):
            return refuse(what, m.group(1) if m else None)
        return None

    def refuse_track(what):
        return (f"`{what}` changes which remote or branch the trunk `{_config.MAIN}` tracks "
                f"(branch.{_config.MAIN}.remote / merge). A human's `git pull` of the trunk fetches from there, "
                "and approvals verify against the trunk and approvers file it brings, so a remote an agent "
                "added could bring a forged one that verifies; it's refused. Ask the user to change "
                "what the trunk tracks")

    def refuse(what, name=None):
        where = (f"where the remote `{name}` fetches from (or which remote that name means)" if name else
                 "the URL git fetches from for every remote whose URL starts with its value")
        return (f"`{what}` changes {where}. Approvals verify against the trunk and approvers file fetched "
                "from the [shared] remote (or, in local mode, pulled from the remote the trunk tracks), so a "
                "repointed remote would let a forged one verify; it's refused. Ask the user to change the "
                "remote")

    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        if re.search(r"\bremote\s.*\b(set-url|rename|remove|rm|add)\b|insteadof|remote\.\S*\.(push)?url|"
                     r"set-upstream|\bbranch\.\S*\.(remote|merge)\b|\b(branch|push)\b.*\s-\w*u", cmd, re.I):
            return ("this command may change a git remote's URL, or what the trunk tracks, and the guard can't "
                    "split it to see which, so it's refused; ask the user")
        return None
    for words, docs in cmds:
        if any(CODE_RUNNER.fullmatch(_program(w)) for w in words):  # bash -c '...', a heredoc fed to sh
            for t in words + [d for d, _ in docs]:
                if t != cmd and (why := remote_url_reason(t, trusted, cwd, top)):
                    return why
        for name, _, val in _env_assignments(words):
            if name == "GIT_CONFIG_PARAMETERS":
                try:
                    keys = [e.partition("=")[0] for e in shlex.split(val)]
                except ValueError:
                    keys = []  # git_config_reason refuses a value it can't split
            else:
                keys = [val] if name.startswith("GIT_CONFIG_KEY_") else []
            for key in keys:
                if why := key_reason(key, f"{name}={key}"):
                    return why
        for sets, sub, rest in _git_calls(words):
            for key, _, _ in sets:  # -c key=value, --config-env key=VAR
                if why := key_reason(key, f"git -c {key}=…"):
                    return why
            for name in tracking_targets(sub, rest):
                if is_trunk(name):
                    return refuse_track(" ".join(["git", sub] + rest))
            if sub == "remote":
                j = next((m for m, a in enumerate(rest) if not a.startswith("-")), len(rest))
                verb, pos, skip, dashed = (rest[j] if j < len(rest) else ""), [], False, False
                for a in rest[j + 1:]:
                    if skip:
                        skip = False
                    elif not dashed and a == "--":
                        dashed = True
                    elif not dashed and a.startswith("-"):
                        skip = verb == "add" and a in REMOTE_VALUED
                    else:
                        pos.append(a)
                if verb in REMOTE_URL_VERBS:
                    for k, name in enumerate(pos[:2 if verb == "rename" else 1]):
                        # add and rename fail onto a name that is already a remote, so an expansion
                        # as the new name (`git remote add "$N" <url>`, `rename o "$N"`) can only make
                        # a new one: there only a literal trusted name counts
                        new = verb == "add" or k == 1
                        if is_trusted(name) and not (new and _unseen(name)):
                            return refuse(f"git remote {verb} {name}", name)
            elif sub == "config":
                writes = any(a in CONFIG_WRITE_WORDS for a in rest)
                reads = any(a in CONFIG_READ_WORDS or a.startswith("--get") for a in rest)
                sections = any(a in ("--remove-section", "--rename-section", "remove-section", "rename-section")
                               for a in rest)
                for k, a in enumerate(rest):
                    valued = k + 1 < len(rest) and not rest[k + 1].startswith("-")
                    if not (writes or (valued and not reads)):
                        continue
                    if sections:  # --remove-section / --rename-section: either name counts
                        m, b = REMOTE_SECTION.fullmatch(a), BRANCH_SECTION.fullmatch(a)
                        if b and is_trunk(b.group(1)):
                            return refuse_track(f"git config {a}")
                        if (m and is_trusted(m.group(1))) or URL_SECTION.fullmatch(a):
                            return refuse(f"git config {a}", m.group(1) if m else None)
                    elif why := key_reason(a, f"git config {a}"):
                        return why
        for t in git_commands(words):  # an alias's expansion (`git -c alias.x='remote set-url ...' x`)
            if t != cmd and (why := remote_url_reason(t, trusted, cwd, top)):
                return why
    for t in env_commands(cmds):
        if t != cmd and (why := remote_url_reason(t, trusted, cwd, top)):
            return why
    return None


# The GIT_COMMAND_ENV variables only git reads. A value the text doesn't show is refused for these
# (git_env_reason) but not for EDITOR, VISUAL, PAGER, SSH_ASKPASS or LESSOPEN, which other programs read
# too and which a profile or script often sets from another variable.
GIT_ONLY_ENV = {n for n in GIT_COMMAND_ENV if n.startswith("GIT_")}
GIT_ONLY_ENV_IN = re.compile(r"\b(?:" + "|".join(sorted(GIT_ONLY_ENV, key=len, reverse=True)) + r")\b")


# What git_env_reason may read a `$NAME` in a git command variable's value as (T-241). The bash and zsh
# builtins and reserved words that can set a variable whose name the text needn't show (read, printf -v
# into a name built at run time), run text the guard can't see in this shell (eval, source, trap),
# or run a command twice or out of text order (loops, functions). One anywhere in the text means no
# name is read as its value. builtin, command, exec, noglob, nocorrect, time and ! run the word after.
SETS_UNSEEN = {".", "source", "eval", "trap", "alias", "unalias", "enable", "let", "read", "mapfile", "readarray",
               "getopts", "wait", "unset", "pushd", "popd", "set", "shopt", "fc", "r", "bind", "complete",
               "compgen", "compopt", "hash", "autoload", "functions", "unfunction", "emulate", "setopt", "unsetopt",
               "zmodload", "vared", "zle", "getln", "pushln", "zparseopts", "zformat", "zstyle", "zregexparse",
               "sysread", "sysopen", "zstat", "stat", "strftime", "zselect", "zsocket", "ztcp", "zpty", "zftp",
               "zsystem", "zgetattr", "zlistattr", "pcre_compile", "pcre_match", "pcre_study", "sched", "bindkey",
               "compadd", "compset", "compctl", "compcall", "comparguments", "compdescribe", "compvalues", "comptags",
               "comptry", "compfiles", "compgroups", "compquote", "if", "then", "else", "elif", "fi", "case", "esac",
               "for", "foreach", "select", "while", "until", "repeat", "do", "done", "end", "always", "coproc",
               "function", "{", "}"}
SHELL_RUNS_NEXT = {"builtin", "command", "exec", "noglob", "nocorrect", "time", "!", "-"}
# The builtins that set the variables their arguments name: safe with literal names and no nameref (-n)
# or tie (-T), since the name scan in _resolvable_names sees those.
SHELL_DECLARES = SHELL_DECLARE | {"integer", "float", "private"}
# Variables the shell sets itself, with no word naming them (cd sets PWD, `[[ =~ ]]` sets MATCH, zsh
# ties path to PATH): never read as the value the text gave them. BASH_* and ZSH_* too.
SHELL_SET_NAMES = {"PWD", "OLDPWD", "_", "REPLY", "reply", "OPTARG", "OPTIND", "MATCH", "MBEGIN", "MEND", "match",
                   "mbegin", "mend", "PIPESTATUS", "pipestatus", "status", "RANDOM", "SRANDOM", "SECONDS", "LINENO",
                   "EPOCHSECONDS", "EPOCHREALTIME", "BASHPID", "FUNCNAME", "HISTCMD", "COLUMNS", "LINES", "PPID",
                   "UID", "EUID", "GID", "EGID", "USERNAME", "ERRNO", "TRY_BLOCK_ERROR", "DIRSTACK", "dirstack",
                   "COMP_WORDS", "COMPREPLY", "IFS", "PATH", "path", "FPATH", "fpath", "CDPATH", "cdpath", "MANPATH",
                   "manpath", "MAILPATH", "mailpath", "PSVAR", "psvar", "MODULE_PATH", "module_path", "HISTCHARS",
                   "histchars", "argv", "ARGC", "TTYIDLE", "SHLVL"}
IDENT = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*")
# T-242: the builtins that set a variable an argument names, and how. A name built at run time
# (`printf -v "$x"`, `read "$x"`, `export "$x=..."`, a function's `export "$1"`) may be any of git's
# GIT_CONFIG_* or command variables, so git_config_reason and git_env_reason refuse it whatever it is.
# read's and mapfile's options that take a value (in both bash and zsh: a bash-only one, like
# `read -p prompt`, is a flag in zsh and the word after it a name), and zsh's builtins that set a
# variable named by an argument, often an option's, where any expansion among the words counts.
NAME_READS = {"read", "mapfile", "readarray"}
NAME_READ_OPT_ARGS = {"read": "du", "mapfile": "dnOsuCc", "readarray": "dnOsuCc"}
NAME_SETS_ANY = {"vared", "getln", "zparseopts", "zstyle", "zformat", "strftime", "zstat", "sysread", "zselect",
                 "zregexparse", "pcre_match", "zgetattr", "zlistattr", "zsystem"}
# A word of one of those naming one of git's command variables (T-269): the name alone or with a
# subscript (`vared GIT_EDITOR`, `vared 'GIT_EDITOR[1,-1]'`), after an option's letters (`strftime
# -sGIT_EDITOR`) or an `=` (`zparseopts e=GIT_EDITOR`). A style or prompt so named is refused with it.
NAME_SETS_GIT_ENV = re.compile(r"(?:-[A-Za-z]*|[^=]*=)?(" + "|".join(sorted(GIT_ONLY_ENV, key=len, reverse=True))
                               + r")(?:\[.*)?", re.S)
# The options of zsh's print that take a value, the rest of the word or the next one (-v's is the name
# it sets; builtin.c's optstr "abcC:Df:ilmnNoOpPrRsSu:v:x:X:z-"); printf's only option is -v (bash, zsh).
PRINT_OPT_ARGS = {"print": "CfuvxX", "printf": "v"}
# The words ahead of a simple command's program that leave it the program: reserved words that start
# a command, and the wrappers that run the next word as a builtin (SHELL_RUNS_NEXT).
SHELL_LEADS = SHELL_RUNS_NEXT | {"{", "if", "then", "else", "elif", "while", "until", "do"}
# `${!x:=v}` (bash 5) and zsh's `${(P)x::=v}` set the variable x names; a nested `${y}` may be the name.
INDIRECT_SET = re.compile(r"\$\{(?:!|\([^)]*P[^)]*\))(?:[^{}:=]|\$\{[^{}]*\})*:{0,2}=")
DYNAMIC_NAME_MSG = ("this command sets a shell variable whose name the guard can't see ({how}): it may be one of "
                    "git's GIT_CONFIG_* or command variables (GIT_EDITOR, GIT_PAGER, ...), whose value git runs, "
                    "so it's refused. Write the variable's name out in full, or ask the user")


def indirect_set_msg(cmd):
    """DYNAMIC_NAME_MSG if the text holds `${!x:=v}` (bash 5) or zsh's `${(P)x::=v}`, which set the
    variable x names, or None. Read in the raw text: shell_commands splits zsh's `${(P)...}` at its
    `(`, and a quoted or heredoc copy of one is rare enough to refuse along with it (T-242)."""
    if m := INDIRECT_SET.search(cmd):
        return DYNAMIC_NAME_MSG.format(how=f"`{m.group(0)}` sets the variable another one names")
    return None


def _print_var(prog, args):
    """The word naming the variable `print -v` / `printf -v` sets, or None, with print's options read
    the way zsh reads them (T-269): flags combine (`print -rv NAME`, `print -rvNAME`), the options that
    take a value take it first (`print -u 2 -v NAME`, `print -f %s -v NAME`), and `--`, `-`, a word not
    starting with `-`, one like `-1`, or `-R` without -f (the words after it are echo's) ends them.
    zsh reads `--v` as `-v`. An option word holding an expansion is returned itself: it may be -v."""
    takes, seen, j = PRINT_OPT_ARGS[prog], "", 0
    while j < len(args):
        a = args[j]
        j += 1
        if a in ("--", "-") or not a.startswith("-") or a[1:2].isdigit():
            return None
        if _unseen(a):
            return a
        a = a[1:] if a.startswith("--") else a
        for i, c in enumerate(a[1:], 1):
            seen += c
            if c in takes:
                val = a[i + 1:]
                if not val:
                    val, j = (args[j] if j < len(args) else ""), j + 1
                if c == "v":
                    return val
                break
        if prog == "print" and "R" in seen and "f" not in seen:
            return None
    return None


def _read_names(prog, args):
    """The words naming the variables read / mapfile / readarray (NAME_READS) sets: past `--`, every
    word not an option nor an option's value (`-d delim`, `-d:`), zsh's `read 'name?prompt'` without
    its prompt, and the value of bash's `read -a NAME` / `-aNAME`. A subscript is kept (T-271)."""
    names, takes, opts, j = [], NAME_READ_OPT_ARGS[prog], True, 0
    while j < len(args):
        a = args[j]
        j += 1
        if opts and a == "--":
            opts = False
        elif opts and a.startswith("-") and len(a) > 1:
            for i, c in enumerate(a[1:], 1):
                if c in takes or (prog == "read" and c == "a"):
                    if i == len(a) - 1:  # its value is the next word: read's -a NAME is read as a name below
                        j += c != "a"
                    elif c == "a":
                        names.append(a[i + 1:])
                    break
        else:
            names.append(a.partition("?")[0] if prog == "read" else a)
    return names


def _command_head(words):
    """The index of a simple command's program among its words, or len(words) if it has none: past
    NAME=value words, the reserved words that start a command (`{`, `if`, `then`, `do`, `!`, ...),
    `function NAME`, and the wrappers that run the next word (`builtin`, `command`, `exec`) with their
    options (`command -p`, `exec -a NAME`). So `{ export X=v; }`, `if read X` and `builtin printf -v X`
    are export, read and printf (T-249). After `builtin`, `command`, `exec`, `noglob` or zsh's `-`,
    bash and zsh run a NAME=value word as the program's name (`command X=1 cmd` sets no X), so it is
    the program there; after `time`, `!` and zsh's `nocorrect` it is an assignment."""
    k, wrapper = 0, None
    while k < len(words):
        w = words[k]
        if ASSIGNMENT.match(w) and wrapper in (None, "time", "!", "nocorrect"):
            k += 1
        elif w in SHELL_LEADS:
            k, wrapper = k + 1, (w if w in SHELL_RUNS_NEXT else None)
        elif w == "function":
            k += 2  # `function f { ...`: f is its name
        elif wrapper and w.startswith("-") and w != "-":
            k += 1 + (wrapper == "exec" and w == "-a")  # `command -p read`, `exec -a name prog`
        else:
            break
    return min(k, len(words))


def _dynamic_name(words):
    """How a simple command sets a shell variable whose name the text doesn't show, or None: a name
    with a `$` or backtick expansion given to printf / print -v, read, mapfile, getopts, a declare-like
    builtin (`export "$x=v"`, `local "$1"`), a nameref whose target is such a name or is left for a later
    assignment (`declare -n r=$x`, `local -n r`), or an expansion among a zsh setter's words (vared,
    zparseopts, ...). A name the text shows is left to the callers' own checks. Its program is found
    past assignments, reserved words (`if`, `{`, `do`), `function NAME` and wrappers (`builtin`,
    `command`), so the body of a function that sets `"$1"` counts (T-242)."""
    k = _command_head(words)
    if k >= len(words):
        return None
    prog, args = _program(words[k]), words[k + 1:]
    if prog in NAME_SETS_ANY:
        return next((f"`{prog}` sets a variable named by `{a}`" for a in args if _unseen(a)), None)
    if prog in PRINT_OPT_ARGS:
        name = _print_var(prog, args)
        return f"`{prog}` sets a variable named by `{name}`" if name is not None and _unseen(name) else None
    if prog in NAME_READS:
        return next((f"`{prog}` sets a variable named by `{a}`" for a in _read_names(prog, args) if _unseen(a)), None)
    if prog == "getopts":
        name = args[1] if len(args) > 1 else ""
        return f"`getopts` sets a variable named by `{name}`" if _unseen(name) else None
    if prog in SHELL_DECLARES:
        opts = "".join(a[1:] for a in args if a.startswith("-"))
        # `declare -f "$fn"`, `export -f "$fn"`: functions, not variables (zsh's `typeset -F` is a float,
        # a number git can't run as a command)
        if "f" in opts or "F" in opts:
            return None
        for a in args:
            if a.startswith(("-", "+")):
                continue
            name, eq, target = a.partition("=")
            if "p" in opts and not eq:  # `declare -p "$x"` prints it
                continue
            if _unseen(name.removesuffix("+").partition("[")[0]):
                return f"`{prog} {a}` names it with an expansion"
            if prog in ("declare", "typeset", "local") and "n" in opts and (not eq or _unseen(target)):
                return f"`{prog} -n {a}` makes a nameref whose target {'is' if eq else 'may be'} set at run time"
    return None


def _sets_unseen(words):
    """Whether a simple command may set a shell variable the text doesn't name, or run code out of text
    order (SETS_UNSEEN): its program, past assignments and the wrappers that run the next word, is one
    of those, an expansion (`$cmd`), printf / print with -v, or a declare-like builtin with a nameref,
    a tie, or a name built at run time."""
    k = next((k for k, w in enumerate(words) if not ASSIGNMENT.match(w)), len(words))
    start = k
    while k < len(words) and (words[k] in SHELL_RUNS_NEXT or (k > start and words[k].startswith("-"))):
        k += 1
    if k == len(words):
        return False
    prog, args = words[k], words[k + 1:]
    if prog in SETS_UNSEEN or _program(prog) in SETS_UNSEEN or _unseen(prog) or prog.startswith(("{", "}")):
        return True
    opts = "".join(a[1:] for a in args if a[:1] in "-+")
    if prog in ("printf", "print"):
        return "v" in opts
    if prog in SHELL_DECLARES:
        return "n" in opts or "T" in opts or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\+?=.*)?", a, re.S) for a in args if a[:1] not in "-+")
    return False


def _resolvable_names(cmds, top):
    """The names whose `$NAME` / `${NAME}` git_env_reason reads as the value the text gave them, and the
    commands (by id of their words) that give it: a NAME=value command alone, at the top level, not
    behind && / || or a pipe and not piped or put in the background (`P=x; ...`, `P=x && ...`). Every
    other word naming NAME (`read P`, `local P=x`, `X=1 P=y cmd`, `(P=y)`, `$P[1]`, `${P:-x}`, `${P=x}`)
    means its value may not be the one the text shows, and so does a variable the shell sets itself
    (SHELL_SET_NAMES). None at all where a command may set a variable the text doesn't name, or run
    code out of text order (_sets_unseen), or a word holds an indirect expansion (`${!X}`, zsh `${(P)X}`)."""
    sure = {id(w) for w, before, after in top if before in (None, ";", "\n")
            and after in (None, ";", "\n", "&&", "||") and all(ASSIGNMENT.match(x) for x in w)}
    names, others = set(), set()
    for words, _ in cmds:
        if _sets_unseen(words) or any("${!" in w or "${(" in w for w in words):
            return set(), sure
        for w in words:
            for m in IDENT.finditer(w):
                s, e, name = m.start(), m.end(), m.group(0)
                if s == 0 and id(words) in sure and re.match(r"\+?=", w[e:]):
                    names.add(name)
                elif not ((w[s - 1:s] == "$" and w[e:e + 1] not in ("[", "{", ":", "("))
                          or (w[s - 2:s] == "${" and w[e:e + 1] == "}")):
                    others.add(name)
    return {n for n in names - others if n not in SHELL_SET_NAMES and not n.startswith(("BASH", "ZSH"))}, sure


def unseen_env_msg(name, why):
    return (f"git runs the value of {name} as a command, and the guard checks that command where {name} is set, "
            f"but here it can't see it: {why}. So it's refused. Write the value out in full (`{name}=<command> "
            f"git ...`; `~` for your home directory), or ask the user")


def git_env_reason(cmd):
    """Why a shell command sets one of git's own command variables (GIT_ONLY_ENV: GIT_EDITOR, GIT_PAGER,
    GIT_SSH_COMMAND, ...) to a value human_cmd can't check, or None. Where env_commands reads an
    assignment (ahead of a program or a git call, alone, exported): a value with a `$` or backtick
    expansion, now or when git runs it through the shell, or a `+=` onto a value the text didn't set.
    Anywhere: exporting it with no value the text set earlier, `read` / `mapfile` / `printf -v` /
    zsh's `print -v` or `vared` (NAME_SETS_ANY) into it, a `for` / `select` loop over it, a nameref to it, or `${NAME:=value}` with an unseen value (a
    value the text shows is checked by human_cmd). Strings run as code are checked too.
    A `$P` / `${P}` in the value is read as the value the text gave P where that's sure to be the one
    git gets (_resolvable_names: `P=cat; GIT_PAGER=$P git log`), and the value it makes, with what an
    earlier `+=` joined to, is checked by human_cmd here (T-241).
    Any variable set through a name the text doesn't show is refused, whatever it is (indirect_set_msg,
    _dynamic_name: `printf -v "$x"`, a function's `export "$1"`), and so is one of these names handed
    to a program where the text defines a function or alias (SHELL_REDEFINES), which may set it (T-242)."""
    if why := indirect_set_msg(cmd):
        return why
    # zsh's `${(L)NAME:=value}`: shell_commands splits it at its `(`, so it's read in the raw text.
    if m := re.search(r"\$\{\([^)]*\)(" + GIT_ONLY_ENV_IN.pattern + r"):{0,2}=", cmd):
        return unseen_env_msg(m.group(1), f"`{m.group(0)}` sets it, behind zsh flags the guard doesn't read")
    top = []
    try:
        cmds = shell_commands(cmd, top=top)[0]
    except (ValueError, RecursionError):
        if m := GIT_ONLY_ENV_IN.search(cmd):
            return unseen_env_msg(m.group(0), "the guard can't split this command")
        return None
    seen = set()  # the GIT_ONLY_ENV names the text has set to a value it shows
    redefines = SHELL_REDEFINES.search(re.sub(r"[\\'\"]", "", cmd))  # as in git_config_reason
    names, sure = _resolvable_names(cmds, top)
    vals, budget = {}, [MAX_EXPANDED]  # names' values as the text gives them, in text order
    full, through = {}, set()  # GIT_ONLY_ENV values with what `+=` joined; the ones read through a name
    for words, docs in cmds:
        # bash -c '...', a heredoc fed to sh. env's own words are read below.
        if any(CODE_RUNNER.fullmatch(_program(w)) and _program(w) != "env" for w in words):
            for t in words + [d for d, _ in docs]:
                if t != cmd and (why := git_env_reason(t)):
                    return why
        if how := _dynamic_name(words):
            return DYNAMIC_NAME_MSG.format(how=how)
        for name, w in _subscript_assignments(words):  # `GIT_EDITOR[0]=$x`, zsh's `GIT_EDITOR[1]=v git commit` (T-271)
            if name in GIT_ONLY_ENV:
                return unseen_env_msg(name, f"`{w}` sets it through a subscript, which may keep part of a value "
                                      "set outside this command")
        for name, append, val in _env_assignments(words):
            if name in GIT_ONLY_ENV:
                shown = val
                if _unseen(val) and "{" not in re.sub(r"\$\{\w+\}", "", val):  # bash brace-expands export's words
                    shown = _expand_text(val, vals, budget)
                if _unseen(shown):
                    return unseen_env_msg(name, f"`{val}` holds a `$` or backtick expansion")
                if append and name not in seen:
                    return unseen_env_msg(name, "`+=` adds to a value set outside this command")
                seen.add(name)
                full[name] = (full.get(name, "") if append else "") + shown
                if shown != val:
                    through.add(name)
                elif not append:
                    through.discard(name)
                if name in through and human_cmd(full[name]):
                    return HUMAN_MSG
            if id(words) in sure and name in names:
                vals[name] = (vals.get(name, "${" + name + "}") if append else "") + _expand_text(val, vals, budget)
        for w in _without_messages(words, assigns=True):
            # zsh's `::=` too; `${NAME[1]:=v}` sets it through a subscript (T-271)
            for m in re.finditer(r"\$\{(\w+)(\[[^]}]*\])?:{0,2}=([^}]*)(\}?)", w):
                if m.group(1) not in GIT_ONLY_ENV:
                    continue
                if m.group(2) or _unseen(m.group(3)) or "{" in m.group(3) or not m.group(4):
                    return unseen_env_msg(m.group(1), f"`{m.group(0)}` sets it to a value it can't read")
                if human_cmd(m.group(3)):
                    return HUMAN_MSG
                seen.add(m.group(1))
        head = _command_head(words)  # `{ export ...`, `if read ...`, `builtin printf -v ...` (T-249)
        if head == len(words):
            continue
        prog, args = _program(words[head]), words[head + 1:]
        opts = "".join(a[1:] for a in args if re.fullmatch(r"-[A-Za-z]+", a))
        # `printf -v NAME`, `print -rv NAME`, `print -v 'NAME[1]'`; vared, zparseopts, ... handed NAME (T-269)
        if prog in PRINT_OPT_ARGS and (name := (_print_var(prog, args) or "").partition("[")[0]) in GIT_ONLY_ENV:
            return unseen_env_msg(name, f"`{prog} -v` sets it")
        if prog in NAME_SETS_ANY and (m := next(filter(None, map(NAME_SETS_GIT_ENV.fullmatch, args)), None)):
            return unseen_env_msg(m.group(1), f"`{prog}` sets it to a value from outside the text")
        # `read NAME`, `read -r 'NAME[0]'`, zsh's `read 'NAME?prompt'`, `mapfile 'NAME[0]'` (T-271)
        if prog in NAME_READS and (name := next((n for a in _read_names(prog, args)
                                                 if (n := a.partition("[")[0]) in GIT_ONLY_ENV), None)):
            return unseen_env_msg(name, f"`{prog}` sets it from its input")
        for j, a in enumerate(args):
            target = a.partition("=")[2].partition("[")[0]  # `declare -n r=NAME[0]` too (T-271)
            if prog in ("declare", "typeset", "local") and "n" in opts and target in GIT_ONLY_ENV:
                return unseen_env_msg(target, f"`{a}` makes a nameref that sets it under another name")
            if redefines and prog not in SHELL_DECLARE and a.partition("=")[0].removesuffix("+") in GIT_ONLY_ENV:
                # `alias git=export; git GIT_EDITOR=...`, `git() { read "$1"; }; git GIT_EDITOR` (T-242)
                return unseen_env_msg(a.partition("=")[0].removesuffix("+"), "a function or alias this command "
                                      f"defines may make `{prog}` set it")
            if a not in GIT_ONLY_ENV:
                continue
            if prog in ("for", "select") and j == 0:
                return unseen_env_msg(a, f"a `{prog}` loop sets it to each of its words")
            if a not in seen and ((prog == "export" and "n" not in opts)
                                  or (prog in ("declare", "typeset", "local") and "x" in opts)):
                return unseen_env_msg(a, f"`{prog}` exports a value set outside this command")
    return None


# A section header as git reads one: [section], [section.sub], or [section "sub"] (whitespace on one
# line before the quote).
GIT_CONFIG_HEADER = re.compile(r"\[([A-Za-z0-9.-]*)(?:\]|[ \t\v\f\r]+\"((?:[^\"\\\n]|\\[^\n])*)\"\])")


def git_config_entries(text):
    """The entries of text read as a git config file, the way git's own parser (config.c) reads it:
    (key, value) with the key lowercased and qualified by its section, value None for a key with no
    `=`. None if git would refuse the file, so that nothing in it is config."""
    s = text.replace("\r\n", "\n")
    n, i, out, base = len(s), 1 if s.startswith("﻿") else 0, [], ""
    while i < n:
        c = s[i]
        if c in " \t\n\v\f\r":
            i += 1
        elif c in "#;":
            j = s.find("\n", i)
            i = n if j < 0 else j
        elif c == "[":  # [section], [section.sub] or [section "sub"]; a key may follow on the same line
            m = GIT_CONFIG_HEADER.match(s, i)
            if not m:
                return None
            sub = m.group(2)
            base = m.group(1).lower() + ("" if sub is None else "." + re.sub(r"\\(.)", r"\1", sub))
            i = m.end()
        elif c.isascii() and c.isalpha():
            j = i
            while j < n and (s[j].isascii() and s[j].isalnum() or s[j] == "-"):
                j += 1
            key, i = base + "." + s[i:j].lower(), j
            while i < n and s[i] in " \t":
                i += 1
            if i >= n or s[i] == "\n":
                out.append((key, None))
                continue
            if s[i] != "=":
                return None
            val, quote, comment, space, i = [], False, False, 0, i + 1
            while True:
                c, i = (s[i] if i < n else "\n"), i + 1
                if c == "\n":
                    if quote:
                        return None
                    break
                if comment:
                    continue
                if c in " \t\v\f\r" and not quote:
                    space += any(val)
                    continue
                if c in ";#" and not quote:
                    comment = True
                    continue
                val.append(" " * space)
                space = 0
                if c == "\\":
                    c, i = (s[i] if i < n else "\n"), i + 1
                    if c == "\n":  # a continued line
                        continue
                    if c not in 'tbn\\"':
                        return None
                    val.append({"t": "\t", "b": "\b", "n": "\n"}.get(c, c))
                elif c == '"':
                    quote = not quote
                else:
                    val.append(c)
            out.append((key, "".join(val)))
        else:
            return None
    return out


def _command_entries(text):
    """The git aliases and command-valued entries (git_config_command) of text read as git config."""
    return [(k, v) for k, v in git_config_entries(text) or []
            if git_config_command(k, v or "") is not None
            or (GIT_PROTOCOL_KEY.fullmatch(k) and v is not None and _unseen_value(k, v))]


def edit_result(path, tool, inp):
    """(the file's text before, its text after) a Write, Edit or MultiEdit."""
    p = Path(path)
    try:
        before = p.read_text(errors="replace") if p.is_file() else ""
    except OSError:
        before = ""
    if tool == "Write":
        return before, inp.get("content", "")
    after = before
    for e in inp.get("edits") or [inp]:
        old, new = e.get("old_string", ""), e.get("new_string", "")
        after = after.replace(old, new) if e.get("replace_all") else after.replace(old, new, 1)
    return before, after


def config_edit_reason(path, tool, inp):
    """Why an Edit or Write must not run: the file reads as git config afterwards and the edit adds
    an alias or command-valued entry. Any file counts, not only .git/config or ~/.gitconfig: one
    include.path names is config too, and the guard can't tell which files git will include.
    An include it adds is read like `git config include.path`'s (config_file_reason, T-224)."""
    if not path:
        return None
    before, after = edit_result(path, tool, inp)
    old = git_config_entries(before) or []
    for key, val in git_config_entries(after) or []:
        if INCLUDE_KEY.fullmatch(key) and val and (key, val) not in old:
            home = os.path.expanduser("~")
            target = _include_target(val, os.path.dirname(os.path.abspath(path)), home)
            if target and (why := config_file_reason(target, home)):
                return why
    added = _command_entries(after)
    for e in _command_entries(before):
        if e in added:
            added.remove(e)
    if not added:
        return None
    key = added[0][0]
    return (f"after this edit {Path(path).name} reads as a git config file and defines `{key}`, which git runs as "
            f"a command (a git alias or a command-valued key): the guard can't tell which files git reads config "
            f"from, so an edit doesn't define one. Use `git config {key} <value>`, which it checks, or ask the user")


# Files git reads config from, named in shell text: .git/config (and a worktree's or submodule's under
# .git/), config.worktree, ~/.gitconfig and kin, /etc/gitconfig, $XDG_CONFIG_HOME/git/config, and
# `$(git rev-parse --git-dir)/config` or `$GIT_DIR/config`; as a word ends, or inside code.
GIT_CONFIG_NAME = re.compile(r"(?:^|[/\s'\"=(:])(?:\.?gitconfig[\w.-]*|config\.worktree|\.git/(?:[^\s'\"]*/)?config)"
                             r"(?![\w./-])|(?:/git|\)|\$\{?\w+\}?)/config(?:\.worktree)?(?![\w./-])")
# The same files named in any case (T-245): on a case-insensitive filesystem (macOS's, Windows's)
# `.git/CONFIG`, `.Git/config` or `~/.GITCONFIG` is the file git reads. Only the exact names fold: a kin
# such as `.gitconfig.local` is git's only when included, which config_write_reason's fallback matches in
# any case too, so `GitConfig.java` or `Config.yml` still passes.
GIT_CONFIG_NAME_ANY_CASE = re.compile(r"(?:^|[/\s'\"=(:])(?:\.?gitconfig|config\.worktree|\.git/(?:[^\s'\"]*/)?config)"
                                      r"(?![\w./-])|(?:/git|\)|\$\{?\w+\}?)/config(?:\.worktree)?(?![\w./-])", re.I)
# A bare `config` counts where it names a file in a git directory: `cd .git && echo ... >> config`.
GIT_DIR_CONFIG = re.compile(r"/\.git/(?:[^/]+/)*config(?:\.worktree)?$", re.I)
CONFIG_WRITE = re.compile(r"\b(?:ln|dd|rsync)\s")
# A git call that makes a repository (git init, git clone), so a `config` the same command writes may be
# in a git directory that doesn't exist yet when the guard looks (T-239).
GIT_MAKES_REPO = re.compile(r"\bgit\b[^;&|\n]*\s(?:init|clone)\b")


def is_git_dir(d):
    """Whether directory d is a git directory, as git's is_git_directory() tells one: HEAD in it, and
    objects/ and refs/ in it or in the common directory its commondir file names (a linked worktree's).
    A bare repository is one, whatever it's named."""
    try:
        if not os.path.isfile(os.path.join(d, "HEAD")):
            return False
        common = d
        if os.path.isfile(os.path.join(d, "commondir")):
            common = os.path.join(d, Path(d, "commondir").read_text(errors="replace").strip())
        return all(os.path.isdir(os.path.join(common, s)) for s in ("objects", "refs"))
    except (OSError, ValueError):
        return False


class GitDirConfig:
    """Matches, like a compiled pattern's search(), an absolute path to the config or config.worktree of
    any git directory (is_git_dir), so one not named .git too: a bare repository's, `git init
    --separate-git-dir`'s. The path can be the file itself or a symlink to it. The name is compared ignoring case, as macOS's filesystem does.
    With fresh, any file named config counts: the command also makes a repository (GIT_MAKES_REPO)
    whose git directory the guard can't see yet. names_outside_data hands it each word joined to the
    directories the shell may be in, so a relative word is matched from there, never from the guard's cwd."""

    def __init__(self, fresh=False):
        self.fresh = fresh

    def search(self, path):
        if not os.path.isabs(path) or "\0" in path:
            return False
        try:
            paths = {os.path.normpath(path), os.path.realpath(path)}
        except (OSError, ValueError):
            return True  # a path the guard can't resolve is refused rather than let through
        return any(os.path.basename(p).lower() in ("config", "config.worktree")
                   and (self.fresh or is_git_dir(os.path.dirname(p))) for p in paths)


def git_config_files(cwd):
    """The files git reads config from in cwd (`git config --list --show-origin --includes`): the
    system, global and repository files and every file they include, each as git names it and resolved.
    A file an include names counts even while it's empty or missing, which git lists no entry from:
    a shell write that fills it later defines config the guard never saw (T-224)."""
    try:
        r = subprocess.run(["git", "--no-pager", "config", "--list", "--show-origin", "--includes", "-z"],
                           cwd=cwd, capture_output=True, text=True, timeout=10, errors="replace",
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return set()
    out, rec = set(), r.stdout.split("\0")
    for origin, entry in zip(rec[::2], rec[1::2]):
        key, _, val = entry.partition("\n")
        files = []
        if origin.startswith("file:"):
            files.append(os.path.join(cwd, os.path.expanduser(origin[5:])))
        if INCLUDE_KEY.fullmatch(key.lower()) and val:
            base = os.path.dirname(files[0]) if files else None
            files.append(_include_target(val, base, os.path.expanduser("~")))
        out |= {g for f in files if f for g in (os.path.normpath(f), os.path.realpath(f))}
    return out


def config_write_reason(cmd, cwd):
    """Why a shell command must not run because it may write a file git reads config from: it holds a
    shell write and names one (GIT_CONFIG_NAME, a `config` inside a .git directory or in any other git
    directory, such as a bare repository's (GitDirConfig, T-239), or a file git reads or includes from
    cwd), its name in any case, as a case-insensitive filesystem reads it (T-245). What it writes can define an alias or command-valued key the guard never sees, so
    `git config` (checked by human_cmd) or Edit (config_edit_reason) is the way."""
    hit = SHELL_WRITE.search(cmd) or TAR_WRITE.search(cmd) or CONFIG_WRITE.search(cmd)
    if not hit:
        return None
    named = (names_outside_data(cmd, GIT_CONFIG_NAME) or names_outside_data(cmd, GIT_CONFIG_NAME_ANY_CASE)
             or names_outside_data(cmd, GIT_DIR_CONFIG, cwd)
             or names_outside_data(cmd, GitDirConfig(fresh=bool(GIT_MAKES_REPO.search(cmd))), cwd))
    if not named:
        # In any case, as a case-insensitive filesystem opens the file (T-245).
        files = git_config_files(cwd)
        named = bool(files) and names_outside_data(
            cmd, re.compile("|".join(rf"^{re.escape(f)}$" for f in sorted(files)), re.I), cwd)
    if not named:
        return None
    return (f"this command contains `{' '.join(hit.group(0).split())}` and names a file git reads config from "
            f"(.git/config, config.worktree, a bare repository's config, ~/.gitconfig, git/config or one git "
            f"includes): a shell write there "
            f"can define a git alias or command-valued key the guard can't see, so it's refused. Use "
            f"`git config <key> <value>`, which the guard checks, or Edit; or ask the user")


# Where a git call is told to read config from somewhere else (T-224): the environment variables that
# choose its global, system or only config file, its home (~/.gitconfig, ~/.config/git/config) or
# XDG_CONFIG_HOME (git/config under it), and its repository (whose config and config.worktree it reads).
CONFIG_PATH_ENV = {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG", "HOME", "XDG_CONFIG_HOME", "GIT_DIR",
                   "GIT_COMMON_DIR"}
MAX_INCLUDE_DEPTH = 10  # git's own limit on nested includes
MAX_CONFIG_BYTES = 1 << 20  # a config file the guard reads; a bigger one is refused rather than half-read


def _include_target(val, base, home):
    """The file an include.path / includeIf.*.path value names: `~/` from home, a relative path from
    base (the directory of the file holding it; None from the command line, where git refuses one)."""
    if val == "~" or val.startswith("~/"):
        val = os.path.join(home, val[2:])
    elif val.startswith("~"):
        val = os.path.expanduser(val)
    if not os.path.isabs(val):
        if base is None:
            return None
        val = os.path.join(base, val)
    return os.path.normpath(val)


def _gitdir_files(g):
    """The config files git reads from git directory g: its config and config.worktree, and those of
    the common directory its commondir file names (a linked worktree's)."""
    out = [os.path.join(g, "config"), os.path.join(g, "config.worktree")]
    try:
        common = Path(g, "commondir").read_text(errors="replace").strip()
    except OSError:
        return out
    if common:
        c = os.path.normpath(os.path.join(g, common))
        out += [os.path.join(c, "config"), os.path.join(c, "config.worktree")]
    return out


def _repo_config_files(d):
    """The repository config files git run in directory d reads: walking up from d to the first
    directory holding a .git directory, a .git file (gitdir: <dir>), or a bare repository (HEAD,
    objects and refs in the directory itself), that git directory's files (_gitdir_files)."""
    d = os.path.abspath(d)
    while True:
        g, out = os.path.join(d, ".git"), []
        if os.path.isdir(g):
            out += _gitdir_files(g)
        elif os.path.isfile(g):
            try:
                m = re.match(r"gitdir:\s*(.+)", Path(g).read_text(errors="replace").strip())
            except OSError:
                m = None
            if m:
                out += _gitdir_files(os.path.normpath(os.path.join(d, m.group(1))))
        if os.path.isfile(os.path.join(d, "HEAD")) and all(os.path.isdir(os.path.join(d, s)) for s in ("objects", "refs")):
            out += _gitdir_files(d)
        parent = os.path.dirname(d)
        if out or parent == d:
            return out
        d = parent


def chosen_config_msg(path, key, why):
    return (f"git would read config from {path}, and `{key}` there {why}: git runs that value as a command (a git "
            f"alias or command-valued key), and the guard checks one where it's defined, which a file written "
            f"by the shell isn't. So it's refused. Define it with `git config {key} <value>`, which the guard "
            f"checks, or ask the user")


def config_file_reason(path, home, skip=frozenset(), seen=None, depth=0, strict=True):
    """Why git must not read config from file path, or None: an alias or command-valued entry in it, or
    in a file it includes (any includeIf, followed as if its condition held), runs a human-only verb
    or hides its command behind a `$` or backtick (the rule git_config_reason applies to `git config`).
    So does a path that exists but isn't a regular file the guard can read now (/dev/stdin, a pipe,
    /dev/fd/<n>), or one too big to read. A missing file holds nothing yet: a shell write that fills
    it later is config_write_reason's. The files in skip (the ones git reads from the cwd anyway,
    guarded where they're written) aren't read. strict=False skips the expansion rule, for another
    repository's own config file, which is guarded by name where it's written like cwd's (whose
    aliases aren't read at all): a human's `!f() { ...$1...; }; f` alias there isn't refused."""
    seen = set() if seen is None else seen
    if "\0" in path:  # realpath would raise, and a guard that crashes lets the command through
        return f"git would read config from {path!r}, a path holding a NUL byte the guard can't read; it's refused"
    real = os.path.realpath(path)
    if real in seen or real in skip or depth > MAX_INCLUDE_DEPTH or not os.path.exists(real):
        return None
    seen.add(real)
    if os.path.isdir(real) or real == os.devnull:
        return None
    if not os.path.isfile(real):
        return (f"git would read config from {path}, which isn't a regular file the guard can read first (stdin, "
                f"a pipe, a device), so it can't see whether that config defines a git alias or command-valued "
                f"key; it's refused. Write the config to a file and point git at that, or ask the user")
    try:
        with open(real, "rb") as f:
            data = f.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        return None  # git can't read it either
    if len(data) > MAX_CONFIG_BYTES:
        return (f"git would read config from {path}, which is too big for the guard to read before git does, so "
                f"it can't see whether it defines a git alias or command-valued key; it's refused. Ask the user")
    entries = git_config_entries(data.decode(errors="replace")) or []
    for key, val in entries:
        c = git_config_command(key, val or "")
        if c is None:
            continue
        if strict and _unseen_value(key, val or ""):
            return chosen_config_msg(path, key, f"holds a `$` or backtick expansion (`{val}`), which hides the command")
        if human_cmd(c):
            return chosen_config_msg(path, key, "runs a human-only command (" + HUMAN_MSG.split(";")[0] + ")")
    for key, val in entries:
        if INCLUDE_KEY.fullmatch(key) and val:
            target = _include_target(val, os.path.dirname(real), home)
            if target and (why := config_file_reason(target, home, skip, seen, depth + 1, strict)):
                return why
    return None


def _git_dir_opts(words, k):
    """The -C directories and --git-dir of the git call at words[k], in order, as (option, value)."""
    out, i = [], k + 1
    while i < len(words) and words[i].startswith("-"):
        a = words[i]
        if a.startswith("--git-dir="):
            out.append(("--git-dir", a[len("--git-dir="):]))
        elif a in GIT_OPT_ARG and i + 1 < len(words):
            i += 1
            if a in ("-C", "--git-dir"):
                out.append((a, words[i]))
        i += 1
    return out


def _env_includes(env):
    """The include values the GIT_CONFIG_PARAMETERS / GIT_CONFIG_KEY_<n> + GIT_CONFIG_VALUE_<n> of env
    set, as (key, value); a value None where the text doesn't show it."""
    out = []
    params = env.get("GIT_CONFIG_PARAMETERS", "")
    if params:
        try:
            out += [(k, v) for k, _, v in (e.partition("=") for e in shlex.split(params))
                    if INCLUDE_KEY.fullmatch(k.lower())]
        except ValueError:
            pass  # git_config_reason refuses a value it can't split
    for name, key in env.items():
        m = re.fullmatch(r"GIT_CONFIG_KEY_([0-9]+)", name)
        if m and key and INCLUDE_KEY.fullmatch(key.lower()):
            out.append((key, env.get(f"GIT_CONFIG_VALUE_{m.group(1)}")))
    return out


def unseen_source_msg(name, why):
    return (f"{name} chooses where git reads config from, and the guard reads those files before git does, but "
            f"here it can't see where: {why}. So it's refused. Write the path out in full, or ask the user")


def config_source_reason(cmd, cwd, _base=None):
    """Why a shell command must not run because a git call in it reads config from files the agent
    picked, which a plain shell write (not named as config at the time) can have filled with an alias
    or command-valued key, or None (T-224). The routes: GIT_CONFIG_GLOBAL / GIT_CONFIG_SYSTEM /
    GIT_CONFIG, HOME or XDG_CONFIG_HOME set for the call (ahead of it, behind env, or exported earlier
    in the text); --git-dir, GIT_DIR or GIT_COMMON_DIR; include.path / includeIf.*.path set by -c,
    GIT_CONFIG_PARAMETERS, GIT_CONFIG_KEY_<n>, `git config` or `git clone -c`; and -C or an earlier
    `cd` into another repository. Each file one brings in, and every file it includes, is read now by
    config_file_reason, except those git reads from cwd anyway (git_config_files). Refused too: a path
    the text doesn't show; and a route in a command that also holds a shell write, which could fill
    the file after the guard read it and before git does. -C or cd into another repository whose config
    file is named like one (.git/config, which config_write_reason guards by name) isn't refused for
    a write in the same command, so `git -C ../other diff > p` passes. Strings run as code are checked
    too. What other programs write (a script, a process left running) can't be seen: a speed bump."""
    routes = re.compile(r"GIT_CONFIG(_GLOBAL|_SYSTEM)?=|GIT_(COMMON_)?DIR|--git-dir|include(if)?\.|"
                        r"\b(HOME|XDG_CONFIG_HOME)=.*\bgit\b", re.I | re.S)
    try:
        if "\0" in cmd:  # a path holding one would crash os.path.realpath, and a crash lets the command through
            raise ValueError("NUL")
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        if routes.search(cmd) or ("\0" in cmd and re.search(r"\bgit", cmd)):
            return ("this command points git at config files it chose (GIT_CONFIG_*, GIT_DIR, --git-dir, HOME or "
                    "an include) and the guard can't split it to read them, so it's refused")
        return None
    hit = SHELL_WRITE.search(cmd) or TAR_WRITE.search(cmd) or CONFIG_WRITE.search(cmd)
    home = os.path.expanduser("~")
    base = _base if _base is not None else {}  # lazily: the files git reads from cwd
    env, run = {}, os.path.normpath(cwd)  # the variables later commands inherit; the shell's directory, None if unseen

    def skip():
        if "files" not in base:
            base["files"] = {os.path.realpath(f) for f in git_config_files(cwd)}
        return base["files"]

    for words, docs in cmds:
        if any(CODE_RUNNER.fullmatch(_program(w)) and _program(w) != "env" for w in words):
            for t in words + [d for d, _ in docs]:
                if t != cmd and (why := config_source_reason(t, run or cwd, base)):
                    return why
        local = dict(env)
        for name, append, val in _env_assignments(words):
            if name in CONFIG_PATH_ENV or name.startswith("GIT_CONFIG_"):
                local[name] = (None if local.get(name, "") is None else local.get(name, "") + val) if append else val
        head = _command_head(words)  # `{ export HOME=...; }`, `builtin cd ...` (T-268)
        if head == len(words) or _program(words[head]) in SHELL_DECLARE:
            env = local
        if head < len(words) and _program(words[head]) in ("cd", "pushd"):
            target = next((w for w in words[head + 1:] if not w.startswith("-") or w == "-"), "~")
            if run is None or _unseen(target) or target == "-" or target.startswith("+"):  # cd -, pushd +1
                run = None
            else:
                run = os.path.normpath(os.path.join(run, os.path.expanduser(target)))
        for k, w in enumerate(words):
            if _program(w) != "git":
                continue
            explicit, implicit = [], []  # (what, file): chosen config files; another repository's
            where, cenv = run, dict(local)
            for opt, val in _git_dir_opts(words, k):
                if _unseen(val) or (where is None and not os.path.isabs(os.path.expanduser(val))):
                    return unseen_source_msg(f"git {opt}", f"`{val}` holds an expansion, or an earlier `cd` does")
                if opt == "-C":
                    where = os.path.normpath(os.path.join(where or "/", os.path.expanduser(val)))
                else:
                    cenv["GIT_DIR"] = val  # read from the directory the -C options end in
            for name in sorted(CONFIG_PATH_ENV & cenv.keys()):
                val = cenv[name]
                if not val or _unseen(val):
                    return unseen_source_msg(name, f"its value is empty or set by an expansion, a process substitution "
                                                   f"or an earlier command (`{val or ''}`)")
                val = os.path.expanduser(val)
                if where is None and not os.path.isabs(val):
                    return unseen_source_msg(name, "an earlier `cd` goes to a directory the text doesn't show")
                p = os.path.normpath(os.path.join(where or "/", val))
                if name == "HOME":
                    explicit.append((name, os.path.join(p, ".gitconfig")))
                    if "XDG_CONFIG_HOME" not in cenv:
                        explicit.append((name, os.path.join(p, ".config", "git", "config")))
                elif name == "XDG_CONFIG_HOME":
                    explicit.append((name, os.path.join(p, "git", "config")))
                elif name in ("GIT_DIR", "GIT_COMMON_DIR"):
                    explicit += [(name, f) for f in _gitdir_files(p)]
                else:
                    explicit.append((name, p))
            # include settings: -c (git takes an absolute or ~ path only), GIT_CONFIG_*; `git config` and
            # `clone -c` store one, relative to the file it lands in, so a relative path is tried from each
            # place that can be.
            pairs = _env_includes(cenv) + [(key, val) for key, val in git_config_sets(words[k:])
                                           if INCLUDE_KEY.fullmatch(key.lower())]
            for key, val in pairs:
                if not val or _unseen(val):
                    return unseen_config_msg(key, "its value is empty, or comes from the environment or an expansion")
                bases = {home}
                if where:
                    bases |= {where} | {os.path.dirname(f) for f in _repo_config_files(where)}
                explicit += [(key, t) for b in sorted(bases) if (t := _include_target(val, b, home))]
            moved = where is not None and os.path.realpath(where) != os.path.realpath(cwd)
            if moved:
                implicit = [("another repository", f) for f in _repo_config_files(where)]
                # A directory the command may make a repository of first (it doesn't exist yet, or a git
                # init / clone runs too), with a config it writes there: the guard has nothing to read now.
                if hit and (not os.path.isdir(where) or any(sub in ("init", "clone") for words2, _ in cmds
                                                            for _, sub, _ in _git_calls(words2))):
                    implicit.append(("another repository", os.path.join(where, "config")))
            if not explicit and not implicit:
                continue
            fresh = [(what, f) for what, f in explicit + implicit if os.path.realpath(f) not in skip()]
            if hit:
                late = [(what, f) for what, f in fresh if f != os.devnull
                        and ((what, f) in explicit or not GIT_CONFIG_NAME.search(f))]
                if late:
                    what, f = late[0]
                    return (f"this command points git at config it chose ({what}: {f}) and also contains "
                            f"`{' '.join(hit.group(0).split())}`, which could write that file after the guard read "
                            f"it and before git does, so it's refused. Run the write as its own command first, so "
                            f"the guard can read the file before git does")
            for what, f in fresh:
                strict = (what, f) in explicit or not GIT_CONFIG_NAME.search(f)
                if why := config_file_reason(f, home, skip(), strict=strict):
                    return why
    return None


def frontmatter(text):
    """The fields of a task file's frontmatter, read by tasks.parse_fields: quotes and list
    style don't change a value."""
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    out, bad = _tasks.parse_fields(m.group(1))
    for _, line in bad:  # a line ergon can't read still counts for the guard: ` key: v` is key `key`
        key, _, val = line.partition(":")
        out.setdefault(key.strip(), _tasks._scalar(val))
    return out


def shared_companion_reason(tool, inp):
    """Why a dispatched worker's tool call must not run because it changes a companion's shared
    checkout, or None. Each worker whose task touches a companion has its own worktree of it."""
    for c in _config.COMPANIONS:
        why = (f"{c['path']} is the shared {c['name']} checkout; dispatched workers never change it. "
               f"If your task touches {c['name']}, its worktree is {c['rel']} inside your own "
               "worktree; if it has none, stop blocked")
        if tool == "Bash":
            cmd = inp.get("command", "")
            shared = re.compile(re.escape(str(c["path"])) + r"|(?:\.\./)+" + re.escape(c["rel"]) + r"\b")
            if shared.search(cmd) and (SHELL_WRITE.search(cmd) or GIT_WRITE.search(cmd)):
                return why
            continue
        path = inp.get("file_path", "")
        if not path:
            continue
        try:
            Path(path).resolve().relative_to(c["path"].resolve())
        except ValueError:
            continue
        return why
    return None


# The dispatched worker's worktree, set by runner.run_proc in the agent's environment (T-634). The
# guard's process inherits it from Claude Code, whose environment the worker's own shell can't change.
WORKTREE_ENV = "ERGON_WORKTREE"


def worker_temp_dirs():
    """The temp dirs a worker may write: those worker_sandbox gives its shell, plus $TMPDIR."""
    return ["/tmp", tempfile.gettempdir(), os.environ.get("TMPDIR")]


def worker_write_roots(cwd):
    """The real paths a worker's file tools may change: its worktree (companion worktrees live
    inside it) and the temp dirs worker_sandbox lets its shell write. The worktree is WORKTREE_ENV,
    else the call's cwd; with neither, only the temp dirs."""
    wt = os.environ.get(WORKTREE_ENV) or cwd
    roots = [wt, *worker_temp_dirs()]
    return list(dict.fromkeys(os.path.realpath(r) for r in roots if r and os.path.isabs(r)))


def outside_worktree_reason(inp, cwd):
    """Why a worker's Edit, Write, MultiEdit or NotebookEdit must not run because its target lies
    outside worker_write_roots, or None (T-634): shell config, LaunchAgents, the main checkout's
    .git/hooks, ~/.claude/settings.json and the like would outlive the task unapproved.
    Invariants: the target is judged by its realpath, so a symlink inside the worktree counts as
    where it points, and a file that doesn't exist yet as where its (resolved) parent is; a relative
    path is taken from the call's cwd, as the tool would; no target at all is refused (fail closed)."""
    path = inp.get("file_path") or inp.get("notebook_path") or ""
    roots = worker_write_roots(cwd)
    base = cwd or os.environ.get(WORKTREE_ENV)
    real = None
    if path and (os.path.isabs(path) or base):
        real = os.path.realpath(os.path.join(base or "", path))
        if any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
            return None
    shown = path or "(no path)"
    if real and real != os.path.normpath(path):
        shown += f" (really {real})"
    return (f"{shown} is outside your worktree; a dispatched worker's file tools change only the worktree "
            "and the temp dirs. If the task needs that file changed, don't work around this: say so in "
            "your report (a FOUND line, or RESULT: blocked)")


# ---------- the trunk's checkout (T-346) ----------
# Code changes only through an approved task, worked in its own worktree (dispatch makes one per
# task, `ergon start` one per epic). An agent's edit of a tracked file in the main checkout leaves a
# local change there that makes dispatch's merges fail ("Your local changes ... would be overwritten
# by merge"), so the guard refuses it: Edit, Write, MultiEdit and NotebookEdit, and the shell writes
# whose target it can name (trunk_write_targets). Invariants:
# - the trunk's checkout is _config.HOME, the main worktree, whatever branch it has checked out;
# - a path counts when it resolves inside HOME to a file `git ls-files` lists there, or to a
#   directory holding one, outside the state directory, the worktrees directory and .claude/
#   (legacy scratch). Only the configured worktrees folder is exempt under .ergon/.
#   A task or epic worktree and a
#   companion checkout are other checkouts, so HOME's ls-files never lists their files;
# - a new, untracked file isn't refused: it can't make a merge fail over local changes;
# - a speed bump, not security: a write whose target it can't name (python -c, git apply, xargs,
#   a $VAR path) passes, and so does anything a human runs in their own shell.

TRUNK_MSG = ("{rel} is tracked in the trunk's checkout ({home}), and an agent never changes code there: "
             "code changes only inside an approved task's worktree, which dispatch makes. File this change "
             "as a task with `ergon new task \"<title>\"` and wait for a human to approve it, or ask the user to "
             "make it themselves")
_TRACKED = {}  # HOME -> (tracked files, the directories holding them), casefolded; one ls-files per hook call


def _trunk_tracked():
    home = _config.HOME
    if home not in _TRACKED:
        try:
            out = _gitops.git("ls-files", "-z", raw=True, cwd=home)
        except _gitops.GitError:
            out = ""
        files = {f.casefold() for f in out.split("\0") if f}
        dirs = {""} if files else set()
        for f in files:
            parts = f.split("/")
            dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
        _TRACKED[home] = (files, dirs)
    return _TRACKED[home]


def trunk_file(path, cwd=None):
    """path relative to the trunk's checkout if it names a tracked file there, or a directory
    holding one, outside the state, the worktrees directory and .claude/; else None. A relative
    path is read from cwd (default: the trunk's checkout). Compared casefolded, as a
    case-insensitive filesystem (macOS's default) reads a name."""
    if not path or "\0" in path:
        return None
    try:
        p = Path(os.path.join(cwd or _config.HOME, os.path.expanduser(path))).resolve()
        rel = p.relative_to(Path(_config.HOME).resolve())
    except (ValueError, OSError, RuntimeError):
        return None
    if rel.parts[:1] == (".claude",):
        return None
    for d in (_config.STATE, _config.WORKTREES):
        try:
            p.relative_to(Path(d).resolve())
            return None
        except (ValueError, OSError, RuntimeError):
            pass
    key = "" if rel == Path(".") else rel.as_posix()
    files, dirs = _trunk_tracked()
    return (key or ".") if key.casefold() in files or key.casefold() in dirs else None


def trunk_edit_reason(path):
    """Why an Edit, Write, MultiEdit or NotebookEdit of path must not run because it changes a
    tracked file in the trunk's checkout, or None."""
    rel = trunk_file(path)
    return TRUNK_MSG.format(rel=rel, home=_config.HOME) if rel else None


# The shell writes whose targets trunk_write_targets names: each of these programs writes or removes
# every operand, or (cp, install, ln) its last one or its -t directory.
WRITES_ALL = {"tee", "rm", "mv", "truncate", "shred", "unlink", "rmdir"}
WRITES_LAST = {"cp", "install", "ln"}
# Programs that run the next one: the program they start is the one that writes.
WRAPPERS = {"sudo", "doas", "env", "command", "builtin", "exec", "nice", "nohup", "time", "timeout", "stdbuf"}
REDIRECT_TARGET = re.compile(r"(?:&>>?|>>?\|?|>&)[ \t]*(\"[^\"]*\"|'[^']*'|[^\s;&|()<>'\"]+)")


def _writer(words):
    """(the program a simple command runs, its arguments): past assignments and wrappers (sudo, env,
    nice, ...) and their options; `git rm` / `git mv` as rm / mv."""
    i = 0
    while i < len(words) and (ASSIGNMENT.match(words[i]) or _program(words[i]) in WRAPPERS):
        i += 1
        while i < len(words) and (words[i].startswith("-") or words[i].isdigit()):
            i += 1
    if i >= len(words):
        return "", []
    prog, rest = _program(words[i]), words[i + 1:]
    if prog == "git":
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            k += 2 if rest[k] in GIT_OPT_ARG else 1
        if k < len(rest) and rest[k] in ("rm", "mv"):
            return rest[k], rest[k + 1:]
    return prog, rest


def _write_operands(prog, args):
    """The words a writing program writes or removes, by its arguments; [] for any other program."""
    ops, opts = [], True
    for a in args:
        if opts and a == "--":
            opts = False
        elif not (opts and a.startswith("-") and a != "-"):
            ops.append(a)
    if prog in WRITES_ALL:
        return ops
    if prog in WRITES_LAST:
        for k, a in enumerate(args):
            if a in ("-t", "--target-directory") and k + 1 < len(args):
                return [args[k + 1]]
            if a.startswith("--target-directory="):
                return [a.split("=", 1)[1]]
        return ops[-1:] if len(ops) > 1 else []
    if prog == "sed" and any(a.startswith("--in-place") or re.match(r"-[A-Za-z]*i", a) for a in args):
        return ops
    if prog == "perl" and any(re.match(r"-[A-Za-z]*i", a) for a in args):
        return ops
    if prog == "dd":
        return [a[3:] for a in args if a.startswith("of=")]
    return []


def trunk_write_targets(cmd, dirs, depth=0):
    """The paths a shell command writes that it can name, each joined to the directories the shell may
    be in (after a `cd` or `pushd` before it): a redirect's target, and the operands of the programs
    _write_operands knows. Text handed to a shell or interpreter (bash -c, a heredoc fed to sh) is read
    the same way. Text it can't split names nothing."""
    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        return []
    redirected = {t[1:-1] if t[:1] in "\"'" else t for t in REDIRECT_TARGET.findall(cmd)}
    dirs, out = set(dirs), []
    for words, docs in cmds:
        prog, args = _writer(words)
        targets = [w for w in words if w in redirected] + _write_operands(prog, args)
        out += [os.path.join(d, os.path.expanduser(t)) for t in targets for d in dirs
                if t and not re.search(r"[$`]", t)]
        runs = bool(prog) and CODE_RUNNER.fullmatch(prog)
        live = [d for d, expands in docs if runs or (expands and re.search(r"\$\(|`", d))]
        if depth < 4:
            for t in (args if runs else []) + live:
                if t != cmd:
                    out += trunk_write_targets(t, dirs, depth + 1)
        if prog in ("cd", "pushd") and len(dirs) < MAX_CWDS:
            target = os.path.expanduser(next((w for w in args if not w.startswith("-")), "~"))
            dirs |= {os.path.normpath(os.path.join(d, target)) for d in dirs}
    return out


def trunk_write_reason(cmd, cwd):
    """Why a shell command must not run because it writes a tracked file in the trunk's checkout, or None."""
    for path in trunk_write_targets(cmd, {cwd}):
        rel = trunk_file(path)
        if rel:
            return TRUNK_MSG.format(rel=rel, home=_config.HOME)
    return None


POLICY_MSG = "the policies file is written by a human only (the p answer of the interactive review); propose one with a `POLICY: <title> — <why>` line"


def is_policies(path):
    """Whether path is the policies file, or its copy in a task worktree."""
    rel = _config.POLICIES.relative_to(_config.HOME).as_posix()
    return bool(path) and (str(Path(path).resolve()) == str(_config.POLICIES.resolve())
                           or Path(path).as_posix().endswith("/" + rel))


RUNS_WRITER = "run logs and history.jsonl under the state's runs/ are written by dispatch and the ergon CLI only"
RUNS_MSG = RUNS_WRITER + ("; read them, don't write them: they're dispatch's record of every round and verdict")


def is_runs(path):
    """Whether path is in the state's runs/ (history.jsonl, worker, verify and review logs),
    or in its copy in a task worktree."""
    if not path:
        return False
    p = Path(path)
    try:
        p.resolve().relative_to(_config.RUNS.resolve())
        return True
    except ValueError:
        return bool(_config.RUNS_PATH.search(p.as_posix()))


APPROVALS_MSG = ("the signed approvals under the state's approvals/ are written by ergon's human commands only; "
                 "read them, don't write them")


def is_approvals(path):
    """Whether path is in the state's approvals/, or in its copy in a task worktree."""
    if not path:
        return False
    folder = _gitops.approvals_dir()
    # Invariant: every signed message and signature is a file under approvals_dir().
    if Path(path).resolve().is_relative_to(folder.resolve()):
        return True
    return f"/{folder.relative_to(_config.HOME).as_posix()}/" in Path(os.path.abspath(path)).as_posix() + "/"


def names_outside_data(cmd, pattern, cwd=None, cd_names=True):
    """Whether shell text names pattern anywhere but in a heredoc's data. A heredoc's body is data
    (`cat > tests/t.py <<'EOF'` writing a test that mentions the path) unless it reaches a program
    that runs it or turns it into arguments (a shell or interpreter, xargs, also through a pipe),
    or it expands a $(...) or `...`. Text that can't be split is matched whole.
    With cwd (where the command runs), a word also counts as the path it names from there, after
    any `cd` or `pushd` before it: `cd .ergon/tasks && echo x > items/T-001.md` names items/. A `cd`
    can fail or sit in a subshell, so a word is tried from every directory the shell may be in.
    With cd_names=False, the directory a `cd` or `pushd` moves to doesn't count as named: only the words
    after it, from there (`cd .ergon/tasks && echo x > notes.md` names no task file, and `sed -i … .` there does)."""
    return _names_outside_data(cmd, pattern, {os.path.normpath(cwd)} if cwd else set(), cd_names)


MAX_CWDS = 256  # directories _names_outside_data follows before it gives up and counts the text as a match


def _chdir_targets(words):
    """Directories that `env -C/--chdir`, `make -C`, `tar -C` and `git -C` in a command's words
    start their command in."""
    out = []
    for k, w in enumerate(words):
        prog = _program(w)
        if prog not in ("env", "make", "gmake", "tar", "git"):
            continue
        rest = words[k + 1:]
        for i, a in enumerate(rest):
            if a.startswith("--chdir=") and prog == "env":
                out.append(a[8:])
            elif a.startswith("--directory=") and prog in ("make", "gmake", "tar"):
                out.append(a[12:])
            elif a in ("-C", "--chdir", "--directory") and i + 1 < len(rest):
                out.append(rest[i + 1])
            elif a.startswith("-C") and len(a) > 2 and prog in ("make", "gmake", "tar"):
                out.append(a[2:])
    return out


_MSG_SHORT = re.compile(r"-[A-Za-z]*m$")


def _without_messages(words, assigns=False):
    """The words of a command minus the values of `git commit/tag/notes -m` and `--message[=]`, which are
    text, not paths. A value with $(...) or backticks may run a command, so it stays; with assigns, so does
    one with a `${NAME:=...}` / `${NAME=...}`, which the shell expands in a double-quoted message (T-251)."""
    k = next((i for i, w in enumerate(words) if _program(w) == "git"), None)
    if k is None or not any(w in ("commit", "tag", "notes") for w in words[k + 1:]):
        return words
    live = re.compile(r"\$\(|`|\$\{\w+:{0,2}=" if assigns else r"\$\(|`")
    out, skip = [], False
    for w in words:
        if skip:
            skip = False
            if not live.search(w):
                continue
        elif w == "--message" or _MSG_SHORT.match(w):
            skip = True
        elif w.startswith("--message=") and not live.search(w):
            continue
        out.append(w)
    return out


def _names_outside_data(cmd, pattern, dirs, cd_names=True):
    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        return bool(pattern.search(cmd))
    dirs = set(dirs)

    def names_in(t, ds):
        return any(pattern.search(os.path.normpath(os.path.join(d, os.path.expanduser(t)))) for d in ds)

    def names(t):
        return bool(pattern.search(t)) or names_in(t, dirs)

    for words, docs in cmds:
        words = _without_messages(words)
        runs = any(CODE_RUNNER.fullmatch(_program(w)) for w in words)
        code = runs or any(_program(w) == "xargs" for w in words)
        live = [d for d, expands in docs if code or (expands and re.search(r"\$\(|`", d))]
        moves = cd_names or _writer(words)[0] not in ("cd", "pushd")  # whether a cd's words count as named
        if any(names(t) for t in (words if moves else []) + live):
            return True
        # env -C tasks sh -c '...', make -C tasks, tar -C tasks -x...: the command and the text it runs
        # start in another directory. tar and make write into the directory itself, so probe its children.
        moved = _chdir_targets(words)
        if moved and dirs:
            inner = {os.path.normpath(os.path.join(d, t)) for d in dirs for t in moved}
            if len(dirs | inner) > MAX_CWDS:
                return True
            if any(pattern.search(os.path.join(d, sub)) for d in inner for sub in ("items", "epics", "runs")
                   if any(_program(w) == "tar" for w in words)):
                return True
            if any(names_in(t, inner) for t in words + live) or any(
                    t != cmd and _names_outside_data(t, pattern, inner, cd_names)
                    for t in (words if runs else []) + live):
                return True
        # bash -c 'cd .ergon/tasks && ...', a heredoc fed to sh, or one whose $(...) runs a command
        if dirs and any(t != cmd and _names_outside_data(t, pattern, dirs, cd_names)
                        for t in (words if runs else []) + live):
            return True
        k = next((i for i, w in enumerate(words) if _program(w) in ("cd", "pushd")), None)
        if k is None or not dirs:
            continue
        target = next((w for w in words[k + 1:] if not w.startswith("-")), None)
        target = os.path.expanduser(target or "~")
        dirs |= {os.path.normpath(os.path.join(d, target)) for d in dirs}
        if len(dirs) > MAX_CWDS:
            return True
    return False


# git subcommands that change a repository, its refs or a worktree (state_git_reason).
STATE_GIT_WRITES = {"add", "commit", "checkout", "switch", "reset", "restore", "merge", "rebase", "cherry-pick",
                    "revert", "stash", "apply", "am", "pull", "push", "fetch", "branch", "tag", "worktree", "clean",
                    "update-ref", "commit-tree", "notes", "gc", "prune", "rm", "mv", "symbolic-ref", "replace",
                    "filter-branch", "filter-repo", "read-tree", "update-index", "write-tree", "mktree"}


def state_git_reason(cmd, cwd=None):
    """In shared mode, why a shell command must not run because it is a git write in the state
    worktree (run there, pointed at it with -C, --git-dir or --work-tree, or after a `cd` into
    it), names the state branch, or adds, moves or removes the state worktree. Only ergon commits
    on the state branch, and only a human publishes it. None without [shared]."""
    if not _config.SHARED:
        return None
    state, branch = _config.STATE.resolve(), _config.SHARED["branch"]
    why = (f"{_config.STATE.relative_to(_config.HOME)}/ is the shared state worktree (branch {branch}): only "
           "ergon commits there, and only a human publishes it. Use `ergon new` / `ergon set` (Edit for a "
           "task's body), and ask the user to sync")
    names_branch = re.compile(rf"(?:^|[:/+^]){re.escape(branch)}(?:$|[:~^@])")

    def inside(p):
        try:
            p.resolve().relative_to(state)
            return True
        except (ValueError, OSError):
            return False

    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        rel = re.escape(_config.STATE.relative_to(_config.HOME).as_posix())
        hit = re.search(rf"(?:^|[\s/\"'=]){rel}(?:/|\b)", cmd) or names_branch.search(cmd)
        return why if hit and GIT_WRITE.search(cmd) else None
    here = Path(cwd or _config.HOME)
    for words, docs in cmds:
        if any(CODE_RUNNER.fullmatch(_program(w)) for w in words):  # bash -c "...", a heredoc fed to sh
            if any(t != cmd and state_git_reason(t, str(here)) for t in words + [d for d, _ in docs]):
                return why
        k = next((i for i, w in enumerate(words) if _program(w) in ("git", "cd", "pushd")), None)
        if k is None:
            continue
        if _program(words[k]) in ("cd", "pushd"):
            target = next((w for w in words[k + 1:] if not w.startswith("-")), None)
            here = here / os.path.expanduser(target) if target else _config.HOME
            continue
        aimed = any(inside(here / os.path.expanduser(w.partition("=")[2])) for w in words[:k]
                    if w.startswith(("GIT_DIR=", "GIT_WORK_TREE=")))
        d, i = here, k + 1
        while i < len(words) and words[i].startswith("-"):
            w = words[i]
            if w == "-C" and i + 1 < len(words):
                d, i = d / os.path.expanduser(words[i + 1]), i + 2
                continue
            name, eq, val = w.partition("=")
            if name in ("--git-dir", "--work-tree"):
                if not eq and i + 1 < len(words):
                    val, i = words[i + 1], i + 1
                aimed = aimed or inside(d / os.path.expanduser(val))
            elif w in ("-c", "--namespace", "--exec-path", "--super-prefix", "--config-env") and i + 1 < len(words):
                i += 1
            i += 1
        if i >= len(words) or words[i] not in STATE_GIT_WRITES:
            continue
        verb, rest = words[i], words[i + 1:]
        if inside(d) or aimed or any(names_branch.search(w) for w in rest):
            return why
        if verb == "worktree" and any(inside(d / os.path.expanduser(w)) for w in rest if not w.startswith("-")):
            return why
    return None


# ---------- refs/ergon/* and the shared-mode marker (T-485) ----------
# refs/ergon/trunk is the trunk the approvers file and the fetched [shared] are read from, and
# <git dir>/ergon/shared.json is what keeps a clone in shared mode when that ref or <state>/.git is
# gone (config.shared_marker). Both are refused to agents in every mode, not only while [shared] is
# on: deleting the ref or the marker is how a clone would drop to unsigned local mode. A speed bump
# like the rest of the guard.
ERGON_REF_MSG = ("refs/ergon/ holds what ergon fetched from the shared remote (the trunk the approvers "
                 "file is read from, the state branch as last fetched); only ergon writes it")
ERGON_FILES_MSG = ("this command may write refs/ergon/ or ergon/shared.json in a git directory: they hold what "
                   "ergon fetched from the shared remote and the marker that keeps this clone in shared mode, "
                   "so only ergon writes them; ask the user")
# A file under a git directory's refs/ergon/ or ergon/ (the marker), as a shell word or a tool's path.
ERGON_GIT_FILE = re.compile(r"(?:^|/)\.git/(?:.*/)?(?:refs/ergon|ergon)(?:/|$)")
# git verbs that take a ref name as written, so `ergon/...` there is <git dir>/ergon/..., the marker's folder.
RAW_REF_VERBS = {"update-ref", "symbolic-ref"}


def ergon_ref_reason(cmd, cwd=None):
    """Why a shell command must not run because a git write in it names refs/ergon/ (or, for
    update-ref / symbolic-ref, a bare ergon/ name), reads the refs it changes from input the guard
    can't see (`update-ref --stdin`), or it is a shell write naming a file under a git directory's
    refs/ergon/ or ergon/; or None. Strings run as code and git aliases are checked too."""
    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        if re.search(r"refs/ergon|update-ref|symbolic-ref", cmd) and GIT_WRITE.search(cmd):
            return ERGON_REF_MSG
        return None
    for words, docs in cmds:
        if any(CODE_RUNNER.fullmatch(_program(w)) for w in words):  # bash -c "...", a heredoc fed to sh
            if any(t != cmd and ergon_ref_reason(t, cwd) for t in words + [d for d, _ in docs]):
                return ERGON_REF_MSG
        for _, sub, rest in _git_calls(_without_messages(words)):  # a commit message is text
            if sub not in STATE_GIT_WRITES:
                continue
            if any("refs/ergon" in w for w in rest):
                return ERGON_REF_MSG
            if sub in RAW_REF_VERBS and any(w.startswith("ergon/") or "--stdin" == w for w in rest):
                return ERGON_REF_MSG
        for t in git_commands(words):  # an alias's expansion (`git -c alias.x='update-ref -d ...' x`)
            if t != cmd and ergon_ref_reason(t, cwd):
                return ERGON_REF_MSG
    hit = SHELL_WRITE.search(cmd) or TAR_WRITE.search(cmd)
    if hit and names_outside_data(cmd, ERGON_GIT_FILE, cwd or str(_config.HOME)):
        return ERGON_FILES_MSG
    return None


def is_flat_epic(path):
    """Is path an epic file written flat in the state's epics/ (`ergon tidy` would move it into a
    folder as EPIC.md), so the guard's status and approved: rules cover it too?"""
    try:
        p = Path(path).resolve()
        return p.suffix == ".md" and p.parent == _config.EPICS.resolve()
    except (OSError, ValueError):
        return False


# ---------- read-only guard (`hook guard --read-only`, the breakdown and diagnose agents') ----------
# The breakdown and diagnose agents are read-only by their dontAsk allowlists and by dispatch's `git status` check
# after the run. This is a third layer, so it is an allowlist too, not a list of known writes:
# the tools that only read, and shell commands made only of programs that only read (git and
# ergon only with their read verbs), with no redirect to a file, no heredoc, no variable
# assignment and nothing it can't split. Anything else is refused, including text it can't parse.

READ_ONLY_TOOLS = {"Read", "Grep", "Glob", "LS", "TodoWrite"}
# Programs that only read files and print. Not sed/awk/xargs/env/tee/tree/uniq-with-output and the
# like: each can write a file or run another program. sort and find are checked for the options that do.
READ_ONLY_PROGRAMS = {"ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "pwd", "echo",
                      "printf", "true", "false", "test", "[", "cd", "basename", "dirname", "realpath", "cut",
                      "tr", "nl", "sort", "uniq", "diff", "cmp", "comm", "stat", "du", "which", "git", "ergon"}
READ_ONLY_GIT = {"log", "show", "diff", "grep", "ls-files", "ls-tree", "blame", "status", "rev-parse", "rev-list",
                 "cat-file", "shortlog", "describe", "merge-base", "name-rev", "show-ref", "for-each-ref",
                 "diff-tree", "diff-index", "diff-files", "whatchanged", "count-objects", "branch", "worktree"}
GIT_LIST_BRANCH = {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--show-current", "-l", "--list",
                   "--no-color", "--color"}
READ_ONLY_ERGON = {"board", "show", "next", "review", "rules", "guide", "check", "audit", "stats", "related"}
FIND_WRITES = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
# NAME=value, or with a subscript, NAME[subscript]=value, which bash and zsh read as an assignment too (T-271).
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[.*\])?\+?=", re.S)
SUBSCRIPT_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\[.*\]\+?=", re.S)
# Redirects that write nowhere: to /dev/null, or from one descriptor to another (2>&1, >&2, >&-).
HARMLESS_REDIRECT = re.compile(r"(?:[0-9]*|&)>>?\|?[ \t]*/dev/null(?![^\s;&|()<>])|[0-9]*>&(?:[0-9]+|-)(?![^\s;&|()<>])")
READ_ONLY_MSG = ("this agent is read-only: {what}. Read files with Read, Grep and Glob, and run only "
                 "read-only commands (git log/show/diff/grep/ls-files/blame/status, ergon show/next/board/check, "
                 "ls, cat, head, tail, wc, grep), one program at a time, with no redirect to a file")


def _code_text(cmd):
    """cmd with its quoted literals blanked out, so what's left is what the shell reads as operators:
    '...' and $'...' always, "..." unless it holds a $(...) or `...` (that's code, so it stays), and
    a comment (a # starting a word, as shell_commands reads it) up to its newline: a quote in a
    comment opens nothing, so it can't hide a redirect after it. None if a quote doesn't close."""
    out, i, n = [], 0, len(cmd)
    inword = False  # as shell_commands tracks it: an escaped space or a quote is inside a word
    while i < n:
        c = cmd[i]
        if c == "#" and not inword:
            j = cmd.find("\n", i)
            out.append(" ")
            i = n if j < 0 else j
            continue
        inword = c not in " \t\n;&|()<>"
        if c == "\\":
            out.append("  ")
            i += 2
        elif c == "'" or cmd.startswith("$'", i):
            j = i + (2 if c == "$" else 1)
            while j < n and cmd[j] != "'":
                j += 2 if c == "$" and cmd[j] == "\\" else 1
            if j >= n:
                return None
            out.append(" ")
            i = j + 1
        elif c == '"':
            j = i + 1
            while j < n and cmd[j] != '"':
                j += 2 if cmd[j] == "\\" else 1
            if j >= n:
                return None
            span = cmd[i:j + 1]
            out.append(span if re.search(r"\$\(|`", span) else " ")
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _long_opt(word, *names):
    """Whether word is one of the long options names, or an abbreviation of one getopt or git would take."""
    name = word.partition("=")[0]
    return len(name) > 3 and name.startswith("--") and any(n.startswith(name) for n in names)


def _read_only_git(words):
    """Why a git call (words[0] is git) isn't a read, or None."""
    i = 1
    while i < len(words) and words[i].startswith("-"):
        w = words[i]
        if w.startswith(("-c", "--config-env", "--exec-path")):
            return f"`git {w}` sets config or the programs git runs"
        if w in ("-C", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(words):
            i += 1
        i += 1
    if i >= len(words):
        return None  # bare `git` prints its usage
    sub, rest = words[i], words[i + 1:]
    if sub not in READ_ONLY_GIT:
        return f"`git {sub}` isn't one of the read-only git commands"
    if any(_long_opt(a, "--output", "--open-files-in-pager") for a in rest):
        return f"`git {sub} --output` writes a file and `--open-files-in-pager` runs a program"
    if sub == "grep" and any(re.match(r"-[^-]*O", a) for a in rest):
        return "`git grep -O` runs a program"
    if sub == "branch":
        listing = any(a in ("-l", "--list") for a in rest)
        if any(a not in GIT_LIST_BRANCH for a in rest if a.startswith("-")) or (
                not listing and any(not a.startswith("-") for a in rest)):
            return "`git branch` only lists here (-a, -r, -v, --list, --show-current)"
    if sub == "worktree" and rest[:1] != ["list"]:
        return "`git worktree` only lists here (`git worktree list`)"
    return None


def _read_only_words(words):
    """Why one simple command (its words) isn't a read, or None."""
    prog = words[0]
    if ASSIGNMENT.match(prog):
        return f"no variable assignments (`{prog}`): one can point git or a program at code to run"
    if prog not in READ_ONLY_PROGRAMS:
        return f"`{prog}` isn't one of the read-only programs"
    rest = words[1:]
    if prog == "git":
        return _read_only_git(words)
    if prog == "ergon":
        verb = next((a for a in rest if not a.startswith("-")), "board")
        if verb not in READ_ONLY_ERGON:
            return f"`ergon {verb}` isn't one of ergon's read commands"
        if verb == "review" and any(re.match(r"-[^-]*i", a) or _long_opt(a, "--interactive") for a in rest):
            return "`ergon review -i` is a human's"
    if prog == "find" and any(a in FIND_WRITES for a in rest):
        return "`find -exec/-ok/-delete/-fprint/-fls` runs a program or writes a file"
    if prog == "rg" and any(a == "--pre" or a.startswith("--pre=") for a in rest):
        return "`rg --pre` runs a program"
    if prog == "sort" and any(re.match(r"-[^-]*o", a) or (a.startswith("--") and a.startswith(("--o", "--co")))
                              for a in rest):
        return "`sort -o` writes a file and `--compress-program` runs one"
    if prog == "uniq" and len([a for a in rest if not a.startswith("-")]) > 1:
        return "`uniq IN OUT` writes OUT"
    return None


def read_only_reason(tool, inp):
    """Why a call by the read-only (breakdown) agent must not run, or None. Refuses every tool but
    READ_ONLY_TOOLS and Bash, and Bash unless each command it runs passes _read_only_words."""
    if tool != "Bash":
        return None if tool in READ_ONLY_TOOLS else READ_ONLY_MSG.format(what=f"{tool} isn't a read-only tool")
    cmd = inp.get("command", "")
    code = _code_text(cmd)
    if code is None:
        return READ_ONLY_MSG.format(what="a quote doesn't close")
    if ">" in HARMLESS_REDIRECT.sub(" ", code):
        return READ_ONLY_MSG.format(what="no redirect to a file (only to /dev/null or another descriptor)")
    if re.search(r"(?<!<)<<(?!<)", code):
        return READ_ONLY_MSG.format(what="no heredocs")
    try:
        cmds = shell_commands(cmd)[0]
    except (ValueError, RecursionError):
        return READ_ONLY_MSG.format(what="a command it can't split into words")
    if not cmds:
        return None
    for words, _ in cmds:
        why = _read_only_words(words)
        if why:
            return READ_ONLY_MSG.format(what=why)
    return None


AGENT_ENV_MSG = "don't change CLAUDECODE / AI_AGENT: they're how ergon knows an agent is running"
# Dropping CLAUDECODE / AI_AGENT by name, anywhere in the raw text (quoted too): unset, env -u, an
# assignment, and un-exporting it (T-528): bash's `export -n`, the `+x` of declare / typeset / local.
AGENT_VAR_DROP = re.compile(r"\bunset\b[^;&|]*\b(CLAUDECODE|AI_AGENT)\b|\benv\b[^;&|]*-u\s*(CLAUDECODE|AI_AGENT)|"
                            r"\b(CLAUDECODE|AI_AGENT)=|\b(?:export|declare|typeset|local)\b[^;&|]*"
                            r"\s(?:-[A-Za-z]*n|\+[A-Za-z]*x)[^;&|]*\b(?:CLAUDECODE|AI_AGENT)\b")
# _clears_env for text the guard can't split into words: env with -i, - or --ignore-e..., exec -c.
ENV_CLEAR_TEXT = re.compile(r"\benv\b[^;&|]*\s(?:-[0v]*i\S*|-|--ignore-e\S*)(?=[\s;&|]|$)|\bexec\b[^;&|]*\s-[a-z]*c")
# env's short options that take a value (GNU's and BSD's: -u NAME, -C DIR, -S STRING, -a ARG0, -P PATH,
# -L / -U USER), and its long ones (GNU's, which also takes any unambiguous abbreviation).
ENV_OPT_ARGS = set("uCSaPLU")
ENV_LONG_ARGS = ("unset", "chdir", "split-string", "argv0")


def _env_clears(args):
    """Whether env, given args (the words after it), runs its program with the environment cleared:
    -i (alone or in a cluster: -vi, -iu NAME), a lone `-`, --ignore-environment or an abbreviation of
    it, among the options ahead of the first NAME=value or program word; -S's string is read as more
    of them (`env -S '-i sh'`)."""
    k = 0
    while k < len(args):
        a = args[k]
        if a == "-":
            return True
        if a == "--" or not a.startswith("-"):
            return False
        k += 1
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            if len(name) > len("ignore-") and "ignore-environment".startswith(name):
                return True
            opt = next((o for o in ENV_LONG_ARGS if name and o.startswith(name)), None)
            if opt and not eq and k < len(args):
                val, k = args[k], k + 1
            if opt == "split-string" and _env_clears(val.split()):
                return True
            continue
        for j, c in enumerate(a[1:], 1):
            if c == "i":
                return True
            if c in ENV_OPT_ARGS:  # its value: the rest of the word, else the next word
                val = a[j + 1:]
                if not val and k < len(args):
                    val, k = args[k], k + 1
                if c == "S" and _env_clears(val.split()):
                    return True
                break
    return False


def _exec_clears(args):
    """Whether the shell's exec (bash, zsh), given args, runs its command with the environment cleared
    (-c, alone or in a cluster: -cl, -lc, after -a NAME)."""
    k = 0
    while k < len(args):
        a = args[k]
        if a in ("-", "--") or not a.startswith("-"):
            return False
        k += 1
        for j, c in enumerate(a[1:], 1):
            if c == "c":
                return True
            if c == "a":  # -a NAME: the rest of the word, else the next word
                k += not a[j + 1:]
                break
    return False


def _clears_env(words):
    """Whether a simple command runs something with the whole environment cleared, CLAUDECODE and
    AI_AGENT with it: an `env` word whose options clear it (_env_clears), or the shell's exec given -c
    (_exec_clears). Every `env` word counts, not only the program: `sudo env -i`, `xargs env -i`,
    `timeout 5 env -i`, `find . -exec env -i ...` (and so `echo env -i` is refused too). `exec` counts
    only ahead of the program (_command_head: `exec -c`, `command exec -c`), where it's the builtin:
    `kubectl exec -c NAME` picks a container."""
    head = _command_head(words)
    return any((_program(w) == "env" and _env_clears(words[k + 1:]))
               or (k < head and w == "exec" and _exec_clears(words[k + 1:])) for k, w in enumerate(words))


def agent_env_reason(cmd):
    """Why a shell command drops CLAUDECODE / AI_AGENT from what it runs, or None. ergon's agent-shell
    refusals rest on them alone (in_agent_shell): un-parking a limited task, running a task again that
    its diagnosis suggests closing, changing an inherited
    approval's category / touches, a re-plan off a task branch, an agent's feature without options.
    By name anywhere in the text (AGENT_VAR_DROP: unset, env -u, NAME=, export -n, declare +x), and by
    clearing the whole environment (_clears_env: env -i, env -, env --ignore-environment, exec -c)
    wherever a command does it, whatever it runs (T-528): `env -i make` may reach ergon as surely as
    `env -i ergon`. A string or heredoc a code runner runs, and what a pipe feeds one (_piped_stdin),
    is read as commands; an `env -i` that is data (a grep pattern, a commit message) passes. Text the
    guard can't split is read as text (ENV_CLEAR_TEXT).
    Out of reach, as T-243 / T-275 judged deliberate: a name built from quotes or a variable
    (`unset CLAUDE"CODE"`, `unset $V`), an option that's an expansion (`env $O`), a login shell
    (`sudo -i`, `ssh localhost`), an interpreter clearing it itself (`python3 -c` with os.execve)."""
    if AGENT_VAR_DROP.search(cmd):
        return AGENT_ENV_MSG
    top, levels = [], []
    try:
        cmds = shell_commands(cmd, top=top, levels=levels)[0]
    except (ValueError, RecursionError):
        return AGENT_ENV_MSG if ENV_CLEAR_TEXT.search(cmd) else None
    for words, docs in _piped_stdin(cmds, top, levels):
        if _clears_env(words):
            return AGENT_ENV_MSG
        if any(CODE_RUNNER.fullmatch(_program(w)) for w in words):
            if any(t != cmd and agent_env_reason(t) for t in words + [d for d, _ in docs]):
                return AGENT_ENV_MSG
    return None


# T-569: a recursive in-place edit (`find . -exec sed -i … {} +`, `grep -rl x . | xargs sed -i …`) reaches every
# task file when its walk starts at the state folder or a folder above it, yet names neither (TASK_DIR_IN_CMD and
# STATE_DIR_IN_CMD catch `find tasks …`, not `find . …`). bulk_edit_reason refuses one; a plain write to `.`
# (`cp x .`), a recursive read (`grep -rn foo .`) and a walk into another folder (`find src -exec sed -i`) pass.
# A cheap gate: no bulk edit without one, nor a walk feeding an editor ($(...), `...`, a loop, T-582).
BULK_EDIT_HINT = re.compile(r"-exec|-ok|\bxargs\b|\bparallel\b|\$\(|`|\b(?:while|until|for|select)\b")
FIND_PROGS = {"find", "gfind"}
GREP_PROGS = {"grep", "egrep", "fgrep", "ggrep", "rg"}  # rg walks always, a grep with -r / -R / -d recurse
_FIND_OPTS = re.compile(r"-[HLPEXdsx]+|-O\d*")  # find's options ahead of its paths (and -D x, BSD's -f path)
_GREP_RECURSE = re.compile(r"-[a-zA-Z]*[rR]|--(?:dereference-)?recursive$|--directories=recurse$|recurse$")
# The short options of grep and rg that take a value (the next word, or the rest of the word: `-m1`), and the
# long ones that take the next word unless joined by `=`. One missing here reads its value as a path.
_SEARCH_SHORT_VALUES = {"grep": "efmABCdD", "rg": "efmABCgtTjMrEd"}
_SEARCH_LONG_VALUES = {"--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context",
                       "--include", "--exclude", "--exclude-from", "--exclude-dir", "--directories", "--devices",
                       "--label", "--binary-files", "--glob", "--iglob", "--type", "--type-not", "--max-depth",
                       "--threads", "--replace", "--encoding"}
_SED_IN_PLACE = re.compile(r"-[^-efil\s]*i|--in-place(?:=|$)")  # -i, -Ei, -i.bak, --in-place; not -e/-f/-l's value
_PERL_IN_PLACE = re.compile(r"-[acdlnpsStTuUvwWXy0-9]*i")  # -i after other switches (-pi), as SHELL_WRITE reads it


def _edits_in_place(words):
    """Whether a simple command edits the files it's given in place: sed -i / --in-place, perl or ruby -i,
    awk -i inplace, or a shell or interpreter whose code holds one (`sh -c 'sed -i … "$1"' _ {}`)."""
    prog, args = _writer(words)
    if re.fullmatch(r"g?sed", prog):
        return any(_SED_IN_PLACE.match(a) for a in args)
    if re.fullmatch(r"(?:perl|ruby)[0-9.]*", prog) and any(_PERL_IN_PLACE.match(a) for a in args):
        return True
    if re.fullmatch(r"[gmn]?awk", prog) and any(a.endswith("inplace") for a in args):
        return True
    if not CODE_RUNNER.fullmatch(prog):
        return False
    for text in args:
        try:
            found = shell_commands(text)[0]
        except (ValueError, RecursionError):
            continue
        # Invariant: each level reads text shorter than the one before (a word of it), so this ends.
        if any(inner != [text] and _edits_in_place(inner) for inner, _ in found):
            return True
    return False


def _bulk_edits(words):
    """Whether a simple command hands files another program finds to an in-place editor: find's -exec,
    -execdir, -ok or -okdir, or xargs or parallel (whatever their own options, any word may start the editor)."""
    prog, args = _writer(words)
    if prog in FIND_PROGS:
        return any(_edits_in_place(args[k + 1:]) for k, a in enumerate(args)
                   if a in ("-exec", "-execdir", "-ok", "-okdir"))
    return prog in ("xargs", "parallel") and any(_edits_in_place(args[k:]) for k in range(len(args)))


def _walk_starts(words):
    """The paths a command walks a folder tree from: find's paths ahead of its expression, a recursive grep's
    or rg's paths past its pattern; "." (where it runs) when it names none, as GNU find and grep -r walk.
    [] for a command that walks nothing. A glob stays a glob (_holds_state matches it)."""
    prog, args = _writer(words)
    if prog in FIND_PROGS:
        starts, i = [], 0
        while i < len(args) and (_FIND_OPTS.fullmatch(args[i]) or args[i] in ("-D", "-f")):
            if args[i] in ("-D", "-f"):  # -D takes a value; BSD's -f takes a path to walk
                starts += args[i + 1:i + 2] if args[i] == "-f" else []
                i += 1
            i += 1
        while i < len(args) and not args[i].startswith("-") and args[i] not in ("(", "!", ")", ","):
            starts.append(args[i])
            i += 1
        return starts or ["."]
    grep = "rg" if prog == "rg" else "grep"
    if prog not in GREP_PROGS or not (grep == "rg" or any(_GREP_RECURSE.match(a) for a in args)):
        return []
    ops, given, skip = [], False, False  # given: the pattern came from -e / -f (or rg --files has none)
    for k, a in enumerate(args):
        if skip:
            skip = False
        elif a == "--":
            ops += args[k + 1:]
            break
        elif a.startswith("--"):
            skip = "=" not in a and a in _SEARCH_LONG_VALUES
            given = given or a.split("=")[0] in ("--regexp", "--file", "--files")
        elif a.startswith("-") and a != "-":
            at = next((j for j, c in enumerate(a[1:]) if c in _SEARCH_SHORT_VALUES[grep]), None)
            skip = at == len(a) - 2  # the value is the next word unless joined (-m1, -efoo)
            given = given or (at is not None and a[1 + at] in "ef")
        else:
            ops.append(a)
    paths = ops if given else ops[1:]
    return paths or ["."]


def _holds_state(path):
    """Whether a walk from path (absolute; a glob counts for every folder it matches) reaches the state folder:
    path is it or a folder above it. Read as written and with symlinks resolved, as the hook's cwd may be either."""
    for p in {os.path.normpath(path), os.path.realpath(path)}:
        for s in {os.path.normpath(str(_config.STATE)), os.path.realpath(_config.STATE)}:
            if any(fnmatch.fnmatchcase(a, p) for a in [s, *map(str, Path(s).parents)]):
                return True
    return False


LOOP_WORDS = {"while", "until", "for", "select"}


def _editing_loops(cmds, top, levels):
    """(the indices into cmds of the loops whose body edits in place (_edits_in_place), the indices of the
    commands a pipe feeds one from), T-582: `grep -rl x . | sort | while read f; do sed -i … "$f"; done` hands
    the walk's files to sed as `| xargs sed -i` does. A pipeline is followed back from the loop over `|`, a
    { ...; } or loop block counting as one member; a (...) group piped in is the commands between the entry
    ahead and the loop. T-585: the loop's closing entry counts as a loop too (its here-string's $(...),
    `done <<< "$(grep -rl x .)"`, is among its words), and a process substitution on it (`done < <(grep -rl
    x .)`) counts as piped in. The loop's condition and other commands run ahead of it with `;` or `&&` are no
    feed (`grep -rn foo .; cat list | while …` passes)."""
    at = {id(words): j for j, (words, _) in enumerate(cmds)}
    loops, piped = set(), set()
    for lvl, found in [(top, cmds), *levels]:
        if not lvl:
            continue
        idx = [at[id(words)] for words, _, _ in lvl]
        first = [at[id(found[0][0])]] + [j + 1 for j in idx]  # where each entry's own substitutions start
        opened = _shell_blocks(lvl)
        opener = {b[2]: b[1] for mine in opened for b in mine if b[2] is not None}
        for i, mine in enumerate(opened):
            for _, _, closed, word in mine:
                end = len(lvl) - 1 if closed is None else closed
                if word not in LOOP_WORDS or not any(_edits_in_place(w[_command_head(w):])
                                                     for w, _, _ in lvl[i:end + 1]):
                    continue
                loops.add(idx[i])
                if closed is not None:
                    # T-585: the loop's end entry (`done`) carries its redirects: a here-string's $(...) is
                    # among its words (`done <<< "$(grep -rl x .)"`), so it counts as a loop entry, and a
                    # process substitution (`done < <(grep -rl x .)`) is the (...) right after it, with no
                    # operator between (after == "("). Its commands are the outermost level starting
                    # there (a nested $(...) in it starts there too, shorter). The split text drops `<` and
                    # `>`, so `done > >(…)` counts too: an over-read, as this rule prefers.
                    loops.add(idx[end])
                    if lvl[end][2] == "(":
                        s = idx[end] + 1
                        piped.update(range(s, s + max((len(f) for _, f in levels if f and at[id(f[0][0])] == s),
                                                      default=0)))
                p = i
                while p > 0 and lvl[p][1] == "|" and lvl[p - 1][2] == "|":
                    p = opener.get(p - 1, p - 1)
                if lvl[i][1] == "|":
                    piped.update(range(first[p], idx[i]))
    return loops, piped


def _bulk_walks(cmd, dirs):
    """(whether cmd holds a bulk in-place edit (_bulk_edits), the absolute paths its walks start at, the
    absolute paths of the walks that feed an in-place editor themselves), for cmd run from any of dirs. A
    walk feeds an editor (T-582) when it runs in a $(...) or `...` among the editor's words (`sed -i x
    $(grep -rl y .)`) or a loop's (`for f in $(grep -rl y .); do sed -i …`), or a pipe feeds an editing
    loop from it (_editing_loops); those count without a bulk edit, the others only with one. A `cd` or
    `pushd` may fail, so a later command runs from every directory the shell may be in (as
    names_outside_data reads it); a string or heredoc a code runner runs, or a pipe feeds one
    (_piped_stdin), is read the same way."""
    top, levels = [], []
    try:
        cmds = shell_commands(cmd, top=top, levels=levels)[0]
    except (ValueError, RecursionError):
        return False, [], []
    dirs, edits, starts, fed = set(dirs), False, [], []
    loops, piped = _editing_loops(cmds, top, levels)
    # Invariant: _piped_stdin keeps cmds' order, so k indexes cmds as _editing_loops' indices do.
    for k, (words, docs) in enumerate(_piped_stdin(cmds, top, levels)):
        edits = edits or _bulk_edits(words)
        head = _command_head(words)  # past `{`, `do`, `then`: `{ grep -rl x .; } | while …`
        walks = [os.path.join(d, os.path.expanduser(s)) for s in _walk_starts(words[head:]) for d in dirs]
        starts += walks
        fed += walks if k in piped else []
        if k in loops or _edits_in_place(words[head:]):
            for a in words[head + 1:]:
                # Invariant: a word of cmd is shorter than cmd, so this ends.
                if a != cmd and ("$(" in a or "`" in a):
                    fed += _bulk_walks(a, dirs)[1]
        if any(CODE_RUNNER.fullmatch(_program(w)) for w in words):
            for text in words + [doc for doc, _ in docs]:
                # One word is no command a runner gets: the `find` of `find src -exec sh -c …` walks src, not "."
                if text != cmd and re.search(r"\s", text.strip()):
                    e, s, f = _bulk_walks(text, dirs)
                    edits, starts, fed = edits or e, starts + s, fed + f
        k = next((i for i, w in enumerate(words) if _program(w) in ("cd", "pushd")), None)
        if k is not None:
            target = os.path.expanduser(next((w for w in words[k + 1:] if not w.startswith("-")), "~"))
            more = dirs | {os.path.normpath(os.path.join(d, target)) for d in dirs}
            if len(more) > MAX_CWDS:
                starts.append("/")  # too many to follow: count it as a walk from anywhere
            else:
                dirs = more
    return edits, starts, fed


def bulk_edit_reason(cmd, cwd):
    """Why a shell command run in cwd must not run because it is a recursive in-place edit whose walk starts at
    the state folder or a folder above it (T-569), or None. Both halves are read across the whole text, as the
    rule above it reads a writer and a path: a bulk edit anywhere (find -exec / xargs / parallel into sed -i,
    perl -i, ruby -i or awk -i inplace) and a walk from there anywhere (find, grep -r, rg). It over-reads rather
    than under: `find . -name '*.py' -exec sed -i …` from the project root is refused, though its filter can't
    match a task file, and so is `cd src && find . -exec sed -i …` there (a `cd` may fail, _bulk_walks).
    A walk that feeds an editor itself (T-582: `sed -i x $(grep -rl y .)`, `grep -rl y . | while read f; do
    sed -i x "$f"; done`, `… done < <(grep -rl y .)`, T-585) is refused alone, with no bulk edit; a walk
    beside an editor it doesn't feed (`grep -rn foo . && sed -i x src/x.py`) passes. Known misses: a walk the shell starts elsewhere
    (`env -C / find . …`, `git ls-files`, `**` globs), a path in a variable (`f=$(grep -rl y .); sed -i x
    $f`), a loop fed another way (a pipe into a (...) group, a redirect from a FIFO or file the walk wrote),
    and grep's or rg's default walk of "." behind a value option _SEARCH_*_VALUES lacks. Text it can't split passes:
    the shell can't run it either (an open quote, an unclosed paren, a NUL).
    Invariant: it never raises, so the rules after it in guard_reason still run (a crash fails open in a
    human's session): a NUL would make realpath and expanduser raise, and text nested past Python's stack
    raises RecursionError, so both pass here as text it can't split."""
    if "\0" in cmd or not BULK_EDIT_HINT.search(cmd):
        return None
    try:
        edits, starts, fed = _bulk_walks(cmd, {os.path.normpath(cwd)})
        if not ((edits and any(_holds_state(p) for p in starts)) or any(_holds_state(p) for p in fed)):
            return None
    except RecursionError:
        return None
    return (f"don't write task files from the shell: this command edits files in place (sed -i, perl -i) across a "
            f"folder tree that holds the state folder ({_config.STATE.relative_to(_config.HOME)}/), so it can reach "
            f"every task file. Start the walk in the folders you mean (`find src … -exec sed -i …`, "
            f"`grep -rl x src | xargs sed -i …`); use `ergon new` / `ergon set` for state, Edit for a task's body")


def guard_reason(tool, inp, worker=False, cwd=None, read_only=False):
    """Why this tool call must not run, or None. cwd: where a Bash command runs (the event's).
    read_only: the breakdown agent's guard, which refuses anything that may write (read_only_reason)
    on top of every rule below."""
    if read_only:
        why = read_only_reason(tool, inp)
        if why or tool != "Bash":  # its hook sees every tool; the rules below are for Bash, Edit and Write
            return why
    if worker:
        why = shared_companion_reason(tool, inp)
        if why:
            return why
        if tool in RULE_EDITS:
            why = outside_worktree_reason(inp, cwd)
            if why:
                return why
    if tool == "Bash":
        cmd = inp.get("command", "")
        why = state_git_reason(cmd, cwd) or ergon_ref_reason(cmd, cwd)
        if why:
            return why
        if human_cmd(cmd):
            return HUMAN_MSG
        why = git_config_reason(cmd)
        if why:
            return why
        why = git_env_reason(cmd)
        if why:
            return why
        why = remote_url_reason(cmd, cwd=cwd)
        if why:
            return why
        why = config_source_reason(cmd, cwd or str(_config.HOME))
        if why:
            return why
        why = agent_env_reason(cmd)
        if why:
            return why
        if SHELL_WRITE.search(cmd) and names_outside_data(cmd, re.compile(re.escape(_config.POLICIES.name))):
            return POLICY_MSG
        hit = SHELL_WRITE.search(cmd) or TAR_WRITE.search(cmd)
        if hit and names_outside_data(cmd, _config.RUNS_IN_CMD, cwd or str(_config.HOME)):
            return (f"{RUNS_WRITER}; this command names runs/ and contains `{' '.join(hit.group(0).split())}`, "
                    "which counts as a possible write, so it's refused. To read them, use cat, jq, grep, "
                    "head/tail or the Read tool instead, e.g. `jq . <file under runs/>`")
        # items/, epics/ or approvals/ (T-918), or the state folder a bulk edit walks (`find .ergon/tasks -exec sed -i`), T-529
        if hit and (names_outside_data(cmd, _config.TASK_DIR_IN_CMD, cwd or str(_config.HOME))
                    or names_outside_data(cmd, _config.STATE_DIR_IN_CMD, cwd or str(_config.HOME), cd_names=False)):
            return (f"don't write task files from the shell: this command contains `{' '.join(hit.group(0).split())}` "
                    "and names items/, epics/ or approvals/; use `ergon new` / `ergon set` for state, Edit for a task's body")
        why = bulk_edit_reason(cmd, cwd or str(_config.HOME))
        if why:
            return why
        why = trunk_write_reason(cmd, cwd or str(_config.HOME))
        if why:
            return why
        return config_write_reason(cmd, cwd or str(_config.HOME))
    path = inp.get("file_path") or inp.get("notebook_path") or ""
    if is_policies(path):
        return POLICY_MSG
    if is_runs(path):
        return RUNS_MSG
    if tool != "Read" and is_approvals(path):
        return APPROVALS_MSG
    if tool != "Read" and ERGON_GIT_FILE.search(os.path.normpath(os.path.abspath(path)) if path else ""):
        return ERGON_FILES_MSG
    # Invariant: trunk_edit_reason is for edit tools only; a Read of a tracked file is no edit (T-480).
    why = None if tool == "Read" else trunk_edit_reason(path)
    if why:
        return why
    why = config_edit_reason(path, tool, inp)
    if why:
        return why
    if not (_config.TASK_FILE.search(path) or is_flat_epic(path)):
        return None
    p = Path(path)
    before, after = edit_result(path, tool, inp)
    fb, fa = frontmatter(before), frontmatter(after)
    if fb.get("approved", "") != fa.get("approved", ""):
        return "`approved:` is written by a human only (the one rule: `ergon guide`)"
    if fb.get(ORDER_KEY, "") != fa.get(ORDER_KEY, ""):
        return "`order:` is the start order a human sets with `ergon order`; an agent doesn't edit it"
    if (p.name == _config.EPIC_FILE or is_flat_epic(path)) and fb.get("breakdown", "") != fa.get("breakdown", ""):
        return ("an epic's `breakdown:` is dispatch's claim that it is being broken down: an agent's fake claim "
                "with a far-future deadline would keep the epic from ever being broken down, so only dispatch writes it")
    if _tasks.is_auto(fb):  # approved by inheritance for what it was filed as: no relabelling, no widening
        for key in ("category", "touches"):
            if fb.get(key, "") != fa.get(key, ""):
                return (f"`{key}:` of a task approved by inheritance (`approved: auto …`) is fixed: its approval "
                        f"holds only for what it was filed as. File a new task, or ask a human to change it")
    # touches: (it names the gate files the weakening check lets the task change) and tier: are
    # part of what a human approved: past proposed, an agent changing either is a re-plan (T-117).
    # Shared mode's digest un-approves such an edit; local mode has only this and dispatch's record
    # of the approved touches: (weakening.approved_touches).
    if not (p.name == _config.EPIC_FILE or is_flat_epic(path)) and before and fb.get("status", "") != "proposed":
        for key in ("touches", "tier", "effort"):
            if fm_value(fb, key) != fm_value(fa, key):
                return replan_reason(key, fb.get("status") or "approved")
        # T-649: the signed approval records the canonical category, which decides corrective reach
        if _tasks.category(fb) != _tasks.category(fa):
            return replan_reason("category", fb.get("status") or "approved")
    # The two fields that weaken a gate, as `set` refuses them: the digest catches them in shared
    # mode only, so in local mode this is what stops an edit to an approved task's gate (T-150).
    # A new file counts too: a brief that arrives with its own gate is a human's to write.
    if fb.get("verify", "") != fa.get("verify", ""):
        return ("`verify:` overrides the runtime gate (`verify: true` passes anything), so a human writes, "
                "changes or removes it by editing the task file")
    if _tasks.prove_off(fa) and not _tasks.prove_off(fb):
        return "`prove: no` skips the red-on-base proof, so a human writes it by editing the task file"
    # A harden task skips the red-on-base proof and its layer picks the gate its own proof runs, so
    # `set` refuses both whatever the value (T-149); the same edit by hand is refused here (T-153).
    for key in ("harden", "harden_layer"):
        if fb.get(key, "") != fa.get(key, ""):
            return (f"`{key}:` decides what a harden task must prove (and a harden task skips the red-on-base "
                    "proof), so a human writes, changes or removes it by editing the task file")
    # suppress_ok: names the files a task may add a suppression marker to (T-160): refused by `set`
    # whatever the value, and the same edit by hand here, a new file arriving with one included.
    if fm_value(fb, "suppress_ok") != fm_value(fa, "suppress_ok"):
        return ("`suppress_ok:` names the files the weakening check lets a task add a suppression marker to, "
                "so a human writes, changes or removes it by editing the task file")
    # follow_ups: delegates approval of a task's follow-ups to its signed approval (T-486): refused
    # by `set` whatever the value, and the same edit by hand here, a new file arriving with one included.
    if fm_value(fb, _tasks.FOLLOW_UPS_KEY) != fm_value(fa, _tasks.FOLLOW_UPS_KEY):
        return ("`follow_ups:` delegates approval of a task's follow-ups (by category) to its signed approval, "
                "so a human writes, changes or removes it by editing the task file")
    # intent: the classified relation approval by inheritance reads (T-642): only dispatch's
    # classifier writes it, so an agent can't state the relation that would widen what a mandate covers
    if fm_value(fb, _tasks.INTENT_KEY) != fm_value(fa, _tasks.INTENT_KEY):
        return ("`intent:` is the classified intent relation approval by inheritance reads; dispatch's "
                "classifier writes it, never an edit")
    # A new task or epic file starts proposed: in local mode an open epic with no stamp counts as
    # approved (nothing verifies one), so an agent's new EPIC.md can't be open.
    if fb.get("status", "") != fa.get("status", "") and not (not before and fa.get("status") == "proposed"):
        if fb.get("status") == "review":
            return "a task in review leaves it only by a human's `ergon accept` or `ergon reject`, run in their own terminal"
        if (p.name == _config.EPIC_FILE or is_flat_epic(path)) and (not before or "proposed" in (fb.get("status"), fa.get("status"))):
            return ("an epic leaves `proposed` only by a human's `ergon approve E-NNN` (it approves the brief); "
                    "agents file epics with `ergon new epic`, which writes proposed")
        return "change status with `ergon set ID status=…` (it enforces the allowed moves), not by editing the file"
    # E-006: the human's pick among a task's options. Adding, changing or removing it (the whole
    # section going counts) is a human's `ergon choose`, so an agent can't choose for them.
    if _tasks.chosen_lines(before) != _tasks.chosen_lines(after):
        return ("a `Chosen:` line under `## Options` is the human's choice: it is written by a human's "
                "`ergon choose` only (ask the user to run it in their own terminal)")
    why = notes_reason(before, after)
    if why:
        return why
    for key in ("asking", "answered"):
        if fb.get(key, "") != fa.get(key, ""):
            return f"`{key}:` is written by dispatch and a human's `ergon answer` only"
    if fb.get("limited", "") != fa.get("limited", ""):
        return ("`limited:` is written by dispatch only: it parks a task the usage limit stopped and resumes it "
                "after the reset")
    # T-887: in shared mode another clone holds the task's dependants until it has this code
    if fb.get(_tasks.LANDED_KEY, "") != fa.get(_tasks.LANDED_KEY, ""):
        return (f"`{_tasks.LANDED_KEY}:` records where a task's code landed, and only ergon's landing writes it "
                "(dispatch or `accept`)")
    if fb.get("accept", "").lower() in _tasks.YES and fa.get("accept", "").lower() not in _tasks.YES:
        return "only a human takes `accept:` off a task (it holds the task's landing for their review)"
    return None


# The authors ergon's own commands write Notes lines as (`- <date> <who>: <text>`), in one place:
# every `who` passed to worker.add_note / worker.put_status (its default `dispatch` included), the
# prefix of the f-string ones (`answer by <name>`, `set by <name>`), fill's `- fill:` line and
# sync's `- <date> sync:` line. TestNotesGuard.test_every_note_writer_is_reserved (tests/test_tasks.py)
# walks ergon/'s source for those writers and fails when one uses an author this list doesn't name.
NOTE_AUTHORS = ("dispatch", "worker", "question", "diagnose", "review", "approve", "accept", "fill", "sync",
                "answer by", "set by")
NOTE_AUTHOR_WORDS = tuple(tuple(a.split()) for a in NOTE_AUTHORS)
NOTES_MSG = ("{what}: `## Notes` lines are written by ergon's commands and by humans, and the next worker, "
             "reviewer and `ergon answer` read them back, so an agent may only add a note of its own, under "
             "its own name, as one new line `- <date> <name>: <text>` (e.g. `- 2026-12-03 audit: …`), never as "
             "one of ergon's authors ({authors}) and never by changing or removing a line already there")


def note_author_reserved(line):
    """The reserved author (NOTE_AUTHORS entry) a Notes line claims, or None. Any text in the line
    that ends in a colon is read as a possible author, since readers match `review: rejected by …`
    anywhere in a note (repro.review_retry) and `<date> answer by …:` after any first word
    (questions.asked): a reserved author's words anywhere in such a text count, case-insensitively
    and whatever the punctuation or markdown around them (`**Dispatch (opus)**:` claims dispatch).
    Any other character splits words, as a regex word boundary does for the readers (`task-review:`
    and `x.review:` claim review), but a word with `.<letter or digit>` right after it is a file
    name's stem and never `<author>:`, so `ergon/worker.py:344` claims nothing. It over-refuses a
    little (`- 2026-12-03 audit: the review: …`): the agent rewords it."""
    for piece in line.lower().split(":")[:-1]:
        words = [m.group(0) for m in re.finditer(r"[a-z0-9]+", piece)
                 if not re.match(r"\.[a-z0-9]", piece[m.end():])]
        for author, aw in zip(NOTE_AUTHORS, NOTE_AUTHOR_WORDS):
            if any(tuple(words[i:i + len(aw)]) == aw for i in range(len(words) - len(aw) + 1)):
                return author
    return None


def note_entries_of(text):
    """The Notes of a task or epic file as entries: each a tuple of its non-blank lines, a `- `
    bullet (as every Notes reader splits them) and the lines under it, the lines before the first
    bullet one entry of their own. The Notes are the text under every Notes heading of the body, up
    to the next # or ## heading, as tasks.without_notes finds them and every Notes reader does
    (shared.split_notes); text under another heading is brief, which the digest covers."""
    # The body only, as the digest reads it (T-516): a fence a frontmatter line opens is no fence.
    body = _shared.frontmatter_split((text or "").replace("\r\n", "\n").replace("\r", "\n"))[1]
    notes = _shared.split_notes(body)[1]
    out, cur = [], []
    for l in notes:
        l = l.rstrip()
        if not l.strip():
            continue
        if l.startswith("- ") and cur:
            out.append(tuple(cur))
            cur = []
        cur.append(l)
    return out + [tuple(cur)] if cur else out


def notes_reason(before, after):
    """Why an agent's edit of a task or epic file's Notes must not run, or None (T-477). Notes are
    outside every brief digest (T-071), so ergon's commands append to them after approval and the
    next worker, reviewer and `ergon answer` read them; an agent forging `- <date> dispatch: …` or
    `- <date> answer by <human>: …`, or rewriting a note already there, would pass as ergon or a
    human. Invariants: every entry before the edit is still there, unchanged and in order (a
    continuation line added under an existing note changes that note); every entry the edit adds
    claims no NOTE_AUTHORS author on any of its lines. A speed bump, like the rest of the guard: it
    only sees an agent's Edit/Write/MultiEdit here (shell writes to task files are refused
    elsewhere), and does nothing for a clone in shared mode pushing notes on the state branch; what
    a worker trusts there is T-478's (repro.review_retry)."""
    old, new = note_entries_of(before), note_entries_of(after)
    i = 0
    added = []
    for e in new:
        if i < len(old) and e == old[i]:
            i += 1
        else:
            added.append(e)
    if i < len(old):
        return NOTES_MSG.format(what=f"this changes or removes the Notes line `{old[i][0][:80]}`",
                                authors=", ".join(NOTE_AUTHORS))
    for e in added:
        for line in e:
            author = note_author_reserved(line)
            if author:
                return NOTES_MSG.format(what=f"this adds a Notes line as `{author}`: `{line[:80]}`",
                                        authors=", ".join(NOTE_AUTHORS))
    return None


def fm_value(fm, key):
    """A frontmatter value as the guard compares it: touches: and suppress_ok: as their set of
    entries (weakening.touch_key), so reordering or re-spacing the list changes nothing; anything
    else stripped."""
    val = fm.get(key, "")
    if key == _tasks.FOLLOW_UPS_KEY:  # category names: a set, as the digest reads them
        return frozenset(_tasks.delegated({key: val}))
    if key not in ("touches", "suppress_ok"):
        return ", ".join(val) if isinstance(val, list) else val.strip()
    if not isinstance(val, list):
        val = val.strip().strip("[]").split(",")
    return frozenset(x for x in (_weakening.touch_key(v) for v in val) if x)


def replan_reason(key, status):
    """Explain why a change to an approved field needs a new approval."""
    if key == "effort":
        return (f"`effort:` is part of the {status} task's approval. Ask the user to edit it and run "
                "`ergon approve <ID>` again.")
    return (f"`{key}:` of a {status} task is part of what a human approved (touches: names the gate files the "
            f"weakening check lets it change; tier: picks the model; category: is signed with the brief and "
            f"decides its follow-ups' corrective reach), so an agent doesn't change it: that's a "
            f"re-plan. A dispatched worker ends `RESULT: blocked — re-plan: <why>`; otherwise ask the user to "
            f"edit it and run `ergon approve <ID>` again")


# ---------- harness edges (T-419) ----------
# The edge contract an adapter follows is guard_event's docstring.

GuardEvent = namedtuple("GuardEvent", "tool inp cwd project")
Edge = namedtuple("Edge", "parse map deny")
READ = object()  # map's answer for a read-only tool the rule has no name for: only this object, by identity
# The rule's vocabulary: what guard_reason knows how to judge. The shell, the file edits, the reads.
RULE_SHELL = {"Bash"}
RULE_EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
RULE_TOOLS = RULE_SHELL | RULE_EDITS | READ_ONLY_TOOLS
UNMAPPED_MSG = ("the guard can't map {harness} tool `{tool}` onto a shell command, a file edit or a read, "
                "so it refuses it")
DEFAULT_HARNESS = "claude"


def _claude_parse(text):
    """Claude Code's PreToolUse payload: tool_name, tool_input, cwd; $CLAUDE_PROJECT_DIR."""
    event = json.loads(text)
    if not isinstance(event, dict):
        raise ValueError("the payload isn't a JSON object")
    tool, inp, cwd = event.get("tool_name"), event.get("tool_input") or {}, event.get("cwd")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is missing or isn't a string")
    if not isinstance(inp, dict):
        raise ValueError("tool_input isn't an object")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("cwd isn't a string")
    return GuardEvent(tool, inp, cwd or None, os.environ.get("CLAUDE_PROJECT_DIR"))


def _claude_map(tool, inp):
    """Claude Code's names are the rule's own, so a known one maps to itself. Any other (WebFetch,
    Task, an MCP tool) is refused, as the read-only guard (matcher `*`) refused each before edges
    existed. Claude Code can send a tool the matcher doesn't name (it sent TaskStop, T-665)."""
    # Invariant: TaskStop only ends a background task that the calling session started itself (a
    # command, a monitor, a subagent): it writes no file and runs no program, so it is READ (T-665).
    if tool == "TaskStop":
        return READ
    if tool == "Monitor":  # a shell command run in the background: the Bash rule judges it (T-634)
        cmd = inp.get("command")
        return [("Bash", {"command": cmd})] if isinstance(cmd, str) and cmd else None
    return [(tool, inp)] if tool in RULE_TOOLS else None


def _claude_deny(why):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"ergon guard: {why}"}}))


# Codex CLI (T-420). Built against the hooks page at developers.openai.com/codex/hooks (now
# learn.chatgpt.com/docs/hooks), which names no Codex version or date. Its PreToolUse payload has
# tool_name ("Bash", "apply_patch" or an MCP name), tool_input.command (the shell text, or the patch
# text, for those two) and cwd; its refusal is the same hookSpecificOutput JSON as Claude Code's.
# Invariants: a patch the map can't read to the end (no Begin line, an unknown header, a hunk that
# doesn't match the file as it is) maps to None, so it is refused, never passed; every file a patch
# names, a move's target too, becomes a pair the rule judges.
_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$")


def _codex_parse(text):
    event = json.loads(text)
    if not isinstance(event, dict):
        raise ValueError("the payload isn't a JSON object")
    tool, inp, cwd = event.get("tool_name"), event.get("tool_input"), event.get("cwd")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is missing or isn't a string")
    if not isinstance(inp, dict) or not isinstance(inp.get("command"), str):
        raise ValueError("tool_input.command is missing or isn't a string")
    if not isinstance(cwd, str) or not cwd:
        raise ValueError("cwd is missing or isn't a string")
    return GuardEvent(tool, dict(inp, _cwd=cwd), cwd, None)


def _codex_patch_calls(patch, cwd):
    """An apply_patch body as (tool, input) pairs the rule judges, or None if it can't be read."""
    lines = patch.split("\n")
    if lines[0].strip() != "*** Begin Patch":
        return None

    def absolute(name):
        return str(Path(cwd, name.strip()))

    calls, i, ended = [], 1, False
    while i < len(lines):
        if lines[i].strip() == "*** End Patch":
            ended = True
            if any(line.strip() for line in lines[i + 1:]):
                return None
            break
        if lines[i] == "":
            i += 1
            continue
        m = _PATCH_FILE.match(lines[i])
        if not m:
            return None
        kind, path = m.group(1), absolute(m.group(2))
        i += 1
        move = None
        if kind == "Update" and i < len(lines) and lines[i].startswith("*** Move to: "):
            move = absolute(lines[i][len("*** Move to: "):])
            i += 1
        body = []
        while i < len(lines) and (not lines[i].startswith("*** ") or lines[i].startswith("*** End of File")):
            body.append(lines[i])
            i += 1
        if kind == "Delete":
            calls.append(("Write", {"file_path": path, "content": ""}))
            continue
        if kind == "Add":
            if any(b and not b.startswith("+") for b in body):
                return None
            content = "\n".join(b[1:] for b in body if b) + "\n"
            calls.append(("Write", {"file_path": path, "content": content}))
            continue
        try:
            before = Path(path).read_text(errors="replace")
        except OSError:
            return None
        original = before.splitlines(keepends=True)
        result, hunk, cursor = [], [], 0
        for b in body + ["@@"]:
            if b.startswith(("@@", "*** End of File")):
                if hunk:
                    old = [x[1:] for x in hunk if x[0] in " -"]
                    # Match whole lines in order, as apply_patch does, including whitespace fallback.
                    pos = None
                    for normalize in (lambda s: s, str.rstrip, str.strip):
                        start = len(original) - len(old) if b.startswith("*** End of File") else cursor
                        for n in range(max(cursor, start), len(original) - len(old) + 1):
                            if all(normalize(original[n + j].rstrip("\r\n")) == normalize(line)
                                   for j, line in enumerate(old)):
                                pos = n
                                break
                        if pos is not None:
                            break
                    if pos is None:
                        return None
                    result.extend(original[cursor:pos])
                    cursor = pos
                    for line in hunk:
                        if line[0] == " ":
                            result.append(original[cursor])
                            cursor += 1
                        elif line[0] == "-":
                            cursor += 1
                        else:
                            result.append(line[1:] + "\n")
                hunk = []
                if b.startswith("@@ "):
                    anchor = b[3:]
                    found = None
                    for normalize in (lambda s: s, str.strip):
                        found = next((n for n in range(cursor, len(original))
                                      if normalize(original[n].rstrip("\r\n")) == normalize(anchor)), None)
                        if found is not None:
                            break
                    if found is None:
                        return None
                    result.extend(original[cursor:found + 1])
                    cursor = found + 1
            elif b == "" or b[0] in " -+":
                hunk.append(b or " ")
            else:
                return None
        after = "".join(result + original[cursor:])
        calls.append(("Write", {"file_path": path, "content": "" if move else after}))
        if move:
            calls.append(("Write", {"file_path": move, "content": after}))
    return calls if ended and calls else None


def _codex_map(tool, inp):
    if tool == "Bash":
        return [("Bash", {"command": inp["command"]})]
    if tool == "apply_patch":
        return _codex_patch_calls(inp["command"], inp["_cwd"])
    return None  # an MCP tool or any other: refused, the hook config sends only Bash and apply_patch


# Cursor (T-421). Built against https://docs.grok.com/build/agents-window/hooks, where cursor.com/docs/hooks
# redirects (308) on 2026-12-02. That page is worded for Grok Build, not Cursor, and names no version
# (config `"version": 1`): the shapes below are its documented preToolUse ones, not recorded Cursor
# payloads. preToolUse sends tool_name (Shell, Read, Write, Grep, Delete, Task, MCP:<name>), tool_input
# (Shell: command, working_directory) and cwd; its refusal is {"permission": "deny", "user_message",
# "agent_message"}. The page doesn't give Write's input fields, so the map takes the path from file_path
# or path and the text from contents or content.
# Invariants: a Write or Delete with no string path, and any tool but Shell/Write/Delete/Read/Grep, maps to
# None and is refused; a Delete is judged as a Write of empty text; the hook config sends only
# Shell|Write|Delete, so what Cursor changes through any other tool is not guarded.


def _cursor_parse(text):
    event = json.loads(text)
    if not isinstance(event, dict):
        raise ValueError("the payload isn't a JSON object")
    tool, inp, cwd = event.get("tool_name"), event.get("tool_input"), event.get("cwd")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is missing or isn't a string")
    if not isinstance(inp, dict):
        raise ValueError("tool_input is missing or isn't an object")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("cwd isn't a string")
    wd = inp.get("working_directory")
    return GuardEvent(tool, inp, cwd or (wd if isinstance(wd, str) else None) or None, None)


def _cursor_map(tool, inp):
    if tool == "Shell":
        return [("Bash", {"command": inp["command"]})] if isinstance(inp.get("command"), str) else None
    if tool in ("Read", "Grep"):
        return [("Read", {})]
    if tool in ("Write", "Delete"):
        path = inp.get("file_path") if inp.get("file_path") is not None else inp.get("path")
        if not isinstance(path, str) or not path:
            return None
        body = inp.get("contents") if inp.get("contents") is not None else inp.get("content")
        if tool == "Delete" or body is None:
            body = ""
        if not isinstance(body, str):
            return None
        return [("Write", {"file_path": path, "content": body})]
    return None


def _cursor_deny(why):
    msg = f"ergon guard: {why}"
    print(json.dumps({"permission": "deny", "user_message": msg, "agent_message": msg}))


# Gemini CLI (T-422). Built against geminicli.com/docs/hooks/reference (last updated 2026-04-10) and
# geminicli.com/docs/reference/tools (2026-09-01); the docs name no CLI version. Its BeforeTool payload
# has tool_name, tool_input (the model's raw arguments) and cwd; a refusal is `{"decision": "deny",
# "reason": ...}` on stdout with exit 0 (stdout must be only that JSON).
# Invariants: only run_shell_command, write_file and replace (and read_file) map; any other tool,
# including every MCP tool, is refused, so the hook config's matcher is a speed choice, not the
# safety. A tool_input missing the fields the rule needs is refused, never passed.
_GEMINI_STR = {"run_shell_command": ("command",), "write_file": ("file_path", "content"),
               "replace": ("file_path", "old_string", "new_string"), "read_file": ("file_path",)}


def _gemini_parse(text):
    event = json.loads(text)
    if not isinstance(event, dict):
        raise ValueError("the payload isn't a JSON object")
    tool, inp, cwd = event.get("tool_name"), event.get("tool_input"), event.get("cwd")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is missing or isn't a string")
    if not isinstance(inp, dict):
        raise ValueError("tool_input is missing or isn't an object")
    if not isinstance(cwd, str) or not cwd:
        raise ValueError("cwd is missing or isn't a string")
    for field in _GEMINI_STR.get(tool, ()):
        if not isinstance(inp.get(field), str):
            raise ValueError(f"tool_input.{field} is missing or isn't a string")
    return GuardEvent(tool, inp, cwd, None)


def _gemini_map(tool, inp):
    if tool == "run_shell_command":
        return [("Bash", {"command": inp["command"]})]
    if tool == "write_file":
        return [("Write", {"file_path": inp["file_path"], "content": inp["content"]})]
    if tool == "replace":
        return [("Edit", {"file_path": inp["file_path"], "old_string": inp["old_string"],
                          "new_string": inp["new_string"], "replace_all": bool(inp.get("allow_multiple"))})]
    if tool == "read_file":
        return [("Read", {"file_path": inp["file_path"]})]
    return None


def _gemini_deny(why):
    print(json.dumps({"decision": "deny", "reason": f"ergon guard: {why}"}))


# Devin CLI (T-423). Built against Devin's hooks docs (devin.ai/docs/cli/extensibility/hooks, local copy
# share/devin/docs/extensibility/hooks/*.mdx in Devin Desktop 3.15.14) and payloads recorded from that
# version (tests/devin-payloads.jsonl, T-449). A PreToolUse payload has tool_name and tool_input (the
# model's raw arguments) and NO cwd; a refusal is `{"decision": "block", "reason": ...}` on stdout, exit 0.
# Invariants: only exec, write, edit and read map; any other tool, apply_patch included (the recorded
# Devin offered none, so its input shape is unseen), is refused: the matcher is a speed choice, not the
# safety. A tool_input missing the fields the rule needs is refused. The cwd is the hook process's own,
# which Devin runs in the session's working directory (the docs say hooks run from it).
_DEVIN_STR = {"exec": ("command",), "write": ("file_path", "content"),
              "edit": ("file_path", "old_string", "new_string"), "read": ("file_path",)}


def _devin_parse(text):
    event = json.loads(text)
    if not isinstance(event, dict):
        raise ValueError("the payload isn't a JSON object")
    tool, inp = event.get("tool_name"), event.get("tool_input")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is missing or isn't a string")
    if not isinstance(inp, dict):
        raise ValueError("tool_input is missing or isn't an object")
    for field in _DEVIN_STR.get(tool, ()):
        if not isinstance(inp.get(field), str):
            raise ValueError(f"tool_input.{field} is missing or isn't a string")
    return GuardEvent(tool, inp, os.getcwd(), None)


def _devin_map(tool, inp):
    if tool == "exec":
        return [("Bash", {"command": inp["command"]})]
    if tool == "write":
        return [("Write", {"file_path": inp["file_path"], "content": inp["content"]})]
    if tool == "edit":
        return [("Edit", {"file_path": inp["file_path"], "old_string": inp["old_string"],
                          "new_string": inp["new_string"], "replace_all": bool(inp.get("replace_all"))})]
    if tool == "read":
        return [("Read", {"file_path": inp["file_path"]})]
    return None


def _devin_deny(why):
    print(json.dumps({"decision": "block", "reason": f"ergon guard: {why}"}))


# One entry per harness; each adapter task adds its own. The key is what --harness takes.
EDGES = {DEFAULT_HARNESS: Edge(_claude_parse, _claude_map, _claude_deny),
         "codex": Edge(_codex_parse, _codex_map, _claude_deny),
         "cursor": Edge(_cursor_parse, _cursor_map, _cursor_deny),
         "devin": Edge(_devin_parse, _devin_map, _devin_deny),
         "gemini": Edge(_gemini_parse, _gemini_map, _gemini_deny)}


def deny(why):
    """Claude Code's refusal (the default edge's), for callers that speak only Claude Code."""
    _claude_deny(why)


def guard_event(harness, ev, worker=False, read_only=False):
    """Why the harness's call ev (a GuardEvent its edge parsed) must not run, or None. It maps ev
    through the edge and refuses what the edge can't map.

    guard_reason is the rule, and it speaks one vocabulary: Claude Code's tool names and inputs
    (RULE_TOOLS). Every harness reaches it through this function, the one harness-neutral entry, by way of
    an edge: what an adapter for a harness (Codex, Gemini CLI, Cursor, ...) supplies, one entry in EDGES,
    picked by `ergon hook guard --harness <name>` (default `claude`). The contract an edge follows:

    - parse(text) -> GuardEvent. text is the raw payload the harness wrote to the hook's stdin. tool is
      the harness's own name for the tool (it's what a `guard` history row records), inp its input as
      the harness sent it, cwd where the call runs (None if the payload doesn't say), project a
      harness-specific hint at the project root (Claude Code's $CLAUDE_PROJECT_DIR), or None. Raise
      (anything) on a payload it can't read: missing or ill-typed fields included. Never guess.
    - map(tool, inp) -> the call(s) in the rule's vocabulary. One of:
        * a list of (rule_tool, rule_inp) pairs, rule_tool in RULE_TOOLS and rule_inp a dict shaped as
          that Claude Code tool's input: "Bash" {"command"}; "Write" {"file_path", "content"}; "Edit"
          {"file_path", "old_string", "new_string", "replace_all"}; "MultiEdit" {"file_path", "edits"};
          "NotebookEdit" {"notebook_path", ...}; a read tool ("Read", "Grep", ...) as Claude Code sends it.
          Each pair is checked and the first refusal wins, so one harness call that writes several files
          (a patch) maps to one pair per file;
        * READ: a tool that only reads and has no counterpart in RULE_TOOLS. It passes unchecked, in the
          read-only guard too, so mark a tool READ only if it can't write a file or run a program;
        * None: a tool it can't map (one that writes, or one it doesn't know). Refused.
      Raising counts as None.
    - deny(why) writes the harness's refusal of the call to stdout. Silence (exit 0, no output) is the
      allow every harness here reads.

    Fails closed at the edge: a payload parse can't read, a tool map can't map, a pair outside
    RULE_TOOLS or not a dict, and an unknown --harness are all refused (the unknown harness with exit
    status 2 and the reason on stderr, which Claude Code, Codex and Gemini CLI read as a block, since
    there's no edge to write its refusal). Only a tool mapped as READ passes unmapped. On an exception
    the rule raises, the hook fails open only in the interactive guard: the dispatched guards
    (--worker, --read-only) refuse the call through the edge (T-546), and one whose process dies (a
    signal, an uncaught crash) refuses it all the same, as worker.fail_closed wraps its command (T-521).
    A `guard` history row records the harness's tool name as `tool` and, for any harness but Claude
    Code's, the edge's name as `harness`: a row without `harness` is Claude Code's, as every row from
    before edges existed is.
    """
    if read_only and harness == "claude" and ev.tool in ("Monitor", "TaskStop"):  # not read-only tools
        return READ_ONLY_MSG.format(what=f"{ev.tool} isn't a read-only tool")
    try:
        calls = EDGES[harness].map(ev.tool, ev.inp)
    except Exception:  # noqa: BLE001 - an edge that can't map a tool refuses it
        calls = None
    if calls is READ:
        return None
    if calls is None or not isinstance(calls, list) or not calls:
        if read_only:  # the read-only guard's own words, as it refused an unmapped tool before edges
            return READ_ONLY_MSG.format(what=f"{ev.tool} isn't a read-only tool")
        return UNMAPPED_MSG.format(harness=harness, tool=ev.tool)
    for call in calls:
        if not (isinstance(call, tuple) and len(call) == 2 and call[0] in RULE_TOOLS and isinstance(call[1], dict)):
            return UNMAPPED_MSG.format(harness=harness, tool=ev.tool)
    for tool, inp in calls:
        why = guard_reason(tool, inp, worker, ev.cwd, read_only)
        if why:
            return why
    return None


def record_refusal(ev, why, worker, harness=DEFAULT_HARNESS):
    """Append a `guard` history row for a refused tool call (ev a GuardEvent, or None for a payload
    the edge couldn't parse). Never raises: a failed write only warns."""
    try:
        item = None
        try:
            br = _gitops.git("branch", "--show-current", cwd=(ev and ev.cwd) or None)
        except Exception:  # noqa: BLE001 - not a git folder: no task
            br = ""
        if br.startswith(_config.TASK_BRANCH):
            tid = br[len(_config.TASK_BRANCH):]
            item = _tasks.load(_config.ITEMS).get(tid) or {"id": tid}
        extra = {} if harness == DEFAULT_HARNESS else {"harness": harness}
        _history.record("guard", item, tool=ev and ev.tool, reason=str(why)[:200], worker=bool(worker), **extra)
    except Exception as err:  # noqa: BLE001 - history never turns a deny into an error
        print(f"ergon: couldn't record guard refusal: {err}", file=sys.stderr)


def hook(args):
    if args.event == "commit-msg":
        return commit_msg_hook(args)
    if args.event == "guard":
        return guard_hook(args)
    try:
        event = json.load(sys.stdin)
        try:
            _config.configure(args.project or os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd"))
        except _config.BadConfig as err:  # an ergon project whose guard refuses every call: say why (T-918)
            if not event.get("stop_hook_active"):
                print(json.dumps({"decision": "block", "reason": (
                    f"ergon can't read this project's config: {err}\n"
                    "Only a human can fix it. Tell the user and stop.")}))
            sys.exit(0)
        except _config.NotConfigured:
            sys.exit(0)  # not an ergon project
        if args.event == "stop" and not event.get("stop_hook_active"):
            errs, summary = _tasks.lint()
            if errs:
                print(json.dumps({"decision": "block", "reason": (
                    "`ergon check` fails:\n" + "\n".join(errs[:20]) + f"\n{summary}\n"
                    "Fix what your change caused (e.g. a card's `→ task` link to a task you closed). "
                    "If it isn't yours, say so to the user and stop.")}))
    except Exception as err:  # fail open
        print(f"ergon hook error (ignored): {err}", file=sys.stderr)
    sys.exit(0)


def guard_hook(args):
    """`ergon hook guard [--harness NAME]`: read the payload through the harness's edge, configure
    the project, judge the call (guard_event) and write the edge's refusal. Outside an ergon project
    it stays silent, but for the read-only guard (the breakdown and diagnose agents'), which fails
    closed: with no project, or on a crash, it refuses. A worker's guard (--worker) refuses on a crash
    too, and records the refusal; only the interactive guard fails open on one. This process can't
    refuse once it is killed: the dispatched guards' command (worker.fail_closed) turns its death into
    Claude Code's exit 2."""
    requested_harness = getattr(args, "harness", None)
    harness = requested_harness or DEFAULT_HARNESS
    edge = EDGES.get(harness)
    if edge is None:
        print(f"ergon guard: unknown harness {harness!r} (known: {', '.join(sorted(EDGES))}), so it refuses",
              file=sys.stderr)
        sys.exit(2)
    read_only = getattr(args, "read_only", False)
    ev = None
    try:
        text = sys.stdin.read()
        try:
            ev, bad = edge.parse(text), None
            # The installed hook can receive Codex patches without a harness flag.
            # Route only that tool through the strict Codex parser and the same guard rules.
            if not requested_harness and ev.tool == "apply_patch" and not (args.worker or read_only):
                harness = "codex"
                edge = EDGES[harness]
                patch = edge.parse(text)
                ev = GuardEvent(patch.tool, patch.inp, patch.cwd, ev.project)
        except Exception as err:  # noqa: BLE001 - a payload the edge can't read is refused, below
            ev, bad = None, err
        try:
            _config.configure(args.project or (ev and (ev.project or ev.cwd)) or None)
        except _config.BadConfig as err:
            # Invariant: a config that can't be read is not "no project", which lets every call
            # through. The guard can't judge, so every guard refuses, the interactive one too (T-772).
            edge.deny(f"the guard can't read the config ({err}), so it refuses the call. "
                      "A human must fix it.")
            sys.exit(0)  # the edge's refusal is the answer; deny doesn't exit
        except _config.NotConfigured:
            if read_only:
                edge.deny("the read-only guard found no ergon project, so it refuses everything")
            sys.exit(0)  # not an ergon project
        if ev is None:
            why = f"the guard can't read this {harness} hook payload ({bad}), so it refuses the call"
        else:
            why = guard_event(harness, ev, args.worker, read_only)
        if why:
            record_refusal(ev, why, args.worker, harness)
            edge.deny(why)
    except Exception as err:  # fail open, but for the read-only and the worker guards
        # Invariant: after an unexpected exception a dispatched agent's guard (--worker, which the
        # read-only guard also carries) never exits 0 silently, which is the allow: it refuses through
        # its edge, as it refuses a payload it can't read (T-546). Only the interactive guard, a speed
        # bump in a human's own session, fails open.
        if read_only:
            edge.deny(f"the read-only guard failed ({err}), so it refuses")
        elif args.worker:
            why = (f"the worker guard failed ({err}) before it judged this call, so it refuses the call. "
                   "Retry it; if it keeps failing, stop and say so.")
            record_refusal(ev, why, True, harness)  # never raises
            edge.deny(why)
        else:
            print(f"ergon hook error (ignored): {err}", file=sys.stderr)
    sys.exit(0)


# ---------- git commit-msg hook ----------
# The Claude Code guard only reaches Claude Code. Agents that read AGENTS.md (Codex, Cursor, ...)
# meet only the CLI's checks, so `ergon init --hooks` adds the cheapest bump every agent hits:
# git itself refuses a commit whose message cites a task no human approved. Opt-in, per clone.
# Like the guard, a speed bump: `git commit --no-verify` skips it, and it fails open on a crash.

COMMIT_HOOK_MARK = "# ergon commit-msg hook"
COMMIT_HOOK = """#!/bin/sh
{mark}, written by `ergon init --hooks`. Delete this file to turn it off.
# Refuses a commit whose message cites a task (T-NNN) no human has approved. A speed bump, not
# a security boundary: it does nothing outside an ergon project.
py={python}
ergon_py={script}
[ -x "$py" ] || py=python3
if [ -e "$ergon_py" ]; then exec "$py" "$ergon_py" hook commit-msg "$1"; fi
if command -v ergon >/dev/null 2>&1; then exec ergon hook commit-msg "$1"; fi
echo "ergon commit-msg hook: ergon not found, so this commit's task IDs weren't checked" >&2
"""
SCISSORS = re.compile(r"^#\s*-+ >8 -+$")


def cited_tasks(msg):
    """Task IDs a commit message cites, ignoring the comment lines git strips (the editor
    template's "# On branch task/T-012", say) and everything below a `commit -v` scissors line."""
    kept = []
    for l in msg.splitlines():
        if SCISSORS.match(l):
            break
        if not l.startswith("#"):
            kept.append(l)
    return sorted(set(re.findall(r"\bT-\d{3,}\b", "\n".join(kept))))


def commit_msg_reason(msg, tasks, epics=None):
    """Why a commit with this message must not land, or None. Each task it cites must exist, be
    out of `proposed` and carry a human's `approved:` stamp: a proposed task (stamped or not), one
    rejected to dropped, one hand-edited to ready, or an ID nobody filed are all refused. So is an
    approved task whose epic's brief isn't approved (`_tasks.epic_problem`: proposed, dropped, or
    in shared mode open without a signed approval that verifies, stamped or not); a task with no
    epic passes, and so does one of an open epic without a stamp in local mode. An epic ID cited
    on its own isn't checked. In shared mode the stamp is only a display copy, so the signed
    approval must verify too (`Approvals.problem`); approvals load once, if a task is cited."""
    bad = []
    apr = None
    for tid in cited_tasks(msg):
        if apr is None and _config.signed():
            apr = _gitops.approvals()
        t = tasks.get(tid)
        if not t:
            bad.append(f"{tid}: no such task in this tracker")
        elif not t.get("approved") or t.get("status") == "proposed":
            # a proposed task is unapproved whatever its stamp says: a two-person task waiting for
            # its second approver, or a stamp written by hand
            bad.append(f"{tid}: {t.get('status') or 'no status'}, and no human has approved it")
        elif apr is not None and apr.problem(t):
            bad.append(f"{tid}: approval doesn't verify: {apr.problem(t)}")
        elif _tasks.is_auto(t) and _tasks.approval_of(t, tasks)[2]:  # approved by inheritance, no longer holds
            bad.append(f"{tid}: its auto approval doesn't hold: {_tasks.approval_of(t, tasks)[2]}")
        elif why := _tasks.epic_problem(_tasks.epic_of(t, epics or {}), apr):
            bad.append(f"{tid}: {why}")
    if not bad:
        return None
    return ("ergon: commit refused. It cites tasks no human has approved:\n  " + "\n  ".join(bad) +
            "\nOnly a human approves a task (`ergon approve`, in their own terminal). Work only `ready` "
            "tasks (`ergon next`); file new work with `ergon new task` (a feature that one approach meets the smallest-thing rule for needs `--single \"<why>\"`; give `--crux` and 2 to 4 lens `--option`s only when two or more variants meet it) and ask the user to approve it.")


def commit_msg_hook(args):
    """git runs this from the checkout's top level with the message file's path. Exit 1 refuses.
    Invariant (T-918): with a config that can't be read, or only the old layout, a message that cites a task
    is refused, as nothing can say whether a human approved it. Any other message passes, so a human can
    commit the fix. A merge passes too: `ergon accept` lands a branch with one, and this hook then already
    runs the code that the merge brought in."""
    bad = None
    try:
        try:
            _config.configure(args.project)
        except _config.BadConfig as err:
            bad = err
        except _config.NotConfigured:
            sys.exit(0)  # not an ergon project: behave as if there were no hook
        try:
            _gitops.git("rev-parse", "-q", "--verify", "MERGE_HEAD")
            sys.exit(0)  # a merge only brings in commits that were checked when they were made
        except _gitops.GitError:
            pass
        if not args.msgfile:
            raise ValueError("no message file given")
        # git points GIT_DIR and friends at the repo being committed in; approvals are read from the
        # state worktree, a different repo, so those must not leak into `git -C <state>`.
        for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH"):
            os.environ.pop(var, None)
        msg = Path(args.msgfile).read_text(errors="replace")
        if bad:
            cited = cited_tasks(msg)
            why = cited and f"ergon: commit refused. It cites {', '.join(cited)}, and ergon can't check that: {bad}"
        else:
            why = commit_msg_reason(msg, _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS))
    except Exception as err:  # fail open, like the Claude Code hooks
        print(f"ergon commit-msg hook error (ignored): {err}", file=sys.stderr)
        sys.exit(0)
    if why:
        print(why, file=sys.stderr)
        sys.exit(1)
    sys.exit(0)


def install_commit_hook():
    """Write the commit-msg hook into this repo's hooks folder (shared by every worktree). Never
    overwrites a hook that isn't ergon's, or one managed through core.hooksPath."""
    line = 'ergon hook commit-msg "$1" || exit 1'
    managed = subprocess.run(["git", "-C", str(_config.HOME), "config", "core.hooksPath"],
                             capture_output=True, text=True).stdout.strip()
    if managed:
        raise SystemExit(f"core.hooksPath is {managed}, so something else manages this repo's git hooks; "
                         f"ergon installed none. Add this line to that commit-msg hook:\n  {line}")
    dest = (_config.HOME / _gitops.git("rev-parse", "--git-path", "hooks", cwd=_config.HOME)).resolve() / "commit-msg"
    if dest.exists() and COMMIT_HOOK_MARK not in dest.read_text(errors="replace"):
        raise SystemExit(f"{dest} exists and isn't ergon's; left it alone. Add this line to it:\n  {line}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(COMMIT_HOOK.format(mark=COMMIT_HOOK_MARK, python=shlex.quote(sys.executable),
                                       script=shlex.quote(str(_config.PKG))))
    dest.chmod(0o755)
    print(f"installed {dest}: git now refuses commits citing a task no human has approved")


# T-424: harness -> (binaries, config folder, template in hooks/, project config file, path to the
# list the guard entry joins). Invariants: init only ever adds the guard entry to that list, never
# removes or rewrites another entry; a file it can't parse or whose shape it doesn't know is left
# byte for byte and reported; a guard entry already there (its command string) means no write.
HARNESS_WIRING = {
    "codex": (("codex",), ".codex", "codex-hooks.json", ".codex/hooks.json", ("PreToolUse",)),
    "gemini": (("gemini",), ".gemini", "gemini-settings.json", ".gemini/settings.json", ("hooks", "BeforeTool")),
    "cursor": (("cursor-agent", "cursor"), ".cursor", "cursor-hooks.json", ".cursor/hooks.json", ("hooks", "preToolUse")),
    "devin": (("devin",), ".devin", "devin-hooks.v1.json", ".devin/hooks.v1.json", ("PreToolUse",)),
}


def _harness_found(root, binaries, folder):
    return (any(shutil.which(b) for b in binaries)
            or (root / folder).is_dir() or (Path.home() / folder).is_dir())


def _wire_one(root, name):
    """One status line for a harness: wired, already wired, not found, no pre-tool hook, or a refusal."""
    binaries, folder, template, rel, keys = HARNESS_WIRING[name]
    src = _config.PKG.parent / "hooks" / template
    if not src.exists():
        return "no pre-tool hook"
    if not _harness_found(root, binaries, folder):
        return "not found"
    want = json.loads(src.read_text())
    dest = root / rel
    try:
        have = json.loads(dest.read_text()) if dest.exists() else {}
    except ValueError:
        return f"left {rel} alone: it isn't valid JSON; merge {src} into it by hand"

    def lists(doc, create):
        node = doc
        for k in keys[:-1]:
            node = node.setdefault(k, {}) if create else node.get(k, {})
            if not isinstance(node, dict):
                return None
        cur = node.setdefault(keys[-1], []) if create else node.get(keys[-1], [])
        return cur if isinstance(cur, list) else None

    ours = lists(want, False)
    mine = lists(have, False) if isinstance(have, dict) else None
    if not isinstance(have, dict) or mine is None:
        return f"left {rel} alone: its hook list isn't in the shape ergon knows; merge {src} into it by hand"
    present = json.dumps(mine)
    new = [e for e in ours if (e["hooks"][0]["command"] if "hooks" in e else e["command"]) not in present]
    if not new:
        return "already wired"
    lists(have, True).extend(new)
    if name == "cursor":
        have.setdefault("version", want.get("version", 1))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(have, indent=2) + "\n")
    return "wired"


def wire_harnesses(root):
    """Print one line per known harness (T-424). A harness is found by its binary on PATH or its
    config folder in the repo or home; an existing hook config is merged into, never overwritten."""
    for name in HARNESS_WIRING:
        print(f"{name}: {_wire_one(root, name)}")
