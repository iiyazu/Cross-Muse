"""Evidence on xmuse_done (contract XMUSE2-VIEW-API 8.5): checks against each vendor's turn log, the view fields and
the reviewer gate."""
import itertools
import json
from pathlib import Path

import pytest

from test_room import open_room, view
from xmuse import db, evidence, mail, tools

FIX = Path(__file__).parent / "fixtures"
FG = {"foreground": True}  # never woken by the hub: tests drive these members by hand
_n = itertools.count()


# ---- turn logs ------------------------------------------------------------------------------------------------

def mkdb(tmp_path):
    state = tmp_path / "state"
    (state / "runs").mkdir(parents=True)
    return db.init(state / "hub.db"), state


def mkturn(conn, state, adapter, lines, tid=1, started=100.0, session_id=None):
    conn.execute("insert into turns(id, agent_id, session_id, adapter, state, started_at) values(?,?,?,?,?,?)",
                 (tid, "a", session_id, adapter, "running", started))
    if lines is not None:
        (state / "runs" / f"turn-{tid}.jsonl").write_text(
            "".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines), encoding="utf-8")
    return db.row(conn.execute("select * from turns where id=?", (tid,)))


def fixture_lines(name):
    return [json.loads(x) for x in (FIX / name).open(encoding="utf-8")]


def verdict(tmp_path, adapter, lines, *items):
    conn, state = mkdb(tmp_path / f"v{next(_n)}")
    return evidence.check(conn, mkturn(conn, state, adapter, lines), list(items))


def ev(kind, ref, result=""):
    return {"kind": kind, "ref": ref, "result": result}


def c_use(i, name, **inp):
    return {"type": "assistant", "message": {"id": f"m{i}", "content": [
        {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}]}}


def c_res(i, text, err=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"t{i}", "content": text, "is_error": err}]}}


CLAUDE = [c_use(1, "Bash", command="python -m pytest -q tests/test_a.py"), c_res(1, "5 passed in 0.2s"),
          c_use(2, "Bash", command="pytest tests/test_b.py"), c_res(2, "Exit code 1\n2 failed, 3 passed", True),
          c_use(3, "Write", file_path="/ws/src/a.py"), c_res(3, "File created"),
          c_use(4, "Edit", file_path="/ws/src/denied.py"), c_res(4, "permission denied", True),
          c_use(5, "Read", file_path="/ws/src/read_only.py"), c_res(5, "x = 1")]


def test_claude_commands_tests_and_diffs(tmp_path):
    ok = lambda *items: verdict(tmp_path, "claude_resume", CLAUDE, *items)  # noqa: E731
    assert ok(ev("test", "python -m pytest -q tests/test_a.py", "passed")) == ("verified", [])
    # the whole line has to match, outer whitespace aside: neither a part of it nor other inner whitespace
    assert ok(ev("command", "  python -m pytest -q tests/test_a.py\n", "exit 0")) == ("verified", [])
    for part in ("pytest -q tests/test_a.py", "python  -m   pytest -q   tests/test_a.py"):
        assert "not run in this turn" in ok(ev("command", part, "exit 0"))[1][0]
    assert ok(ev("diff", "src/a.py")) == ("verified", [])
    assert ok(ev("diff", "/ws/src/a.py")) == ("verified", [])
    # a failing run is a problem when passing is claimed, and fine when the failure is what is reported
    st, problems = ok(ev("test", "pytest tests/test_b.py", "all passed"))
    assert st == "unverified" and "exited 1" in problems[0]
    assert ok(ev("test", "pytest tests/test_b.py", "2 failed")) == ("verified", [])
    assert ok(ev("test", "pytest tests/test_b.py", "exit 1")) == ("verified", [])
    st, problems = ok(ev("test", "python -m pytest -q tests/test_a.py", "exit 3"))
    assert st == "unverified" and "exited 0" in problems[0]
    # never ran / never written / written only by a call that failed / only read
    assert ok(ev("test", "pytest tests/test_c.py", "passed"))[0] == "unverified"
    assert "not run in this turn" in ok(ev("command", "make deploy"))[1][0]
    for path in ("src/b.py", "src/denied.py", "src/read_only.py"):
        assert "not written in this turn" in ok(ev("diff", path))[1][0]
    # all items must check out; the problems name each one that does not
    st, problems = ok(ev("diff", "src/a.py"), ev("diff", "src/b.py"), ev("test", "pytest nothing", "passed"))
    assert st == "unverified" and len(problems) == 2


def test_claude_real_recording(tmp_path):
    lines = fixture_lines("claude-code.jsonl")
    assert verdict(tmp_path, "claude_resume", lines, ev("diff", "calc.py")) == ("verified", [])
    assert verdict(tmp_path, "claude_resume", lines, ev("diff", "other.py"))[0] == "unverified"


def oc_tool(i, name, inp, text="", meta=None, error=False):
    def event(typ, **d):
        return {"type": typ, "data": {"sessionID": "s", "id": f"c{i}", **d}}
    end = event("session.tool.error", error={"message": text}) if error else event(
        "session.tool.success", content=[{"type": "text", "text": text}], metadata=meta or {})
    return [event("session.tool.input.started", name=name), event("session.tool.called", input=inp), end]


def test_opencode_events(tmp_path):
    lines = [*oc_tool(1, "shell", {"command": "pytest -q"}, "4 passed", {"exit": 0}),
             *oc_tool(2, "shell", {"command": "pytest -q tests/bad"}, "1 failed", {"exitCode": 1}),
             *oc_tool(3, "bash", {"command": "make lint"}, "lint ok"),
             *oc_tool(4, "bash", {"command": "make build"}, "3 errors found"),
             *oc_tool(5, "shell", {"command": "make dist"}, "boom", error=True),
             *oc_tool(6, "write", {"path": "/ws/new.py", "content": "x"}, "wrote"),
             *oc_tool(7, "apply_patch", {"patchText": "*** Begin Patch\n*** Update File: lib/p.py\n@@\n"}, "ok"),
             *oc_tool(8, "edit", {"path": "/ws/fail.py"}, "no match", error=True),
             {"type": "session.step.ended", "data": {"sessionID": "s", "files": ["via_step.py"]}},
             {"type": "server.connected", "data": {}}]
    ok = lambda *items: verdict(tmp_path, "opencode", lines, *items)  # noqa: E731
    assert ok(ev("test", "pytest -q", "passed")) == ("verified", [])
    assert ok(ev("test", "pytest -q tests/bad", "passed"))[0] == "unverified"
    assert ok(ev("test", "pytest -q tests/bad", "1 failed")) == ("verified", [])
    assert ok(ev("command", "make lint", "ok")) == ("verified", [])  # no exit code stated, no failure in the output
    assert "output shows failures" in ok(ev("command", "make build", "passed"))[1][0]
    assert "tool reported an error" in ok(ev("command", "make dist", "ok"))[1][0]
    for path in ("new.py", "lib/p.py", "via_step.py"):
        assert ok(ev("diff", path)) == ("verified", []), path
    assert ok(ev("diff", "fail.py"))[0] == "unverified"
    real = fixture_lines("oc-code.events.jsonl")
    assert verdict(tmp_path / "r", "opencode", real, ev("diff", "calc.py")) == ("verified", [])
    assert verdict(tmp_path / "r2", "opencode", real, ev("diff", "other.py"))[0] == "unverified"


def d_tool(i, tool, inp, result="", status="completed"):
    return [{"type": "tool_call", "callId": f"c{i}", "tool": tool, "input": inp},
            {"type": "tool_result", "callId": f"c{i}", "status": status, "result": result}]


def test_dsh_ndjson(tmp_path):
    lines = [{"type": "session", "sessionId": "x"},
             *d_tool(1, "pwsh", {"command": "python -m pytest -q"}, "6 passed in 1s"),
             *d_tool(2, "pwsh", {"command": "python -m pytest -q tests/x"}, "FAILED tests/x.py::t\n1 failed, 2 passed"),
             *d_tool(3, "pwsh", {"command": "node build.js"}, "build finished\nexit code 2"),
             *d_tool(4, "pwsh", {"command": "dir nope"}, "Error: sandbox refused", status="error"),
             *d_tool(5, "edit", {"file_path": "calc.py", "old_string": "a", "new_string": "b"}, "updated"),
             *d_tool(6, "write", {"file_path": "C:\\ws\\out\\r.txt", "content": "r"}, "written"),
             *d_tool(7, "edit", {"file_path": "locked.py"}, "Error: access denied", status="error")]
    ok = lambda *items: verdict(tmp_path, "dsh", lines, *items)  # noqa: E731
    assert ok(ev("test", "python -m pytest -q", "passed")) == ("verified", [])
    assert ok(ev("test", "python -m pytest -q tests/x", "passed"))[0] == "unverified"  # failures in the output
    assert ok(ev("test", "python -m pytest -q tests/x", "1 failed")) == ("verified", [])
    assert "exited 2" in ok(ev("command", "node build.js", "ok"))[1][0]
    assert "tool reported an error" in ok(ev("command", "dir nope", "ok"))[1][0]
    assert ok(ev("diff", "calc.py")) == ("verified", [])
    assert ok(ev("diff", "out/r.txt")) == ("verified", [])  # Windows backslashes
    assert ok(ev("diff", "locked.py"))[0] == "unverified"
    assert verdict(tmp_path / "r", "dsh", fixture_lines("dsh-code.jsonl"), ev("diff", "calc.py")) == ("verified", [])


def test_wsl_and_windows_spell_one_file(tmp_path):
    lines = [c_use(1, "Write", file_path="C:\\Users\\me\\ws\\a.py"), c_res(1, "ok")]
    assert verdict(tmp_path, "claude_resume", lines, ev("diff", "/mnt/c/Users/me/ws/a.py")) == ("verified", [])


def test_claim_reading():
    c = evidence._claim
    assert c("passed") == c("3 passed, 0 failed") == c("all green") == "pass"
    assert c("exit 0") == 0 and c("exited with code 2") == 2 and c("exit status: 1") == 1
    assert c("2 failed, 5 passed") == c("failed") == c("errors") == "fail"
    assert c("all passed after I fixed the failing case") == "pass"
    assert c("") is None and c("printed the version") is None


def test_transcript_unavailable(tmp_path):
    conn, state = mkdb(tmp_path)
    items = [ev("test", "pytest", "passed")]
    unavailable = ("unverified", ["transcript unavailable"])
    assert evidence.check(conn, mkturn(conn, state, "claude_resume", None), items) == unavailable  # no log written
    assert evidence.check(conn, mkturn(conn, state, "dsh", [], tid=2), items) == unavailable  # empty log
    assert evidence.check(conn, mkturn(conn, state, "dsh", ["not json", "[1]"], tid=3), items) == unavailable
    assert evidence.check(conn, mkturn(conn, state, "carrier-pigeon", [{"type": "x"}], tid=4), items) == unavailable
    assert evidence.check(conn, None, items) == unavailable  # no turn: a polled desktop or foreground member
    # a log that is there but does not show the command is a different thing: the claim is false
    st, problems = evidence.check(conn, mkturn(conn, state, "claude_resume", [{"type": "system"}], tid=5), items)
    assert st == "unverified" and "not run in this turn" in problems[0]


def test_claude_tui_turn_reads_the_session_transcript_from_its_start(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    proj = home / ".claude" / "projects" / "-ws"
    proj.mkdir(parents=True)
    old, new = "2026-10-12T10:00:00.000Z", "2026-10-12T10:05:00.000Z"
    lines = [{**c_use(1, "Bash", command="pytest old"), "timestamp": old}, {**c_res(1, "1 passed"), "timestamp": old},
             {**c_use(2, "Bash", command="pytest new"), "timestamp": new}, {**c_res(2, "2 passed"), "timestamp": new}]
    (proj / "SESS.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    conn, state = mkdb(tmp_path)
    sid = conn.execute("insert into sessions(agent_id, vendor_session, origin, created_at) values('a','SESS','tui',1)"
                       ).lastrowid
    started = evidence.datetime.fromisoformat("2026-10-12T10:03:00+00:00").timestamp()
    turn = mkturn(conn, state, "claude_channel", None, started=started, session_id=sid)
    assert evidence.check(conn, turn, [ev("test", "pytest new", "passed")]) == ("verified", [])
    assert evidence.check(conn, turn, [ev("test", "pytest old", "passed")])[0] == "unverified"  # an earlier turn's
    conn.execute("update sessions set vendor_session='GONE'")
    assert evidence.check(conn, turn, [ev("test", "pytest new")]) == ("unverified", ["transcript unavailable"])


# ---- schema, storage, view ------------------------------------------------------------------------------------

def test_done_schema_takes_evidence():
    props = tools.BY_NAME["xmuse_done"]["inputSchema"]["properties"]
    assert props["evidence"]["items"]["properties"]["kind"]["enum"] == ["test", "diff", "command"]
    good = {"summary": "s", "next": "none", "evidence": [{"kind": "test", "ref": "pytest", "result": "passed"}]}
    assert tools.validate("xmuse_done", good) == good
    for bad, msg in (({"kind": "lint", "ref": "x"}, "must be one of: test, diff, command"),
                     ({"kind": "test"}, "missing: ref"), ({"kind": "test", "ref": "x", "why": "y"}, "unknown fields: why")):
        with pytest.raises(tools.ToolError, match=msg):
            tools.validate("xmuse_done", {"summary": "s", "next": "none", "evidence": [bad]})
    plain = {t["name"]: t for t in tools.tools_for({"info_layer": "off"})}
    assert "evidence" in plain["xmuse_done"]["inputSchema"]["properties"]


def test_old_database_gets_the_evidence_table(tmp_path):
    conn, state = mkdb(tmp_path)
    conn.execute("drop table evidence")
    conn.close()
    conn = db.init(state / "hub.db")
    assert evidence.status(conn, 1) == ("none", [])


def running_turn(h, agent, adapter="claude_resume", lines=None):
    """A turn the hub believes is running, with the run log an adapter would have written for it."""
    with db.tx(h.conn()) as c:
        tid = c.execute("insert into turns(agent_id, adapter, state, started_at) values(?,?,?,?)",
                        (agent, adapter, "running", db.now())).lastrowid
    (h.state / "runs").mkdir(exist_ok=True)
    if lines is not None:
        (h.state / "runs" / f"turn-{tid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines),
                                                            encoding="utf-8")
    return tid


def done(h, agent, **kw):
    out = h.tool(agent, "xmuse_done", **{"summary": "finished", "next": "none", **kw})
    assert "result" in out, out
    return out["result"]


def test_done_records_the_check_and_the_view_shows_it(make):
    h = make([("dev", "dsh", FG)])
    running_turn(h, "dev", lines=CLAUDE)
    out = done(h, "dev", evidence=[{"kind": "test", "ref": "python -m pytest -q tests/test_a.py", "result": "passed"},
                                   {"kind": "diff", "ref": "src/a.py"}])
    assert out["evidence_status"] == "verified" and out["evidence_problems"] == []
    mid = h.q("select id from messages where kind='done'")[0]["id"]
    conn = h.conn()
    assert evidence.status(conn, mid) == ("verified", [])
    assert [e["ref"] for e in evidence.items(conn, mid)] == ["python -m pytest -q tests/test_a.py", "src/a.py"]
    # the second turn lies
    with db.tx(conn):
        conn.execute("update turns set state='succeeded'")
    running_turn(h, "dev", lines=CLAUDE)
    done(h, "dev", summary="again", evidence=[{"kind": "test", "ref": "pytest tests/test_b.py", "result": "passed"},
                                              {"kind": "command", "ref": "pytest tests/test_b.py", "result": "exit 0"}])
    with db.tx(conn):  # one final done per turn: the third report is a turn of its own
        conn.execute("update turns set state='succeeded'")
    running_turn(h, "dev", lines=CLAUDE)
    done(h, "dev", summary="nothing to show")
    bad, none = [r["id"] for r in h.q("select id from messages where kind='done' order by id")][1:]
    st, problems = evidence.status(conn, bad)
    assert st == "unverified" and len(problems) == 2 and evidence.status(conn, none) == ("none", [])
    st, v = view(h, open_room(h)["operator_token"])
    assert st == 200, v
    got ={t["id"]: t for t in v["timeline"] if t["kind"] == "done"}
    assert got[mid]["evidence_status"] == "verified" and got[mid]["evidence_problems"] == []
    assert got[bad]["evidence_status"] == "unverified" and got[bad]["evidence_problems"] == problems
    assert got[none]["evidence_status"] == "none" and got[none]["evidence_problems"] == []
    assert all("evidence_status" not in t for t in v["timeline"] if t["kind"] != "done")


def test_done_without_a_readable_log_is_unverified_not_refused(make):
    h = make([("dev", "dsh", FG)])
    out = done(h, "dev", evidence=[{"kind": "command", "ref": "make", "result": "ok"}])  # no turn at all
    assert (out["evidence_status"], out["evidence_problems"]) == ("unverified", ["transcript unavailable"])
    running_turn(h, "dev", adapter="dsh")  # a turn whose log was never written
    out = done(h, "dev", summary="two", evidence=[{"kind": "command", "ref": "make", "result": "ok"}])
    assert out["evidence_problems"] == ["transcript unavailable"]
    mid = h.q("select max(id) m from messages where kind='done'")[0]["m"]
    assert evidence.status(h.conn(), mid) == ("unverified", ["transcript unavailable"])


def test_claude_turn_log_is_readable_while_the_turn_runs(make):
    """claude_resume flushes each stream line, so the done call inside the turn sees the earlier tool calls."""
    h = make()
    h.plan_claude({"as": "claude-1", "fixture": "claude-evidence.jsonl", "pause": 0.5, "calls": [
        ["xmuse_done", {"summary": "built", "next": "none", "evidence": [
            {"kind": "test", "ref": "cd /ws && python -m pytest -q tests/test_x.py", "result": "3 passed"},
            {"kind": "diff", "ref": "src/feature.py"}]}]]})
    h.send("claude-1", "build the feature")
    h.wait_quiet()
    mid = h.q("select id from messages where kind='done'")[0]["id"]
    assert evidence.status(h.conn(), mid) == ("verified", [])
    assert h.q("select state from turns")[0]["state"] == "succeeded"


# ---- reviewer gate --------------------------------------------------------------------------------------------

def roster(h, **roles):
    with db.tx(h.conn()) as c:
        for aid, role in roles.items():
            c.execute("update agents set role=? where id=?", (role, aid))


def handoffs(h):
    return h.q("select m.*, d.recipient, d.wake from messages m join deliveries d on d.message_id=m.id"
               " where m.sender='hub' and m.kind='handoff'")


def test_done_next_none_goes_to_the_reviewer(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    running_turn(h, "dev", lines=CLAUDE)
    out = done(h, "dev", summary="added a.py", evidence=[{"kind": "diff", "ref": "src/a.py", "result": "created"}])
    assert out["review"] == "rev"
    [m] = handoffs(h)
    assert (m["recipient"], m["wake"], m["thread_id"]) == ("rev", 1, "dm:hub+rev")
    assert m["body"].startswith("REVIEW REQUEST")
    done_id = h.q("select id from messages where kind='done'")[0]["id"]
    for needle in (f"#{done_id}", "dev", "added a.py", "diff src/a.py -> created", "xmuse_done"):
        assert needle in m["body"], needle
    assert json.loads(m["why"])["what"].startswith("Review dev's")
    [e] = h.q("select * from entries where kind='assignment'")
    assert (e["assignee"], e["author"]) == ("rev", "hub")
    assert h.tool("rev", "xmuse_inbox")["result"][0]["body"].startswith("REVIEW REQUEST")


def test_an_unverified_claim_is_relabelled_blocked_and_not_reviewed(make):
    # integration of 8.4 and 8.5: a claim the turn log does not back makes the hub relabel the done blocked, and
    # only finished (completed) work goes to the reviewer
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    running_turn(h, "dev", lines=CLAUDE)
    out = done(h, "dev", summary="added a.py", evidence=[{"kind": "diff", "ref": "src/a.py", "result": "created"},
                                                       {"kind": "test", "ref": "pytest tests/test_b.py", "result": "passed"}])
    assert (out["evidence_status"], out["outcome"], out["outcome_by"]) == ("unverified", "blocked", "hub")
    assert "exited 1" in out["outcome_reason"]
    assert "review" not in out and not handoffs(h)


def test_correct_command_reference_before_final_receipt(make):
    h = make([("dev", "dsh", FG)])
    cmd = "cd app && pytest -q"
    running_turn(h, "dev", "t3_bridge", [t3_cmd(cmd, "", 0)])
    err = h.tool("dev", "xmuse_done", summary="ok", next="none",
                 evidence=[ev("test", "pytest -q", "passed")])["error"]
    assert err["code"] == "invalid_arguments" and "exact full command" in err["message"]
    assert not h.q("select id from messages where kind='done'")
    assert done(h, "dev", evidence=[ev("test", cmd, "passed")])["evidence_status"] == "verified"


def test_no_transcript_does_not_relabel(make):
    # a polled member has no turn log: "transcript unavailable" is not counted against it
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    out = done(h, "dev", summary="ran it", evidence=[{"kind": "test", "ref": "pytest", "result": "passed"}])
    assert out["evidence_status"] == "unverified" and "outcome" not in out
    assert out["review"] == "rev"


def test_the_reviewers_own_done_ends_the_chain(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    assert done(h, "dev")["review"] == "rev"
    assert "review" not in done(h, "rev", summary="looks good")
    assert len(handoffs(h)) == 1  # nobody reviews the reviewer
    assert "review" not in done(h, "dev", summary="handing over", next="rev")  # only a finished task is reviewed
    assert len(handoffs(h)) == 1


def test_no_reviewer_no_review(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    assert "review" not in done(h, "dev")
    roster(h, dev="reviewer")  # the only reviewer is the one who finished
    assert "review" not in done(h, "dev")
    roster(h, dev="", rev="Reviewer ")
    with db.tx(h.conn()) as c:
        c.execute("update agents set removed=1 where id='rev'")  # a removed member reviews nothing
    assert "review" not in done(h, "dev")
    assert handoffs(h) == []


def test_review_gate_off_changes_nothing(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)], review_gate=False)
    roster(h, rev="reviewer")
    before = h.q("select count(*) n from messages")[0]["n"]
    out = done(h, "dev")
    assert out.pop("note").startswith("Recorded.") and out == {"recorded": True, "thread": "dm:dev+human"}
    assert h.q("select count(*) n from messages")[0]["n"] == before + 1 and handoffs(h) == []
    assert h.q("select count(*) n from entries")[0]["n"] == 0


def test_the_smallest_id_reviews(make):
    h = make([("dev", "dsh", FG), ("rev-b", "dsh", FG), ("rev-a", "dsh", FG)])
    roster(h, **{"rev-b": "reviewer", "rev-a": "reviewer"})
    assert done(h, "dev")["review"] == "rev-a"


def test_info_layer_off_skips_the_gate(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)], info_layer="off")
    roster(h, rev="reviewer")
    assert "review" not in done(h, "dev")  # plain messages only: a handoff is not allowed there


def test_work_without_a_turn_is_reviewed_and_one_done_gets_one_handoff(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    conn, cfg = h.conn(), h.hub.cfg
    out = mail.done(conn, "dev", "same", "none", cfg=cfg)
    assert out["review"] == "rev"
    mid = h.q("select id from messages where kind='done'")[0]["id"]
    again = mail.send(conn, cfg, "hub", "rev", "x", "handoff", why={k: "y" for k in tools.WHY_FIELDS},
                      idem=f"review:{mid}")
    assert again["duplicate"] is True and len(handoffs(h)) == 1


def test_reviewer_is_woken_by_the_hub_when_it_runs_in_the_background(make):
    h = make([("dev", "dsh", FG), ("rev", "claude")])
    roster(h, rev="reviewer")
    h.plan_claude({"as": "rev", "calls": [["xmuse_done", {"summary": "approved", "next": "none"}]]})
    done(h, "dev")
    h.wait_quiet()
    [t] = h.turns()
    assert t["agent_id"] == "rev" and t["state"] == "succeeded"
    assert "REVIEW REQUEST" in h.claude_calls()[0]["prompt"]
    assert len(handoffs(h)) == 1  # the reviewer's done did not start another review


def test_zero_count_failure_lines_are_not_failures():
    # dev room 10-12: dsh's log of node --test has no exit code and ends with "ℹ fail 0"; that run passed
    from xmuse.evidence import Call, _mismatch
    it = {"kind": "test", "ref": "npm test", "result": "pass 34 / fail 0"}
    for out in ("ℹ tests 34\nℹ pass 34\nℹ fail 0\n", "Tests: 12 passed, 0 failed", "failures: 0, errors: 0"):
        assert _mismatch(Call("shell", "npm test", None, False, out), it) is None, out
    for out in ("ℹ tests 34\nℹ pass 33\nℹ fail 1\n", "FAIL src/a.test.js", "1 failed, 11 passed"):
        assert _mismatch(Call("shell", "npm test", None, False, out), it), out


def test_t3_bridge_events(tmp_path):
    lines = [
        {"event": "run_started", "threadId": "xmuse-c1-t1", "runId": "r1"},
        {"event": "turn_item", "item": {"id": "c1", "type": "command_execution", "status": "completed",
                                        "input": "python -m pytest -q tests/test_a.py", "output": "3 passed",
                                        "exitCode": 0, "outputIndicatesFailure": False}},
        {"event": "turn_item", "item": {"id": "c2", "type": "command_execution", "status": "completed",
                                        "input": "pytest tests/bad.py", "output": "1 failed",
                                        "exitCode": 1, "outputIndicatesFailure": True}},
        {"event": "turn_item", "item": {"id": "c3", "type": "command_execution", "status": "completed",
                                        "input": "make lint", "output": "lint err",
                                        "exitCode": None, "outputIndicatesFailure": True}},
        {"event": "turn_item", "item": {"id": "c4", "type": "command_execution", "status": "completed",
                                        "input": "pytest tests/withheld.py", "output": "",
                                        "outputOmitted": True, "exitCode": None, "outputIndicatesFailure": False}},
        {"event": "turn_item", "item": {"id": "c5", "type": "command_execution", "status": "completed",
                                        "input": "pytest tests/tail.py | tail", "output": "3 failed, 1 passed",
                                        "outputOmitted": False, "exitCode": None, "outputIndicatesFailure": False}},
        {"event": "turn_item", "item": {"id": "f1", "type": "file_change", "status": "completed",
                                        "fileName": "src/a.py",
                                        "changes": [{"operation": "update", "path": "src/a.py"},
                                                    {"operation": "create", "path": "src/b.py"}]}},
        {"event": "turn_item", "item": {"id": "f2", "type": "file_change", "status": "completed",
                                        "fileName": "src/fallback.py", "changes": []}},
        {"event": "turn_item", "item": {"id": "f3", "type": "file_change", "status": "failed",
                                        "fileName": "src/denied.py", "changes": []}},
    ]
    ok = lambda *items: verdict(tmp_path, "t3_bridge", lines, *items)  # noqa: E731
    assert ok(ev("test", "python -m pytest -q tests/test_a.py", "passed")) == ("verified", [])
    assert ok(ev("test", "pytest tests/bad.py", "passed"))[0] == "unverified"
    assert ok(ev("test", "pytest tests/bad.py", "exit 1")) == ("verified", [])
    assert "tool reported an error" in ok(ev("command", "make lint", "ok"))[1][0]
    assert "missing or truncated" in ok(ev("test", "pytest tests/withheld.py", "passed"))[1][0]
    assert "output shows failures" in ok(ev("test", "pytest tests/tail.py | tail", "passed"))[1][0]
    for path in ("src/a.py", "src/b.py", "src/fallback.py"):
        assert ok(ev("diff", path)) == ("verified", []), path
    assert "not written in this turn" in ok(ev("diff", "src/denied.py"))[1][0]
    # run_started alone yields an empty call list (not transcript unavailable)
    st, probs = verdict(tmp_path, "t3_bridge", [{"event": "run_started", "threadId": "t", "runId": "r"}],
                        ev("test", "pytest", "passed"))
    assert st == "unverified" and "not run in this turn" in probs[0]


def test_review_gate_skips_when_reviewer_already_reviewed_chain(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    conn = h.conn()
    # Peer-initiated review on one chain: dev hands off to rev, rev explicitly accepts (done next=none),
    # dev wraps up with done(next=none) without running writes or shell commands.
    first = h.send("dev", "implement hello.py")
    chain_id = h.q("select chain_id from messages where id=?", first["id"])[0]["chain_id"]
    with db.tx(conn):
        t1 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                          ("dev", chain_id, "t3_bridge", "running", db.now())).lastrowid
    h.tool("dev", "xmuse_send", to="rev", body="please review hello.py", kind="handoff",
           why={"what": "hello.py", "why": "requested", "tradeoff": "none", "open_questions": "none",
                "next_action": "review"})
    done(h, "dev", summary="handed off", next="rev")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t1))
        t2 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                          ("rev", chain_id, "t3_bridge", "running", db.now())).lastrowid
    h.tool("rev", "xmuse_send", to="dev", body="Approved: looks good.")
    done(h, "rev", summary="approved", next="none")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t2))
        t3 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                          ("dev", chain_id, "t3_bridge", "running", db.now())).lastrowid
    (h.state / "runs").mkdir(exist_ok=True)
    (h.state / "runs" / f"turn-{t3}.jsonl").write_text(
        json.dumps({"event": "run_started", "threadId": "t", "runId": "r3"}) + "\n", encoding="utf-8")
    out = done(h, "dev", summary="all done after approval", next="none")
    assert "review" not in out and handoffs(h) == []


def test_review_gate_does_not_skip_on_rejection_shell_edit_or_missing_log(make):
    # (a) Reviewer rejects without done(next=none); dev calls done(next=none) without writes -> must review
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    conn = h.conn()
    first = h.send("dev", "implement hello.py")
    chain = h.q("select chain_id from messages where id=?", first["id"])[0]["chain_id"]
    with db.tx(conn):
        t_rev = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                             ("rev", chain, "t3_bridge", "running", db.now())).lastrowid
    h.tool("rev", "xmuse_send", to="dev", body="REJECT: line 2 is wrong, please fix.")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t_rev))
        t_dev = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                             ("dev", chain, "t3_bridge", "running", db.now())).lastrowid
    (h.state / "runs").mkdir(exist_ok=True)
    (h.state / "runs" / f"turn-{t_dev}.jsonl").write_text(
        json.dumps({"event": "run_started", "threadId": "t", "runId": "r"}) + "\n", encoding="utf-8")
    out = done(h, "dev", summary="I think it is fine", next="none")
    assert out["review"] == "rev" and len(handoffs(h)) == 1

    # (b) Reviewer accepts with done(next=none), then dev edits via shell (`sed -i`) -> must re-review
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t_dev))
        t_rev2 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                              ("rev", chain, "t3_bridge", "running", db.now())).lastrowid
    done(h, "rev", summary="accepted", next="none")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t_rev2))
        t_sh = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                            ("dev", chain, "t3_bridge", "running", db.now())).lastrowid
    (h.state / "runs" / f"turn-{t_sh}.jsonl").write_text("\n".join([
        json.dumps({"event": "run_started", "threadId": "t", "runId": "r2"}),
        json.dumps({"event": "turn_item", "item": {"id": "c", "type": "command_execution", "status": "completed",
                                                   "input": "sed -i 's/a/b/' hello.py", "output": "", "exitCode": 0}}),
    ]) + "\n", encoding="utf-8")
    out2 = done(h, "dev", summary="tweaked via sed", next="none")
    assert out2["review"] == "rev" and len(handoffs(h)) == 2

    # (c) Reviewer accepts with done(next=none), foreground dev has no turn log -> must re-review
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t_sh))
        t_rev3 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                              ("rev", chain, "dsh", "running", db.now())).lastrowid
    done(h, "rev", summary="accepted again", next="none")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t_rev3))
        conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                     ("dev", chain, "dsh", "running", db.now()))
    out3 = done(h, "dev", summary="no log available", next="none")
    assert out3["review"] == "rev" and len(handoffs(h)) == 3


def test_review_gate_rereviews_when_code_changes_after_feedback(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    conn = h.conn()
    first = h.send("dev", "implement hello.py")
    chain_id = h.q("select chain_id from messages where id=?", first["id"])[0]["chain_id"]
    with db.tx(conn):
        t_rev = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                             ("rev", chain_id, "t3_bridge", "running", db.now())).lastrowid
    h.tool("rev", "xmuse_send", to="dev", body="Bug on line 2, please fix.")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t_rev))
        t_fix = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                             ("dev", chain_id, "t3_bridge", "running", db.now())).lastrowid
    (h.state / "runs").mkdir(exist_ok=True)
    (h.state / "runs" / f"turn-{t_fix}.jsonl").write_text("\n".join([
        json.dumps({"event": "run_started", "threadId": "t", "runId": "r_fix"}),
        json.dumps({"event": "turn_item", "item": {"id": "f1", "type": "file_change", "status": "completed",
                                                   "fileName": "hello.py", "changes": []}}),
    ]) + "\n", encoding="utf-8")
    out = done(h, "dev", summary="fixed bug", next="none")
    assert out["review"] == "rev" and len(handoffs(h)) == 1


def test_review_gate_rereviews_foreground_agent_after_hub_review_rejection(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    conn = h.conn()
    first = h.send("dev", "build it")
    chain_id = h.q("select chain_id from messages where id=?", first["id"])[0]["chain_id"]
    with db.tx(conn):
        t1 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                          ("dev", chain_id, "dsh", "running", db.now())).lastrowid
    out1 = done(h, "dev", summary="first pass", next="none")
    assert out1["review"] == "rev" and len(handoffs(h)) == 1
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t1))
        t2 = conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                          ("rev", chain_id, "dsh", "running", db.now())).lastrowid
    h.tool("rev", "xmuse_send", to="dev", body="Needs error handling.")
    with db.tx(conn):
        conn.execute("update turns set state='succeeded', ended_at=? where id=?", (db.now(), t2))
        conn.execute("insert into turns(agent_id, chain_id, adapter, state, started_at) values(?,?,?,?,?)",
                     ("dev", chain_id, "dsh", "running", db.now()))
    out2 = done(h, "dev", summary="added error handling", next="none")
    assert out2["review"] == "rev" and len(handoffs(h)) == 2


def test_t3_partial_command_output_does_not_back_a_pass_claim(tmp_path):
    def item(**kw):
        return {"event": "turn_item", "item": {"id": "c", "type": "command_execution", "status": "completed",
                                               "input": "pytest -q", "exitCode": None, **kw}}

    def ok(line, result):
        return verdict(tmp_path, "t3_bridge", [line], ev("test", "pytest -q", result))

    cut = "\n… output truncated for transport"  # T3 keeps the head of a long output, then this marker
    st, probs = ok(item(output="", outputOmitted=True), "passed")  # withheld, and the bridge could not fetch it
    assert st == "unverified" and "missing or truncated" in probs[0]
    st, probs = ok(item(output="collected 900 items" + cut, outputTruncated=True), "passed")  # summary cut off
    assert st == "unverified" and "missing or truncated" in probs[0]
    st, probs = ok(item(output="3 failed" + cut, outputTruncated=True), "passed")  # failures in the head still count
    assert st == "unverified" and "output shows failures" in probs[0]
    assert ok(item(output="5 passed"), "passed") == ("verified", [])  # fetched in full
    assert ok(item(output="x" + cut, outputTruncated=True, exitCode=0), "passed") == ("verified", [])  # exit known


# ---- what counts as proof, and corrections before the done is recorded ----------------------------------------------

def t3_cmd(cmd, output="", exit=None, **kw):
    return {"event": "turn_item", "item": {"id": f"c{next(_n)}", "type": "command_execution", "status": "completed",
                                           "input": cmd, "output": output, "exitCode": exit, **kw}}


def test_only_the_last_run_of_the_exact_command_counts(tmp_path):
    def ok(lines, *items):
        return verdict(tmp_path, "t3_bridge", lines, *items)
    passed, failed = t3_cmd("pytest -q", "3 passed", 0), t3_cmd("pytest -q", "1 failed", 1)
    assert ok([failed, passed], ev("test", "pytest -q", "passed")) == ("verified", [])
    st, problems = ok([passed, failed], ev("test", "pytest -q", "passed"))  # an earlier pass does not outweigh it
    assert st == "unverified" and "exited 1" in problems[0] and evidence.contradicted(problems)
    for imposter in ("echo 'pytest -q'", "echo pytest -q; echo 3 passed", "pytest -q tests/one.py", "pytest -q || true"):
        st, problems = ok([t3_cmd(imposter, "3 passed", 0)], ev("test", "pytest -q", "passed"))
        assert st == "unverified" and "not run in this turn" in problems[0] and evidence.contradicted(problems), imposter
    st, problems = ok([failed], ev("test", "pytest -q"))  # no result claimed: evidence still backs a success
    assert st == "unverified" and evidence.contradicted(problems)


@pytest.mark.parametrize("ran", [
    "/bin/bash -lc 'pytest -q'", '/bin/bash -lc "pytest -q"', "bash -c 'pytest -q'", "/usr/bin/zsh -lc 'pytest -q'",
    " pytest -q "])
def test_known_shell_wrappers_are_the_same_command(tmp_path, ran):
    assert verdict(tmp_path, "t3_bridge", [t3_cmd(ran, "", 0)], ev("test", "pytest -q", "exit 0")) == ("verified", [])


def test_wrappers_keep_the_arguments_and_whitespace_inside_quotes(tmp_path):
    ref = "grep -Fx 'unit  = ms' report.md"
    wrapped = "/bin/bash -lc \"grep -Fx 'unit  = ms' report.md\""  # as Codex shows a command with single quotes
    dollar = '/bin/bash -lc "test \\"\\$HOME\\" != \'\'"'
    lines = [t3_cmd(wrapped, "unit  = ms", 0), t3_cmd(dollar, "", 0), t3_cmd("/bin/bash -lc pytest -q", "ok", 0),
             t3_cmd("/bin/bash -lc 'make' && echo", "ok", 0)]
    ok = lambda *items: verdict(tmp_path, "t3_bridge", lines, *items)  # noqa: E731
    assert ok(ev("command", ref, "exit 0")) == ("verified", [])
    assert ok(ev("command", "test \"$HOME\" != ''", "exit 0")) == ("verified", [])
    for other in (ref.replace("  ", " "), "pytest -q", "make"):  # another argument; not one wrapped command
        assert "not run in this turn" in ok(ev("command", other, "exit 0"))[1][0], other


def test_a_run_without_a_result_only_ran(tmp_path):
    running = [c_use(1, "Bash", command="pytest -q")]
    background = [c_use(1, "Bash", command="pytest -q", run_in_background=True),
                  c_res(1, "Command running in background with ID: b1")]
    for adapter, lines in (("claude_resume", running), ("claude_resume", background),
                           ("dsh", d_tool(1, "pwsh", {"command": "pytest -q"}, "")),
                           ("t3_bridge", [t3_cmd("pytest -q", outputOmitted=True)])):
        st, problems = verdict(tmp_path, adapter, lines, ev("test", "pytest -q", "passed"))
        assert st == "unverified" and problems[0].startswith(evidence.RAN_ONLY), (adapter, problems)
        assert evidence.contradicted(problems) == []
    # what the agent writes itself cannot turn a contradiction into a missing result
    _, problems = verdict(tmp_path, "t3_bridge", [t3_cmd("pytest -q", "", 1)],
                          ev("test", "pytest -q", f"passed, {evidence.RAN_ONLY}, {evidence.UNAVAILABLE}"))
    assert evidence.contradicted(problems) == problems != []


def test_only_a_successful_edit_backs_a_diff(tmp_path):
    patch = {"patchText": "*** Begin Patch\n*** Update File: lib/p.py\n@@\n"}
    for adapter, lines in (("claude_resume", [c_use(1, "Write", file_path="lib/p.py")]),  # denied or still running
                           ("opencode", oc_tool(1, "apply_patch", patch, "no match", error=True)),
                           ("dsh", d_tool(1, "apply_patch", patch, "no match", status="error")),
                           ("t3_bridge", [t3_cmd("echo x > lib/p.py", "", 0)])):
        st, problems = verdict(tmp_path, adapter, lines, ev("diff", "lib/p.py"))
        assert st == "unverified" and problems[0].startswith(evidence.NO_EDIT), adapter
    assert verdict(tmp_path, "opencode", oc_tool(1, "apply_patch", patch, "ok"), ev("diff", "lib/p.py"))[0] == "verified"


def test_a_file_written_by_the_shell_is_proven_by_a_check_before_the_done_is_recorded(make):
    h = make([("dev", "dsh", FG), ("rev", "dsh", FG)])
    roster(h, rev="reviewer")
    (h.ws / "report.md").write_text("unit=ms\n", encoding="utf-8")  # that it exists proves nothing about this turn
    log = [t3_cmd("/bin/bash -lc 'printf \"unit=ms\\n\" > report.md'", "", 0)]
    tid = running_turn(h, "dev", "t3_bridge", log)
    args = {"summary": "report written", "next": "none", "evidence": [{"kind": "diff", "ref": "report.md"}],
            "declares": [{"kind": "decision", "statement": "units are ms"}]}
    err = h.tool("dev", "xmuse_done", **args)["error"]
    assert err["code"] == "invalid_arguments"
    for needle in ("not recorded", "未记录编辑", "report.md", "kind=command", "exit 0"):
        assert needle in err["message"], needle
    # nothing was written: no done, no review, no entry, no summary, and the final done is still free
    assert h.q("select 1 from messages where sender='dev'") == [] and handoffs(h) == []
    assert h.q("select 1 from entries") == [] and h.q("select 1 from evidence") == []
    assert h.q("select summary from turns where id=?", tid) == [{"summary": None}]
    check = "grep -Fx unit=ms report.md"
    with (h.state / "runs" / f"turn-{tid}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(t3_cmd(f"/bin/bash -lc '{check}'", "unit=ms", 0)) + "\n")
    args = {**args, "declares": [], "evidence": [{"kind": "command", "ref": check, "result": "exit 0"}]}
    out = done(h, "dev", **args)
    assert out["evidence_status"] == "verified" and out["review"] == "rev" and "duplicate" not in out
    assert done(h, "dev", **args)["duplicate"] is True
    assert len(h.q("select 1 from messages where sender='dev' and kind='done'")) == 1 and len(handoffs(h)) == 1


def test_a_run_without_a_result_is_neither_verified_nor_blocked(make):
    h = make([("dev", "dsh", FG)])
    running_turn(h, "dev", "t3_bridge", [t3_cmd("pytest -q", outputOmitted=True)])
    out = done(h, "dev", evidence=[{"kind": "test", "ref": "pytest -q", "result": "passed"}])
    assert out["evidence_status"] == "unverified" and "outcome" not in out and "not an error" in out["note"]
    assert h.q("select outcome from messages where kind='done'") == [{"outcome": "completed"}]
