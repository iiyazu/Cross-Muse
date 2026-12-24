"""Feature 2 tests: per-turn file overlap detection (no models involved).

Conventions under test (see xmuse/overlap.py):
- snapshot(workdir) -> (entries, head, too_many); entries maps repo-relative path
  to content hash, 'deleted' for deletions. None when workdir is not a git repo.
- A turn's change = paths whose entry differs between start/end snapshots, plus
  files from `git diff --name-only` when HEAD moved inside the turn (committed).
- touched(turn_id, agent_id, repo, worktree, path, at); overlap_notified(a, b,
  repo, path) dedups per member pair × path within overlap_window_s (an older
  notice re-fires and refreshes its timestamp).
- Notification goes through room.notice (#room): never wakes anyone, so no new
  turns are admitted by it.
"""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hub" / "src"))
from xmuse import db, overlap  # noqa: E402

NOW = time.time()


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr[-300:])
    return r.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    git(d, "init", "-q")
    git(d, "config", "user.email", "t@e.st")
    git(d, "config", "user.name", "t")
    (d / "a.txt").write_text("a0\n", encoding="utf-8")
    (d / "b.txt").write_text("b0\n", encoding="utf-8")
    git(d, "add", "-A")
    git(d, "commit", "-qm", "init")
    wt = tmp_path / "wt"
    git(d, "worktree", "add", "-q", str(wt))
    return d, wt


@pytest.fixture()
def hubdb(tmp_path):
    p = tmp_path / "hub.db"
    conn = db.init(p)
    for aid in ("a1", "a2"):
        conn.execute("insert into agents(id, vendor, model, family, settings, token_digest, created_at)"
                     " values(?, 'claude', 'm', 'claude', '{}', 'x', ?)", (aid, NOW))
    conn.commit()
    yield p
    conn.close()


def record(conn, cfg, agent, turn, wd, pre, t0=None, t1=None):
    t0 = NOW - 10 if t0 is None else t0
    t1 = NOW if t1 is None else t1
    conn.execute("insert into turns(id, agent_id, adapter, state, started_at, ended_at)"
                 " values(?, ?, 'x', 'succeeded', ?, ?)", (turn, agent, t0, t1))
    conn.commit()
    return overlap.record_turn_end(conn, cfg, agent, turn, wd, pre, t0, t1)


def snap(wd):
    entries, head, too_many = overlap.snapshot(wd)
    assert entries is not None and not too_many
    return entries, head


def cfg(**kw):
    c = {"file_overlap_notice": True, "overlap_window_s": 6 * 3600}
    c.update(kw)
    return c


def test_1_two_worktrees_same_file_one_notice(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre1 = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    assert record(conn, cfg(), "a1", 1, d, pre1) == []
    pre2 = snap(wt)
    (wt / "a.txt").write_text("a1-wt\n", encoding="utf-8")
    notes = record(conn, cfg(), "a2", 2, wt, pre2)
    assert len(notes) == 1 and "a.txt" in notes[0]
    assert "合并时可能冲突" in notes[0]


def test_2_different_files_no_notice(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre1 = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    assert record(conn, cfg(), "a1", 1, d, pre1) == []
    pre2 = snap(wt)
    (wt / "b.txt").write_text("b-wt\n", encoding="utf-8")
    assert record(conn, cfg(), "a2", 2, wt, pre2) == []


def test_3_committed_inside_turn_detected(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    entries, head = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    git(d, "commit", "-qam", "w1")
    notes = overlap.record_turn_end(conn, cfg(), "a1", 1, d, (entries, head), NOW - 10, NOW)
    assert notes == []  # nobody else touched it yet
    rows = conn.execute("select path from touched where turn_id=1").fetchall()
    assert [r[0] for r in rows] == ["a.txt"]


def test_4_non_git_dir_no_error_no_rows(repo, hubdb, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "x.txt").write_text("x\n", encoding="utf-8")
    conn = db.connect(hubdb)
    assert overlap.snapshot(plain)[0] is None
    assert overlap.record_turn_end(conn, cfg(), "a1", 1, plain, (None, None), NOW - 10, NOW) == []
    assert conn.execute("select count(*) from touched").fetchone()[0] == 0


def test_5_same_pair_path_reported_once(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre1 = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    record(conn, cfg(), "a1", 1, d, pre1)
    pre2 = snap(wt)
    (wt / "a.txt").write_text("w1\n", encoding="utf-8")
    assert len(record(conn, cfg(), "a2", 2, wt, pre2)) == 1
    pre3 = snap(wt)
    (wt / "a.txt").write_text("w2\n", encoding="utf-8")
    assert record(conn, cfg(), "a2", 3, wt, pre3) == []
    assert conn.execute("select count(*) from overlap_notified").fetchone()[0] == 1


def test_6_notice_wakes_nobody(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre1 = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    record(conn, cfg(), "a1", 1, d, pre1)
    pre2 = snap(wt)
    (wt / "a.txt").write_text("w1\n", encoding="utf-8")
    record(conn, cfg(), "a2", 2, wt, pre2)
    assert conn.execute("select count(*) from deliveries where wake=1").fetchone()[0] == 0
    assert conn.execute("select count(*) from turns").fetchone()[0] == 2
    assert conn.execute("select count(*) from messages where sender='hub' and kind='notice'").fetchone()[0] >= 1


def test_7_concurrent_same_worktree(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre1 = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    # overlapping wall-clock intervals, same worktree
    assert record(conn, cfg(), "a1", 1, d, pre1, NOW - 10, NOW) == []
    pre2 = snap(d)
    (d / "a.txt").write_text("a2\n", encoding="utf-8")
    notes = record(conn, cfg(), "a2", 2, d, pre2, NOW - 5, NOW + 5)
    assert len(notes) == 1 and "并发改同一工作区" in notes[0]


def test_8_snapshot_cost_repo_itself():
    repo_root = Path(__file__).resolve().parent.parent
    t0 = time.perf_counter()
    entries, head, too_many = overlap.snapshot(repo_root)
    dt = time.perf_counter() - t0
    print(f"\nsnapshot xmuse repo: {len(entries or {})} files, head={bool(head)}, {dt * 1000:.0f}ms")
    assert not too_many and dt < 1.0


def test_9_expired_dedup_notifies_again(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre1 = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    record(conn, cfg(), "a1", 1, d, pre1)
    pre2 = snap(wt)
    (wt / "a.txt").write_text("w1\n", encoding="utf-8")
    assert len(record(conn, cfg(), "a2", 2, wt, pre2)) == 1
    # the pair x path collided again after the window: re-notify, same single row, fresher timestamp
    conn.execute("update overlap_notified set at=?", (NOW - 6 * 3600 - 1,))
    conn.commit()
    at0 = conn.execute("select at from overlap_notified").fetchone()[0]
    pre3 = snap(wt)
    (wt / "a.txt").write_text("w2\n", encoding="utf-8")
    assert len(record(conn, cfg(), "a2", 3, wt, pre3)) == 1
    rows = conn.execute("select count(*), max(at) from overlap_notified").fetchone()
    assert rows[0] == 1 and rows[1] > at0


def test_10_snapshot_500_dirty_files_under_point_two_seconds(tmp_path):
    d = tmp_path / "big"
    d.mkdir()
    git(d, "init", "-q")
    git(d, "config", "user.email", "t@e.st")
    git(d, "config", "user.name", "t")
    (d / "base.txt").write_text("base\n", encoding="utf-8")
    git(d, "add", "-A")
    git(d, "commit", "-qm", "init")
    for i in range(500):
        (d / f"f{i:04d}.txt").write_text("x" * 200 + str(i), encoding="utf-8")
    t0 = time.perf_counter()
    entries, _, too_many = overlap.snapshot(d)
    dt = time.perf_counter() - t0
    print(f"\nsnapshot 500 dirty files: {len(entries or {})} files, {dt * 1000:.0f}ms")
    assert not too_many and len(entries) == 500 and dt < 0.2


def test_11_rename_reports_both_sides_without_phantom(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    pre = snap(d)
    git(d, "mv", "a.txt", "c.txt")
    assert overlap.record_turn_end(conn, cfg(), "a1", 1, d, pre, NOW - 10, NOW) == []
    rows = {r[0] for r in conn.execute("select path from touched where turn_id=1")}
    assert rows == {"a.txt", "c.txt"}


def test_12_overflowed_start_snapshot_skips_the_turn(repo, hubdb):
    d, wt = repo
    conn = db.connect(hubdb)
    for i in range(2001):
        (d / f"f{i:05d}.txt").write_text("x", encoding="utf-8")
    pre = overlap.snapshot(d)
    assert pre[2] is True
    for f in d.glob("f*.txt"):
        f.unlink()
    for i in range(10):
        (d / f"g{i}.txt").write_text("y", encoding="utf-8")
    assert overlap.record_turn_end(conn, cfg(), "a1", 1, d, pre, NOW - 10, NOW) == []
    assert conn.execute("select count(*) from touched").fetchone()[0] == 0
    assert conn.execute("select count(*) from messages").fetchone()[0] == 0


# ---- who wrote it: two members at work in one worktree, with T3 logs --------------------------------------------

def edit(path, status="completed", **kw):
    return {"type": "file_change", "status": status, "fileName": str(path), "changes": [], **kw}


def sh(command):
    return {"type": "command_execution", "status": "completed", "input": command, "exitCode": 0}


def t3_log(hubdb, turn, *items, tools=(), final=True, hidden=0):
    """A bridge log: a turn_item per item, progress lists of at most 2 tools (the bridge caps them too), the result."""
    out, shown = [{"event": "run_started"}], []

    def progress():
        out.append({"event": "progress", "tools": len(shown) + hidden, "items": shown[-2:]})
    for n, it in enumerate(items):
        it = {"id": f"i{n}", **it}
        out.append({"event": "turn_item", "item": it})
        shown.append({"id": it["id"], "kind": "command" if it["type"] == "command_execution" else "file_change"})
        progress()
    for n, name in enumerate(("t3-code.xmuse_done", *tools)):
        shown.append({"id": f"t{n}", "kind": "inspect" if name == "Read" else "tool", "tool": name})
        progress()
    if final:
        out.append({"ok": True, "runStatus": "completed",
                    "commands": sum(it["type"] == "command_execution" for it in items),
                    "fileChanges": sum(it["type"] == "file_change" for it in items)})
    runs = hubdb.parent / "runs"
    runs.mkdir(exist_ok=True)
    (runs / f"turn-{turn}.jsonl").write_text("".join(json.dumps(o) + "\n" for o in out), encoding="utf-8")


def t3_turn(conn, agent, turn, t0, t1=None):
    conn.execute("insert into turns(id, agent_id, adapter, state, started_at, ended_at) values(?,?,'t3_bridge',?,?,?)",
                 (turn, agent, "succeeded" if t1 else "running", t0, t1))
    conn.commit()


def both_changed(d, hubdb):
    """a1 (turn 1) and a2 (turn 2) overlap in time; both snapshots hold a change of a.txt and of b.txt."""
    conn = db.connect(hubdb)
    pre = snap(d)
    (d / "a.txt").write_text("a1\n", encoding="utf-8")
    (d / "b.txt").write_text("b1\n", encoding="utf-8")
    t3_turn(conn, "a1", 1, NOW - 10, NOW - 2)
    t3_turn(conn, "a2", 2, NOW - 9, NOW)
    assert overlap.record_turn_end(conn, cfg(), "a1", 1, d, pre, NOW - 10, NOW - 2) == []
    return conn, overlap.record_turn_end(conn, cfg(), "a2", 2, d, pre, NOW - 9, NOW)


TEST_RUN = "cd sub && PYTHONPATH=src python3 -m unittest test_x"


def test_13_concurrent_different_files_no_notice(repo, hubdb):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"), sh("ls"))
    t3_log(hubdb, 2, edit(d / "b.txt"), sh("/bin/bash -lc 'cat a.txt'"))
    conn, notes = both_changed(d, hubdb)
    assert notes == []
    assert conn.execute("select count(*) from messages").fetchone()[0] == 0


def test_workspace_setup_and_test_runs_do_not_claim_peer_edits(repo, hubdb):
    d, _ = repo
    setup = dict(sh("Preparing workspace"), id="turn-item:provider:x:native-item:workspace-preparation%3Arun")
    t3_log(hubdb, 1, edit(d / "a.txt"), sh("cd trial/a && python -m pytest -q -p no:cacheprovider tests"))
    t3_log(hubdb, 2, setup, edit(d / "b.txt"), sh("cd trial/a && python3 -m unittest test_render"),
           tools=("Read",))
    conn, notes = both_changed(d, hubdb)
    assert notes == []
    assert set(map(tuple, conn.execute("select turn_id, path from touched"))) == {(1, "a.txt"), (2, "b.txt")}


def test_14_concurrent_both_wrote_is_reported(repo, hubdb):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"))
    t3_log(hubdb, 2, edit(d / "x", changes=[{"path": str(d / "a.txt")}, {"path": str(d / "b.txt")}]))
    _, notes = both_changed(d, hubdb)
    assert len(notes) == 1 and "a.txt" in notes[0] and "并发改同一工作区" in notes[0]


@pytest.mark.parametrize("command", [
    "Preparing workspace", "cd sub && python -m pytest -q > a.txt", "python3 -m pytest --junitxml=a.txt",
    "cd sub && python3 -m unittest test_x && touch a.txt", "python -m unittest $(make)",
    TEST_RUN, "python3 -m pytest -p plugin", "echo x > a.txt", "echo x >a.txt", "sed -i s/a/b/ a.txt", "sed -n 'w a.txt' b.txt", "python3 gen.py",
    "python3 -c 'print(1)'", "cat b.txt && ./build.sh", "cat b.txt & make", "cat $(make)", "cat `make`", "cat b.txt\nmake",
    "git checkout a.txt", "git diff --output=a.txt", "python3 -m pytest --snapshot-update", "rg --pre ./x y",
    "PYTHONPATH=x make", "cat 'unclosed", ""])
def test_15_possible_shell_write_keeps_notice(repo, hubdb, command):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"), edit(d / "b.txt"))
    t3_log(hubdb, 2, sh(command))
    assert len(both_changed(d, hubdb)[1]) == 2


@pytest.mark.parametrize("kw", [
    {"final": False}, {"hidden": 1}, {"tools": ("subagent",)}, {"tools": ("mcp__fs__write",)}])
def test_16_incomplete_or_unknown_log_keeps_notice(repo, hubdb, kw):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"), edit(d / "b.txt"))
    t3_log(hubdb, 2, **kw)
    assert len(both_changed(d, hubdb)[1]) == 2


@pytest.mark.parametrize("item", [
    lambda d: edit(d / "a.txt", status="failed"), lambda d: edit("a.txt"), lambda d: edit("")])
def test_17_unclear_edit_keeps_notice(repo, hubdb, item):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"))
    t3_log(hubdb, 2, item(d))
    assert any("a.txt" in n for n in both_changed(d, hubdb)[1])


def test_18_no_log_or_no_known_writer_keeps_notice(repo, hubdb):
    d, _ = repo
    t3_log(hubdb, 2, sh("ls"))  # a2 wrote nothing, but nobody is known to have written: a1 has no log
    assert len(both_changed(d, hubdb)[1]) == 2


def test_18b_malformed_log_keeps_notice(repo, hubdb):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"), edit(d / "b.txt"))
    t3_log(hubdb, 2)
    f = hubdb.parent / "runs" / "turn-2.jsonl"
    f.write_text(json.dumps({"event": "progress", "tools": 1, "items": ["?"]}) + "\n" + f.read_text(encoding="utf-8"),
                 encoding="utf-8")
    assert len(both_changed(d, hubdb)[1]) == 2


def test_19_borrowed_touch_does_not_hide_or_blame_later(repo, hubdb):
    """a2's snapshot held a1's write of a.txt. When a3 edits a.txt afterwards the notice names a1, not a2."""
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"))
    t3_log(hubdb, 2, edit(d / "b.txt"))
    conn, notes = both_changed(d, hubdb)
    assert notes == []
    conn.execute("insert into agents(id, vendor, model, family, settings, token_digest, created_at)"
                 " values('a3', 'claude', 'm', 'claude', '{}', 'x', ?)", (NOW,))
    pre = snap(d)
    (d / "a.txt").write_text("a3\n", encoding="utf-8")
    t3_log(hubdb, 3, edit(d / "a.txt"))
    t3_turn(conn, "a3", 3, NOW + 1, NOW + 2)
    notes = overlap.record_turn_end(conn, cfg(), "a3", 3, d, pre, NOW + 1, NOW + 2)
    assert len(notes) == 1 and "a1（回合 1）" in notes[0] and "先后改了" in notes[0]


def test_20_writer_still_running_then_reports_real_overlap(repo, hubdb):
    """A turn that ends first is judged by the live log of the writer; the writer's own end still finds real overlaps."""
    d, _ = repo
    conn = db.connect(hubdb)
    pre = snap(d)
    for f in ("a.txt", "b.txt"):
        (d / f).write_text("new\n", encoding="utf-8")
    t3_turn(conn, "a1", 1, NOW - 10)
    t3_turn(conn, "a2", 2, NOW - 9, NOW - 5)
    t3_log(hubdb, 1, edit(d / "a.txt"), final=False)
    t3_log(hubdb, 2, edit(d / "b.txt"))
    assert overlap.record_turn_end(conn, cfg(), "a2", 2, d, pre, NOW - 9, NOW - 5) == []
    t3_log(hubdb, 1, edit(d / "a.txt"), edit(d / "b.txt"))
    conn.execute("update turns set ended_at=? where id=1", (NOW,))
    conn.commit()
    notes = overlap.record_turn_end(conn, cfg(), "a1", 1, d, pre, NOW - 10, NOW)
    assert len(notes) == 1 and "b.txt" in notes[0]


@pytest.mark.parametrize("fault", [
    "no_progress", "wrong_count", "boolean", "unknown", "wrong_kind", "bad_json", "relative", "rename",
])
def test_uncertain_attribution_keeps_both_paths(repo, hubdb, fault):
    d, _ = repo
    t3_log(hubdb, 1, edit(d / "a.txt"), edit(d / "b.txt"))
    t3_log(hubdb, 2, edit(d / "b.txt"))
    path = hubdb.parent / "runs" / "turn-2.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    if fault == "no_progress":
        events = [e for e in events if e.get("event") != "progress"]
    elif fault == "wrong_count":
        events[-1]["commands"] = 1
    elif fault == "boolean":
        events[2]["tools"] = True
    elif fault == "unknown":
        events[1]["item"]["type"] = "unknown"
    elif fault == "wrong_kind":
        events[2]["items"][0]["kind"] = "command"
    elif fault == "relative":
        events[1]["item"]["fileName"] = "sub/../a.txt"
    elif fault == "rename":
        events[1]["item"]["changes"] = [{"path": str(d / "b.txt"), "oldPath": str(d / "a.txt")}]
    prefix = "{broken\n" if fault == "bad_json" else ""
    path.write_text(prefix + "".join(json.dumps(e) + "\n" for e in events))
    assert len(both_changed(d, hubdb)[1]) == 2


def test_later_write_cannot_disown_earlier_touch(repo, hubdb):
    d, _ = repo
    conn = db.connect(hubdb)
    pre = snap(d)
    t3_turn(conn, "a1", 1, NOW - 10, NOW - 2)
    t3_turn(conn, "a2", 2, NOW - 9, NOW)
    t3_log(hubdb, 1, edit(d / "b.txt"))
    t3_log(hubdb, 2, final=False)
    (d / "a.txt").write_text("unattributed")
    overlap.record_turn_end(conn, cfg(), "a1", 1, d, pre, NOW - 10, NOW - 2)
    t3_log(hubdb, 2, edit(d / "a.txt"))
    (d / "a.txt").write_text("later")
    assert len(overlap.record_turn_end(conn, cfg(), "a2", 2, d, pre, NOW - 9, NOW)) == 1
