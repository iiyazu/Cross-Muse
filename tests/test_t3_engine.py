"""The t3 vendor (form 1b): T3 Code runs the member, the hub schedules it, one bridge call per turn.

The bridge is faked (tests/fakes/fake_t3_bridge.py, run with this Python in place of Node): it answers like
xmuse-bridge.ts and can call xmuse tools as the member."""
import json
import sys
from pathlib import Path

import pytest

from xmuse import db, evidence
from xmuse.adapters import t3
from xmuse.adapters.base import Usage

FAKE = Path(__file__).parent / "fakes" / "fake_t3_bridge.py"


def t3_make(make, tmp_path, agents=(("c1", "t3"),), **cfg):
    tok = tmp_path / "t3-token"
    tok.write_text("not-a-real-token\n")
    return make(list(agents), t3={"bridge": str(FAKE), "node": sys.executable, "token_file": str(tok), "port": 1},
                **cfg)


def plan(h, *steps):
    d = h.home / "fake-t3"
    d.mkdir(parents=True, exist_ok=True)
    (d / "plan.json").write_text(json.dumps(list(steps)))
    (d / "n").write_text("0")


def calls(h):
    f = h.home / "fake-t3" / "calls.jsonl"
    return [json.loads(x) for x in f.open()] if f.exists() else []


def test_a_wake_starts_a_thread_then_continues_it(make, tmp_path):
    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    plan(h, {}, {})
    h.send("c1", "ping")
    h.wait_quiet()
    h.send("c1", "again")
    h.wait_quiet()
    first, second = calls(h)
    tid1 = f"xmuse-{uid}-c1-t1"
    assert first["threadId"] is None and first["threadIdForNew"] == tid1
    assert (first["commandId"], first["messageId"]) == (f"xmuse:{uid}:turn:1", f"xmuse-{uid}-turn-1")
    assert (first["instanceId"], first["model"], first["runtimeMode"]) == ("claudeAgent", "claude-haiku-5-5",
                                                                          "auto")
    assert first["workspace"] == str(h.ws) and "ping" in first["text"]
    assert second["threadId"] == tid1 and second["commandId"] == f"xmuse:{uid}:turn:2"
    assert [t["state"] for t in h.turns()] == ["succeeded", "succeeded"]
    assert h.q("select vendor_session from sessions where agent_id='c1' and state='current'")[0][
        "vendor_session"] == tid1
    t = h.turns()[0]
    assert (t["input"], t["cache_read"], t["cache_write"], t["output"], t["context"]) == (50, 800, 150, 20, 1200)
    # it said nothing through xmuse: its last reply goes back to the thread that woke it
    assert h.q("select body from messages where sender='c1' and via='auto_reply'")[0]["body"] == "fake reply"


def test_a_member_answers_through_xmuse(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {"state": str(h.state), "as": "c1", "calls": [
        ["xmuse_send", {"to": "human", "body": "pong"}],
        ["xmuse_done", {"summary": "replied", "next": "none"}]]})
    h.send("c1", "ping")
    h.wait_quiet()
    assert [(m["kind"], m["body"].split("\n")[0]) for m in h.q(
        "select kind, body from messages where sender='c1' order by id")] == [("message", "pong"), ("done", "replied")]
    assert h.q("select 1 from messages where via='auto_reply'") == []


def test_another_vendor_session_resends_the_snapshot(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {"result": {"nativeId": "n1"}}, {"result": {"nativeId": "n1"}}, {"result": {"nativeId": "n2"}})
    for text in ("one", "two"):
        h.send("c1", text)
        h.wait_quiet()
    sid = h.q("select id from sessions where agent_id='c1' and state='current'")[0]["id"]
    assert h.q("select 1 from seen where session_id=?", sid)  # same vendor session: the watermark holds
    h.send("c1", "three")
    h.wait_quiet()
    h.wait(lambda: not h.q("select 1 from seen where session_id=?", sid), what="watermark reset")


def test_a_lost_thread_starts_over_in_a_fresh_one(make, tmp_path):
    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    tid1, tid3 = f"xmuse-{uid}-c1-t1", f"xmuse-{uid}-c1-t3"
    plan(h, {}, {"result": {"ok": False, "error": f"Failed to load orchestration V2 thread {tid1}"}}, {})
    h.send("c1", "one")
    h.wait_quiet()
    h.send("c1", "two")
    h.wait_quiet()
    c = calls(h)
    assert [x["threadId"] for x in c] == [None, tid1, None]
    assert c[2]["threadIdForNew"] == tid3  # the retry is a new turn, so a new thread id
    assert h.q("select vendor_session from sessions where agent_id='c1' and state='current'")[0][
        "vendor_session"] == tid3


def test_a_failed_run_is_a_failed_turn(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {"result": {"status": "failed", "runStatus": "failed", "reply": None}})
    h.send("c1", "ping")
    h.wait_quiet()
    [t] = h.turns()
    assert t["state"] == "failed" and "T3 run failed" in t["error"]


def test_write_config_per_t3_instance(tmp_path):
    ws, state = tmp_path / "ws", tmp_path / "state"
    ws.mkdir()
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    (ws / ".claude").mkdir()
    (ws / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": []}}))
    t3.T3Driver.write_config(ws, {"id": "c1", "model": "claudeAgent/claude-haiku-5-5", "settings": "{}"}, state)
    mcp = json.loads((ws / ".mcp.json").read_text())["mcpServers"]
    assert set(mcp) == {"other", "xmuse"} and mcp["xmuse"]["env"] == {"XMUSE_STATE": str(state), "XMUSE_AGENT": "c1"}
    s = json.loads((ws / ".claude" / "settings.json").read_text())
    assert s["hooks"] == {"Stop": []} and s["enabledMcpjsonServers"] == ["xmuse"]
    assert s["permissions"]["allow"] == ["mcp__xmuse__*"]
    t3.T3Driver.write_config(ws, {"id": "g1", "model": "antigravity/gemini-3.8-flash", "settings": "{}"}, state)
    plug = ws / ".agents" / "plugins" / "xmuse"
    assert json.loads((plug / "plugin.json").read_text()) == {"name": "xmuse"}
    assert json.loads((plug / "mcp_config.json").read_text())["mcpServers"]["xmuse"]["env"]["XMUSE_AGENT"] == "g1"
    assert not (ws / ".agents" / "hooks.json").exists()  # T3 answers permissions; no xmuse gate inside T3


def test_model_and_usage_helpers():
    assert t3.split_model("antigravity/gemini-3.8-flash") == ("antigravity", "gemini-3.8-flash")
    for bad in ("", "claude-haiku-5-5", "claudeAgent/"):
        try:
            t3.split_model(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    u = t3.usage_of({"turnTokenUsage": {"inputTokens": 100, "cachedInputTokens": 60, "cacheCreationTokens": 30,
                                        "outputTokens": 7}, "tokenUsage": {"usedTokens": 107}, "fileChanges": 1},
                    "m")
    assert u == Usage(input=10, cache_read=60, cache_write=30, output=7, context=107, calls=1, mode="code", model="m")
    # Antigravity ACP leaves tokenUsage null and reports cumulative turnTokenUsage.inputTokens across all calls:
    # context must stay 0 (not 832k), while contextUsage.usedTokens is used when present.
    agy = t3.usage_of({"tokenUsage": None, "contextUsage": None,
                       "turnTokenUsage": {"inputTokens": 832676, "cachedInputTokens": 736207, "cacheCreationTokens": 0,
                                          "outputTokens": 8855}, "commands": 24}, "gemini-3.8-flash")
    assert agy == Usage(input=96469, cache_read=736207, cache_write=0, output=8855, context=0, calls=1,
                        mode="code", model="gemini-3.8-flash")
    with_ctx = t3.usage_of({"tokenUsage": None, "contextUsage": {"usedTokens": 42000},
                            "turnTokenUsage": {"inputTokens": 200000, "cachedInputTokens": 150000,
                                               "outputTokens": 500}}, "m")
    assert with_ctx.context == 42000 and with_ctx.total == 200500


def test_null_token_usage_does_not_trigger_context_notice(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {"result": {"tokenUsage": None, "contextUsage": None,
                        "turnTokenUsage": {"inputTokens": 832676, "cachedInputTokens": 736207,
                                           "cacheCreationTokens": 0, "outputTokens": 8855}, "commands": 24}})
    h.send("c1", "review")
    h.wait_quiet()
    assert h.turns()[0]["context"] == 0
    assert h.q("select body from messages where kind='notice' and body like '%session holds about%'") == []


def test_compacted_flag_resets_watermark(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {"result": {"nativeId": "n1"}}, {"result": {"nativeId": "n1", "compacted": True}})
    h.send("c1", "one")
    h.wait_quiet()
    sid = h.q("select id from sessions where agent_id='c1' and state='current'")[0]["id"]
    assert h.q("select 1 from seen where session_id=?", sid)
    h.send("c1", "two")
    h.wait_quiet()
    h.wait(lambda: not h.q("select 1 from seen where session_id=?", sid), what="watermark reset on compaction")


def test_interrupt_on_first_turn_stops_t3_thread(make, tmp_path):
    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    plan(h, {"sleep": 10})
    h.send("c1", "long job")
    h.wait(lambda: len(calls(h)) >= 1, what="bridge started")
    h.hub.engine.stop()
    h.wait_quiet()
    h.wait(lambda: any(c.get("action") == "stop" for c in calls(h)), what="stop action sent")
    stop_calls = [c for c in calls(h) if c.get("action") == "stop"]
    assert stop_calls[0]["threadId"] == f"xmuse-{uid}-c1-t1"
    assert h.turns()[0]["state"] == "interrupted"


def test_t3_turn_log_streams_evidence_while_turn_runs(make, tmp_path):
    h = t3_make(make, tmp_path)
    events = [
        {"event": "run_started", "threadId": "xmuse-c1-t1", "runId": "run:xmuse-c1-t1:0"},
        {"event": "turn_item", "item": {"id": "fc1", "type": "file_change", "status": "completed",
                                        "fileName": "src/hello.py",
                                        "changes": [{"operation": "create", "path": "src/hello.py"}]}},
        {"event": "turn_item", "item": {"id": "cmd1", "type": "command_execution", "status": "completed",
                                        "input": "python -m pytest -q", "output": "2 passed in 0.1s",
                                        "exitCode": 0, "outputIndicatesFailure": False}},
    ]
    plan(h, {
        "state": str(h.state), "as": "c1", "events": events, "pause": 0.3,
        "calls": [["xmuse_done", {"summary": "built hello", "next": "none", "evidence": [
            {"kind": "diff", "ref": "src/hello.py"},
            {"kind": "test", "ref": "python -m pytest -q", "result": "2 passed"}]}]],
        "result": {"commands": 1, "fileChanges": 1},
    }, {
        "state": str(h.state), "as": "c1",
        "events": [{"event": "run_started", "threadId": "xmuse-c1-t1", "runId": "run:xmuse-c1-t1:1"}],
        "pause": 0.3,
        "calls": [["xmuse_done", {"summary": "claimed test", "next": "none", "evidence": [
            {"kind": "test", "ref": "pytest nonexistent", "result": "passed"}]}]],
    })
    h.send("c1", "build hello")
    h.wait_quiet()
    mid1 = h.q("select id from messages where kind='done' order by id")[0]["id"]
    assert evidence.status(h.conn(), mid1) == ("verified", [])

    h.send("c1", "run nonexistent")
    h.wait_quiet()
    # The missing reference must not consume the final receipt. Check the underlying
    # verdict separately, since the tool now asks for correction before recording.
    assert h.q("select id from messages where kind='done'") == [{"id": mid1}]
    turn = h.q("select * from turns order by id desc limit 1")[0]
    st, problems = evidence.check(h.conn(), turn, [{"kind": "test", "ref": "pytest nonexistent"}])
    assert st == "unverified" and "not run in this turn" in problems[0]


def test_t3_approval_required_roundtrip_via_hub_approve(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {
        "events": [
            {"event": "run_started", "threadId": "xmuse-c1-t1", "runId": "run:xmuse-c1-t1:0"},
            {"event": "approval_request", "threadId": "xmuse-c1-t1", "requestId": "req-t3-1",
             "kind": "command_execution", "prompt": "Run rm -rf build?", "reason": "approval-required"},
        ],
        "wait_approved": "req-t3-1",
    })
    h.send("c1", "clean build")
    h.wait(lambda: h.q("select * from approvals where id='req-t3-1' and state='pending'"), what="t3 approval pending")
    # the notice is written just after the row is committed: wait for it too
    h.wait(lambda: h.q("select 1 from messages where kind='notice' and body like '%req-t3-1%'"), what="approval notice")
    notices = h.q("select body from messages where kind='notice' and body like '%req-t3-1%'")
    assert "xmuse approve req-t3-1" in notices[0]["body"] and "T3 client" in notices[0]["body"]
    res = h.hub.admin_approve({"id": "req-t3-1", "decision": "once"})
    assert res == {"ok": True}
    h.wait_quiet()
    assert h.turns()[0]["state"] == "succeeded"
    row = h.q("select state, decision from approvals where id='req-t3-1'")[0]
    assert (row["state"], row["decision"]) == ("decided", "once")
    approve_calls = [c for c in calls(h) if c.get("action") == "approve"]
    assert approve_calls and approve_calls[0]["requestId"] == "req-t3-1" and approve_calls[0]["decision"] == "accept"


def test_t3_approval_resolved_in_t3_ui_closes_pending_row(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {
        "events": [
            {"event": "run_started", "threadId": "xmuse-c1-t1", "runId": "run:xmuse-c1-t1:0"},
            {"event": "approval_request", "threadId": "xmuse-c1-t1", "requestId": "req-t3-ui",
             "kind": "file_change", "prompt": "Edit hello.py"},
        ],
        "pause": 0.25,
        "after_events": [
            {"event": "approval_resolved", "threadId": "xmuse-c1-t1", "requestId": "req-t3-ui",
             "status": "resolved", "decision": "accept"},
        ],
    })
    h.send("c1", "edit hello")
    h.wait_quiet()
    row = h.q("select state, decision from approvals where id='req-t3-ui'")[0]
    assert (row["state"], row["decision"]) == ("decided", "accept")
    assert h.q("select body from messages where kind='notice' and body like '%vendor UI%'")


def test_t3_failed_run_includes_run_error_and_missing_config_fails_cleanly(make, tmp_path):
    h = t3_make(make, tmp_path)
    plan(h, {"result": {"status": "failed", "runStatus": "failed", "runError": "rate limit exceeded", "reply": None}})
    h.send("c1", "ping")
    h.wait_quiet()
    assert "rate limit exceeded" in h.turns()[0]["error"]
    # Missing bridge config fails cleanly instead of raising KeyError
    h.hub.cfg["t3"].pop("bridge", None)
    h.send("c1", "ping again")
    h.wait_quiet()
    assert h.turns()[1]["state"] == "failed" and "t3.bridge" in h.turns()[1]["error"]


def test_t3_init_rejects_bad_model_and_same_dir_mcp_collision_but_allows_cwd(tmp_path, monkeypatch):
    import subprocess
    import pytest
    from xmuse import init as xinit

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XMUSE_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("XMUSE_STATE", raising=False)
    (tmp_path / "home").mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    state = xinit.init(ws)
    cfg_path = state / "config.json"
    cfg_path.write_text(json.dumps({**json.loads(cfg_path.read_text()), "t3": {"tools": "project"}}))
    with pytest.raises(SystemExit):
        xinit.add_agent(state, "bad", "t3", model="no-slash")
    xinit.add_agent(state, "c1", "t3", model="claudeAgent/claude-haiku-5-5")
    xinit.add_agent(state, "g1", "t3", model="antigravity/gemini-3.8-flash")  # different MCP slot: allowed
    with pytest.raises(SystemExit) as e:
        xinit.add_agent(state, "c2", "t3", model="claudeAgent/claude-opus-5-5")  # same slot & dir: rejected
    assert "c1" in str(e.value) and "--cwd" in str(e.value)
    sub = ws / "sub-c2"
    sub.mkdir()
    xinit.add_agent(state, "c2", "t3", model="claudeAgent/claude-opus-5-5", settings={"cwd": str(sub)})
    assert json.loads((sub / ".mcp.json").read_text())["mcpServers"]["xmuse"]["env"]["XMUSE_AGENT"] == "c2"
    # Symmetric reverse collisions: adding claude or agy in a directory already owned by t3 claudeAgent/antigravity
    with pytest.raises(SystemExit) as e2:
        xinit.add_agent(state, "c-raw", "claude")
    assert "c1" in str(e2.value)
    with pytest.raises(SystemExit) as e3:
        xinit.add_agent(state, "g-raw", "agy")
    assert "g1" in str(e3.value)


def test_room_uid_isolates_t3_ids_across_rooms(tmp_path):
    s1, s2 = tmp_path / "state1", tmp_path / "state2"
    u1, u2 = t3.room_uid(s1), t3.room_uid(s2)
    assert len(u1) == 8 and len(u2) == 8 and u1 != u2
    assert t3.room_uid(s1) == u1  # stable on repeat reads


def test_first_turn_hub_timeout_stops_t3_thread_and_preserves_session(make, tmp_path, monkeypatch):
    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    tid1 = f"xmuse-{uid}-c1-t1"
    drv = h.hub.engine.drivers["t3"]
    # Shorten hub-side bridge kill timer so timeout fires immediately after run_started
    orig_bridge = drv.headless.bridge

    def fast_timeout(req, timeout, *args, **kwargs):
        return orig_bridge(req, 0.5 if req.get("action") != "stop" else timeout, *args, **kwargs)

    monkeypatch.setattr(drv.headless, "bridge", fast_timeout)
    plan(h, {"events": [{"event": "run_started", "threadId": tid1, "runId": "r1"}], "sleep": 10})
    h.send("c1", "hangs after start")
    h.wait_quiet()
    assert h.turns()[0]["state"] == "failed" and "did not finish" in h.turns()[0]["error"]
    stop_calls = [c for c in calls(h) if c.get("action") == "stop"]
    assert stop_calls and stop_calls[0]["threadId"] == tid1
    assert h.q("select vendor_session from sessions where agent_id='c1' and state='current'")[0][
        "vendor_session"] == tid1


def test_t3_approve_error_classification_and_restart_keeps_t3_approvals(make, tmp_path):
    import pytest
    from xmuse import db
    from xmuse.server import Hub
    from xmuse.tools import ToolError

    h = t3_make(make, tmp_path)
    conn = h.conn()
    # Insert 3 pending t3 approvals + 1 pending opencode approval
    with db.tx(conn):
        for aid in ("req-cancelled", "req-unreachable", "req-denied"):
            conn.execute("insert into approvals(id, agent_id, vendor_session, action, resources, created_at)"
                         " values(?,?,?,?,?,?)", (aid, "c1", "t-1", "command", "[]", db.now()))
        conn.execute("insert into agents(id, vendor, model, family, role, settings, token_digest, created_at)"
                     " values('oc1', 'opencode', 'm/x', 'opencode', '', '{}', 'd', 0)")
        conn.execute("insert into approvals(id, agent_id, vendor_session, action, resources, created_at)"
                     " values('req-oc', 'oc1', 's-oc', 'shell', '[]', ?)", (db.now(),))
    # expire_stale_approvals expires opencode, keeps t3 pending
    assert h.hub.expire_stale_approvals() == 1
    assert h.q("select state, decision from approvals where id='req-oc'")[0]["decision"] == "expired"
    assert h.q("select state from approvals where id='req-cancelled'")[0]["state"] == "pending"

    ov = h.home / "fake-t3" / "approve-result.json"
    ov.parent.mkdir(parents=True, exist_ok=True)
    # 1. cancelled -> expired cleanly via ApprovalGoneError
    ov.write_text(json.dumps({"ok": False, "error": "Runtime request req-cancelled is cancelled."}))
    assert h.hub.admin_approve({"id": "req-cancelled", "decision": "once"}) == {"ok": True, "expired": True}
    # 2. unreachable -> expired cleanly via ConnectionError
    ov.write_text(json.dumps({"ok": False, "error": "T3 server unreachable at http://127.0.0.1:1: ECONNREFUSED"}))
    assert h.hub.admin_approve({"id": "req-unreachable", "decision": "once"}) == {"ok": True, "expired": True}
    # 3. real refusal -> raises ToolError("approval_failed"), row stays pending
    ov.write_text(json.dumps({"ok": False, "error": "forbidden: missing scope"}))
    with pytest.raises(ToolError) as err:
        h.hub.admin_approve({"id": "req-denied", "decision": "once"})
    assert err.value.code == "approval_failed"
    assert h.q("select state from approvals where id='req-denied'")[0]["state"] == "pending"

    # Simulate hub restart with an orphaned running t3 turn -> recover_drivers stops it in T3
    uid = t3.room_uid(h.state)
    h.hub.shutdown()
    c2 = db.connect(h.state / "hub.db")
    try:
        with db.tx(c2):
            c2.execute("delete from approvals where agent_id='oc1'")
            c2.execute("delete from agents where id='oc1'")
            sid = c2.execute("insert into sessions(agent_id, thread_id, vendor_session, state, origin, created_at)"
                             " values('c1', 'dm:c1+human', ?, 'current', 'fresh', ?)",
                             (f"xmuse-{uid}-c1-t99", db.now())).lastrowid
            c2.execute("insert into turns(id, agent_id, session_id, adapter, state, started_at)"
                       " values(99, 'c1', ?, 't3_bridge', 'running', ?)", (sid, db.now()))
    finally:
        c2.close()
    restarted = Hub(h.state)
    try:
        stop_calls = [c for c in calls(h) if c.get("action") == "stop" and c.get("threadId") == f"xmuse-{uid}-c1-t99"]
        assert stop_calls
        assert restarted.db().execute("select state from turns where id=99").fetchone()[0] == "failed"
        assert restarted.db().execute("select state from approvals where id='req-denied'").fetchone()[0] == "pending"
    finally:
        restarted.lock.close()


def test_a_bridge_that_failed_after_sending_is_stopped_by_the_hub(make, tmp_path):
    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    plan(h, {"result": {"ok": False, "threadId": None, "sent": True, "stopped": False, "error": "socket closed"}},
         {"result": {"ok": False, "threadId": None, "sent": True, "stopped": True, "error": "socket closed"}})
    for text in ("one", "two"):
        h.send("c1", text)
        h.wait_quiet()
    # only the first: the second bridge stopped its own run
    assert [c["threadId"] for c in calls(h) if c.get("action") == "stop"] == [f"xmuse-{uid}-c1-t1"]
    assert [t["state"] for t in h.turns()] == ["failed", "failed"]
    assert all(r["vendor_session"] is None for r in h.q("select vendor_session from sessions where agent_id='c1'"))


def test_a_hub_timeout_before_the_run_started_stops_but_binds_nothing(make, tmp_path, monkeypatch):
    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    drv = h.hub.engine.drivers["t3"]
    orig = drv.headless.bridge
    monkeypatch.setattr(drv.headless, "bridge", lambda req, timeout, *a, **k: orig(
        req, 0.5 if req.get("action") != "stop" else timeout, *a, **k))
    plan(h, {"sleep": 10})  # no run_started: T3 may never have taken the launch
    h.send("c1", "hangs before start")
    h.wait_quiet()
    assert "did not finish" in h.turns()[0]["error"]
    assert [c["threadId"] for c in calls(h) if c.get("action") == "stop"] == [f"xmuse-{uid}-c1-t1"]
    assert all(r["vendor_session"] is None for r in h.q("select vendor_session from sessions where agent_id='c1'"))


def test_a_restart_expires_the_approvals_of_the_run_it_stops(make, tmp_path):
    from xmuse import db
    from xmuse.server import Hub

    h = t3_make(make, tmp_path)
    uid = t3.room_uid(h.state)
    tid = f"xmuse-{uid}-c1-t7"
    h.hub.shutdown()
    c2 = db.connect(h.state / "hub.db")
    try:
        with db.tx(c2):
            sid = c2.execute("insert into sessions(agent_id, thread_id, vendor_session, state, origin, created_at)"
                             " values('c1', 'dm:c1+human', ?, 'current', 'fresh', ?)", (tid, db.now())).lastrowid
            c2.execute("insert into turns(id, agent_id, session_id, adapter, state, started_at)"
                       " values(7, 'c1', ?, 't3_bridge', 'running', ?)", (sid, db.now()))
            for aid, vs in (("req-run", tid), ("req-other", "another-thread")):
                c2.execute("insert into approvals(id, agent_id, vendor_session, action, resources, created_at)"
                           " values(?,?,?,?,?,?)", (aid, "c1", vs, "command", "[]", db.now()))
    finally:
        c2.close()
    restarted = Hub(h.state)
    try:
        conn = restarted.db()
        assert tuple(conn.execute("select state, decision from approvals where id='req-run'").fetchone()) == (
            "decided", "expired")
        assert conn.execute("select state from approvals where id='req-other'").fetchone()[0] == "pending"
        assert conn.execute("select 1 from messages where kind='notice' and body like '%req-run%'").fetchone()
    finally:
        restarted.lock.close()


def test_an_antigravity_member_gets_the_agy_hint_and_a_warmup_on_a_new_thread(make, tmp_path):
    tok = tmp_path / "t3-token"
    tok.write_text("not-a-real-token\n")
    h = make([("c1", "t3")], t3={"bridge": str(FAKE), "node": sys.executable, "token_file": str(tok),
                                 "port": 1, "tools": "project"})
    h.add_raw("g1", "t3", {"model": "antigravity/gemini-3.8-flash"})  # another plugin slot: no init check needed here
    plan(h, {}, {}, {})
    for to, text in (("g1", "ping"), ("g1", "again"), ("c1", "ping")):
        h.send(to, text)
        h.wait_quiet()
    g_new, g_next, c_new = calls(h)
    # only a new Antigravity thread opens with the warm-up (its ACP process has the MCP tools from the second prompt)
    assert g_new["warmup"] == t3.WARMUP and g_next["warmup"] is None and c_new["warmup"] is None
    assert g_new["threadId"] is None and g_next["threadId"] == g_new["threadIdForNew"]
    for c in (g_new, g_next):  # every wake: a cold ACP process (T3 restart, force stop) can meet any of them
        assert "call_mcp_tool" in c["text"] and "xmuse_xmuse" in c["text"] and "tool --agent g1 done" in c["text"]
    assert "call_mcp_tool" not in c_new["text"]


def test_write_config_for_t3_opencode_preserves_other_keys_and_sets_xmuse(tmp_path):
    from xmuse.config import SHIM

    ws, state = tmp_path / "ws", tmp_path / "state"
    ws.mkdir()
    (ws / "opencode.json").write_text(json.dumps({
        "mcp": {"servers": {"other": {"type": "local", "command": ["x"]}}},
        "permissions": [{"action": "edit", "resource": "*", "effect": "allow"}],
        "custom": 42,
    }), encoding="utf-8")
    agent = {"id": "o1", "model": "opencode/opencode-go/muse-spark-1.3-contributor", "settings": "{}"}
    written = t3.T3Driver.write_config(ws, agent, state)
    assert written == [ws / "opencode.json"]
    cfg = json.loads((ws / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["custom"] == 42 and cfg["$schema"] == "https://opencode.ai/config.json"
    assert set(cfg["mcp"]["servers"]) == {"other", "xmuse"}
    assert cfg["mcp"]["servers"]["xmuse"] == {
        "type": "local", "command": ["node", str(SHIM)],
        "environment": {"XMUSE_STATE": str(state), "XMUSE_AGENT": "o1"},
    }
    assert {"action": "xmuse_*", "resource": "*", "effect": "allow"} in cfg["permissions"]
    assert {"action": "edit", "resource": "*", "effect": "allow"} in cfg["permissions"]
    # Idempotent: re-running does not duplicate the xmuse_* rule
    t3.T3Driver.write_config(ws, agent, state)
    cfg2 = json.loads((ws / "opencode.json").read_text(encoding="utf-8"))
    assert sum(1 for r in cfg2["permissions"] if r.get("action") == "xmuse_*") == 1


def test_t3_opencode_member_gets_code_mode_hint_without_warmup(make, tmp_path):
    assert t3.split_model("opencode/opencode-go/muse-spark-1.3-contributor") == (
        "opencode", "opencode-go/muse-spark-1.3-contributor")
    tok = tmp_path / "t3-token"
    tok.write_text("not-a-real-token\n")
    h = make([("c1", "t3")], t3={"bridge": str(FAKE), "node": sys.executable, "token_file": str(tok),
                                 "port": 1, "tools": "project"})
    h.add_raw("o1", "t3", {"model": "opencode/opencode-go/muse-spark-1.3-contributor"})
    plan(h, {}, {})
    for text in ("ping", "again"):
        h.send("o1", text)
        h.wait_quiet()
    first, second = calls(h)
    assert (first["instanceId"], first["model"]) == ("opencode", "opencode-go/muse-spark-1.3-contributor")
    assert first["warmup"] is None and second["warmup"] is None
    assert "code-mode tools" in first["text"] and "tools.xmuse.xmuse_send" in first["text"]
    assert "code-mode tools" not in second["text"]


def test_t3_opencode_and_native_opencode_slot_collision_is_symmetric(tmp_path, monkeypatch):
    import pytest
    from xmuse import init as xinit

    monkeypatch.setenv("XMUSE_STATE_ROOT", str(tmp_path / "state"))
    # Order 1: native opencode -> t3 opencode in same dir fails; separate --cwd succeeds
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    sub1 = ws1 / "sub"
    sub1.mkdir()
    st1 = xinit.init(ws1)
    (st1 / "config.json").write_text(json.dumps({**json.loads((st1 / "config.json").read_text()),
                                                 "t3": {"tools": "project"}}))
    xinit.add_agent(st1, "oc1", "opencode")
    xinit.add_agent(st1, "oc2", "opencode")  # multiple native opencode in one dir stay allowed (T12)
    with pytest.raises(SystemExit) as e1:
        xinit.add_agent(st1, "t3o1", "t3", model="opencode/opencode-go/muse-spark-1.3-contributor")
    assert "opencode.json" in str(e1.value)
    xinit.add_agent(st1, "t3o1", "t3", model="opencode/opencode-go/muse-spark-1.3-contributor",
                    settings={"cwd": str(sub1)})
    assert (sub1 / "opencode.json").is_file() and "XMUSE_AGENT" not in (ws1 / "opencode.json").read_text(encoding="utf-8")

    # Order 2: t3 opencode -> native opencode or second t3 opencode in same dir fails
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    st2 = xinit.init(ws2)
    (st2 / "config.json").write_text(json.dumps({**json.loads((st2 / "config.json").read_text()),
                                                 "t3": {"tools": "project"}}))
    xinit.add_agent(st2, "t3o1", "t3", model="opencode/opencode-go/muse-spark-1.3-contributor")
    with pytest.raises(SystemExit) as e2:
        xinit.add_agent(st2, "oc1", "opencode")
    assert "opencode.json" in str(e2.value)
    with pytest.raises(SystemExit) as e3:
        xinit.add_agent(st2, "t3o2", "t3", model="opencode/opencode-go/muse-spark-1.3-contributor")
    assert "opencode.json" in str(e3.value)


def test_native_session_change_survives_hub_restart_and_missing_bridge_metadata(make, tmp_path):
    from xmuse.server import Hub

    h = t3_make(make, tmp_path)
    plan(h, *({"result": {"nativeId": x}} for x in ("first", None, "other", "other")))
    h.send("c1", "The offset unit is bytes", kind="decision")
    h.wait_quiet()
    h.stop_hub()
    h.hub = Hub(h.state, human_check=False)
    h.hub.start()
    h.send("c1", "missing metadata")
    h.wait_quiet()
    session, = h.q("select id, native_id from sessions where agent_id='c1' and state='current'")
    assert session["native_id"] == "first" and h.q("select 1 from seen where session_id=?", session["id"])
    h.send("c1", "provider moved")
    h.wait_quiet()
    assert h.q("select native_id from sessions where id=?", session["id"]) == [{"native_id": "other"}]
    assert not h.q("select 1 from seen where session_id=?", session["id"])
    h.send("c1", "resync")
    h.wait_quiet()
    assert h.turns()[-1]["align_mode"] == "snapshot"
    assert "The offset unit is bytes" in calls(h)[-1]["text"]
    assert len({c["threadId"] or c["threadIdForNew"] for c in calls(h)}) == 1


def test_bridge_timeout_keeps_native_id_without_marking_the_handoff_successful(make, tmp_path):
    h = t3_make(make, tmp_path)
    tid = f"xmuse-{t3.room_uid(h.state)}-c1-t1"
    plan(h, {"result": {"ok": False, "threadId": tid, "nativeId": "acp-2", "runId": "r2",
                        "sent": True, "stopped": True, "error": "timeout; run running"}},
         {"result": {"nativeId": "acp-2"}})
    h.send("c1", "first task")
    h.wait_quiet()
    assert h.turns()[0]["state"] == "failed"
    assert h.q("select vendor_session,native_id from sessions where agent_id='c1' and state='current'") == [
        {"vendor_session": tid, "native_id": "acp-2"}]
    assert h.q("select state from deliveries where recipient='c1' and turn_id=1") == [{"state": "failed"}]
    assert len(calls(h)) == 1
    h.send("c1", "new independent task")
    h.wait_quiet()
    assert calls(h)[1]["threadId"] == tid
    assert h.turns()[1]["state"] == "succeeded"


@pytest.mark.parametrize(
    "label,err_msg,expected_hint",
    [
        ("missing_project", "no T3 project at /ws: run t3 project add /ws", "t3 project add"),
        ("unauthenticated", "diagnostic:unauthenticated: provider codex is not logged in", "登录"),
        ("unsupported_model", "diagnostic:unsupported_model: model gpt-bad is not supported", "模型"),
        ("stale_codex", "diagnostic:stale_process: codex running 0.1.0 vs installed 0.2.0", "new-session"),
    ],
)
def test_member_diagnostic_pauses_only_broken_member_requeues_and_resumes_once(
    make, tmp_path, label, err_msg, expected_hint
):
    """Covers all 4 diagnostic failure classes, healthy peer unaffected, and single execution after resume."""
    h = t3_make(make, tmp_path, agents=(("bad", "t3"), ("good", "t3")))
    with h.conn() as c:
        c.execute("update agents set model='codex/gpt-5.6' where id='bad'")
    # Step 0: bad fails pre-launch (sent=False); Step 1: good succeeds; Step 2: bad succeeds after resume.
    plan(
        h,
        {"result": {"ok": False, "sent": False, "stopped": False, "threadId": None, "error": err_msg}},
        {"result": {"reply": "good done"}},
        {"result": {"reply": "bad fixed"}},
    )
    h.send("bad", f"task for {label}")
    h.wait(
        lambda: h.q("select paused from agents where id='bad'")[0]["paused"] == 1
        and len(h.q("select id from messages where kind='notice' and thread_id='dm:bad+human'")) > 0,
        what=f"{label} paused with notice",
    )
    h.wait_quiet()
    # Bad member is paused, its delivery is requeued with turn_id=NULL (not owed), notice carries fix hint.
    assert h.q("select paused from agents where id='good'")[0]["paused"] == 0
    d = h.q("select state, turn_id from deliveries where recipient='bad' order by id desc limit 1")[0]
    assert (d["state"], d["turn_id"]) == ("queued", None)
    notices = [n["body"] for n in h.q("select body from messages where kind='notice' and thread_id='dm:bad+human'")]
    assert any(expected_hint in body and "xmuse resume --agent bad" in body for body in notices), (label, notices)
    if label == "stale_codex":
        assert any("重启 T3" in body and "new-session" in body for body in notices)

    # Healthy peer still runs normally while bad is paused.
    h.send("good", "normal work")
    h.wait_quiet()
    assert [t["state"] for t in h.q("select state from turns where agent_id='good'")] == ["succeeded"]

    # Fix & resume bad -> retries queued task exactly once and succeeds.
    h.admin("resume", agent="bad")
    h.wait_quiet()
    bad_turns = h.q("select state from turns where agent_id='bad' order by id")
    assert [t["state"] for t in bad_turns] == ["failed", "succeeded"]
    assert h.q("select state from deliveries where recipient='bad'") == [{"state": "done"}]


def test_member_diagnostic_unknown_outcome_and_native_invocation_never_replay(make, tmp_path):
    """Unknown outcome (sent=True), already-executed failure (commands>0), and native invocations must NOT requeue."""
    h = t3_make(make, tmp_path)
    # 1. sent=True socket drop on config-like error: outcome unknown -> failed, NOT paused/requeued.
    # 2. runStatus=failed with commands=1 (already executed): failed, NOT paused/requeued.
    # 3. unconfirmed first attempt succeeds directly.
    plan(
        h,
        {"result": {"ok": False, "sent": True, "stopped": True, "error": "diagnostic:unauthenticated: dropped"}},
        {"result": {"status": "failed", "runStatus": "failed", "runError": "unsupported model",
                    "commands": 1, "fileChanges": 0, "reply": None}},
        {"result": {"reply": "first attempt worked"}},
    )
    h.send("c1", "unknown outcome")
    h.wait_quiet()
    assert h.q("select paused from agents where id='c1'")[0]["paused"] == 0
    assert h.q("select state from deliveries where recipient='c1' order by id")[-1]["state"] == "failed"

    h.send("c1", "already ran command")
    h.wait_quiet()
    assert h.q("select paused from agents where id='c1'")[0]["paused"] == 0
    assert h.q("select state from deliveries where recipient='c1' order by id")[-1]["state"] == "failed"

    h.send("c1", "unconfirmed works")
    h.wait_quiet()
    assert h.turns()[-1]["state"] == "succeeded"

    # 4. Native invocation with pre-launch config rejection must NEVER requeue/replay.
    uid = t3.room_uid(h.state)
    tid = h.q("select vendor_session from sessions where agent_id='c1' and state='current'")[0]["vendor_session"]
    with h.conn() as c:
        c.execute("update sessions set native_id='nat-1' where agent_id='c1' and state='current'")
    plan(
        h,
        {"result": {"ok": False, "sent": False, "stopped": False,
                    "error": "diagnostic:unauthenticated: provider c1 is not logged in"}},
    )
    from xmuse import mail
    sessions = mail.t3_sessions(h.conn(), h.ws)
    binding = next(s for s in sessions if s["agentId"] == "c1")
    out = mail.send(
        h.conn(), h.hub.cfg, "human", "c1", "@c1 · /guide", mentions=["c1"],
        invocation={"binding": binding, "text": "/guide", "kind": "command", "name": "guide",
                    "agentId": "c1", "xmuseThreadId": "dm:c1+human"},
    )
    h.hub.engine.kick()
    h.wait_quiet()
    assert h.q("select state from deliveries where message_id=?", out["id"]) == [{"state": "failed"}]
    assert h.q("select paused from agents where id='c1'")[0]["paused"] == 0
    assert tid


def test_config_words_in_runtime_failure_do_not_pause(make, tmp_path):
    h = t3_make(make, tmp_path, agents=(("c1", "t3"),))
    plan(h, {"result": {"status": "failed", "runStatus": "failed", "commands": 0, "fileChanges": 0,
                        "runError": "invalid model in fixture; check codex path and restart T3"}})
    h.send("c1", "ordinary failure")
    h.wait_quiet()
    assert h.q("select paused from agents where id='c1'") == [{"paused": 0}]
    assert h.q("select state from deliveries where recipient='c1'") == [{"state": "failed"}]


def test_single_bad_member_model_does_not_block_hub_precheck(make, tmp_path):
    """Single broken member model must not escalate into a global Hub precheck failure."""
    import http.server
    import threading

    srv = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    srv.handle_error = lambda *a, **k: None
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        tok = tmp_path / "tok"
        tok.write_text("x\n")
        h = make(
            [("good", "t3")],
            t3={"bridge": str(FAKE), "node": sys.executable, "token_file": str(tok),
                "port": port, "tools": "project"},
        )
        h.add_raw("bad", "t3", {"model": "broken-no-slash"})
        assert h.hub.precheck() == []
        # When woken, only `bad` pauses with fix guidance; `good` works normally.
        assert h.q("select id from messages where thread_id='dm:bad+human' and body like '%provider/model%'")
        plan(h, {"result": {"reply": "good ok"}})
        h.send("bad", "hi bad")
        h.wait(
            lambda: h.q("select paused from agents where id='bad'")[0]["paused"] == 1
            and len(h.q("select id from messages where kind='notice' and thread_id='dm:bad+human'")) > 0,
            what="bad paused with notice",
        )
        h.wait_quiet()
        assert h.q("select paused from agents where id='good'")[0]["paused"] == 0
        h.send("good", "hi good")
        h.wait_quiet()
        assert h.q("select state from turns where agent_id='good'") == [{"state": "succeeded"}]
    finally:
        srv.shutdown()
        srv.server_close()


def test_concurrent_approvals_group_notices_re_notify_after_clear_and_isolate_members(make, tmp_path):
    """5 concurrent approvals in one group emit 1 notice; clearing all 5 and sending a 6th re-notifies;
    a second member on the same triggering message notifies independently; all 23 synthetic approvals stay queryable."""
    h = t3_make(make, tmp_path, agents=(("a1", "t3"), ("a2", "t3")))
    five = [f"req-g-{i}" for i in range(1, 6)]
    plan(
        h,
        {
            "events": [
                {"event": "run_started", "threadId": "xmuse-a1-t1", "runId": "r1"},
                *[{
                    "event": "approval_request", "threadId": "xmuse-a1-t1", "requestId": rid,
                    "kind": "command_execution", "prompt": f"cat file_{i}.txt", "reason": "read",
                } for i, rid in enumerate(five, 1)],
            ],
            "wait_approved": five,
            "after_events": [
                {"event": "approval_request", "threadId": "xmuse-a1-t1", "requestId": "req-g-6",
                 "kind": "command_execution", "prompt": "cat file_6.txt", "reason": "read"},
            ],
        },
        {
            "events": [
                {"event": "run_started", "threadId": "xmuse-a2-t2", "runId": "r2"},
                {"event": "approval_request", "threadId": "xmuse-a2-t2", "requestId": "req-a2-1",
                 "kind": "command_execution", "prompt": "cat file_1.txt", "reason": "read"},
            ],
            "wait_approved": "req-a2-1",
        },
    )
    h.send("#room", "@a1 @a2 inspect files", mentions=["a1", "a2"])
    h.wait(lambda: len(h.q("select id from approvals where agent_id='a1' and state='pending'")) == 5,
           what="5 concurrent a1 approvals")
    h.wait(lambda: len(h.q("select id from approvals where agent_id='a2' and state='pending'")) == 1,
           what="a2 approval")
    # Same (a1, #room, msg) group: 5 rows stored, ONLY 1 notice emitted!
    a1_notices = h.q("select body from messages where kind='notice' and thread_id='dm:a1+human'"
                     " and body like '%asks permission%'")
    assert len(a1_notices) == 1
    # Different member on the same triggering message: notified independently!
    a2_notices = h.q("select body from messages where kind='notice' and thread_id='dm:a2+human'"
                     " and body like '%asks permission%'")
    assert len(a2_notices) == 1

    # Approve all 5 of a1's pending approvals (clears group to 0), then wait for req-g-6 -> re-notifies!
    for rid in five:
        assert h.hub.admin_approve({"id": rid, "decision": "once"}) == {"ok": True}
    assert h.hub.admin_approve({"id": "req-a2-1", "decision": "once"}) == {"ok": True}
    h.wait(lambda: h.q("select 1 from approvals where id='req-g-6' and state='pending'"), what="6th approval")
    h.wait(lambda: len(h.q("select id from messages where kind='notice' and thread_id='dm:a1+human'"
                           " and body like '%asks permission%'")) == 2, what="re-notified after clear")
    assert h.hub.admin_approve({"id": "req-g-6", "decision": "once"}) == {"ok": True}
    h.wait_quiet()

    # Unanchored approvals (missing thread_id / message_id) always notify independently.
    h.hub.engine.approval("a1", "detached-sess", {"id": "req-unanchored-1", "action": "shell",
                                                  "resources": ["ls"], "current_run": False})
    h.hub.engine.approval("a1", "detached-sess", {"id": "req-unanchored-2", "action": "shell",
                                                  "resources": ["pwd"], "current_run": False})
    h.wait(lambda: len(h.q("select id from approvals where id like 'req-unanchored-%'")) == 2,
           what="unanchored approvals")
    unanchored_notices = h.q("select body from messages where kind='notice' and thread_id='dm:a1+human'"
                             " and body like '%req-unanchored-%'")
    assert len(unanchored_notices) == 2


def test_each_member_has_its_own_permission_level(make, tmp_path):
    from test_room import act, call, view
    h = t3_make(make, tmp_path, agents=(("c1", "t3"), ("g1", "t3")))
    operator = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())[1]["operator_token"]

    def level(member):
        return next(m["permission"] for m in view(h, operator)[1]["members"] if m["id"] == member)

    def asked(member):
        plan(h, {})
        h.send(member, "go")
        h.wait_quiet()
        return calls(h)[-1]["runtimeMode"]

    assert level("c1") == {"mode": "auto", "source": "room", "room": "auto"} and asked("c1") == "auto"
    st, out = act(h, operator, act="permission", member="g1", mode="full-access")
    assert (st, out["mode"], out["source"]) == (200, "full-access", "member")
    assert asked("g1") == "full-access" and asked("c1") == "auto"  # the other member is untouched
    assert act(h, operator, act="permission", member="c1", mode="approval-required")[0] == 200
    assert asked("c1") == "approval-required"  # the existing T3 thread follows on its next turn
    assert act(h, operator, act="permission", member="c1", mode=None)[1]["source"] == "room" and asked("c1") == "auto"
    for bad in ({"mode": "turbo"}, {"mode": ""}, {}):
        assert act(h, operator, act="permission", member="g1", **bad)[0] == 400
    # a member's own token cannot widen anyone's level
    assert act(h, h.token("c1"), act="permission", member="c1", mode="full-access")[0] == 403
    assert level("c1")["mode"] == "auto" and level("g1")["mode"] == "full-access"


def test_the_room_level_applies_to_members_without_their_own_choice(make, tmp_path):
    cfg = {"t3": {"runtime_mode": "approval-required"}}
    assert t3.runtime_mode(cfg, {"settings": "{}"}) == ("approval-required", "room")
    assert t3.runtime_mode(cfg, {"settings": '{"t3_runtime_mode": "auto"}'}) == ("auto", "member")
    assert t3.runtime_mode({}, {"settings": None}) == ("auto", "room")
    # a value T3 does not know never widens anything
    assert t3.runtime_mode({}, {"settings": '{"t3_runtime_mode": "yolo"}'}) == ("approval-required", "member")


def test_adding_a_member_again_keeps_its_permission_level(make, tmp_path):
    from xmuse.init import add_agent
    h = t3_make(make, tmp_path)
    model = h.q("select model from agents where id='c1'")[0]["model"]
    add_agent(h.state, "c1", "t3", model, settings={"t3_runtime_mode": "approval-required"})
    a = add_agent(h.state, "c1", "t3", model)
    assert db.settings(a)["t3_runtime_mode"] == "approval-required"
    assert db.settings(add_agent(h.state, "c1", "t3", model, settings={"t3_runtime_mode": "auto"}))["t3_runtime_mode"] == "auto"
    with pytest.raises(SystemExit):
        add_agent(h.state, "c1", "t3", model, settings={"t3_runtime_mode": "yolo"})


def test_the_cli_sets_a_permission_level(make, tmp_path):
    import os
    import subprocess
    from xmuse import config
    from xmuse.doctor import t3_checks
    h = t3_make(make, tmp_path)

    def run(*args):
        return subprocess.run([sys.executable, "-m", "xmuse", "--ws", str(h.ws), *args], capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(Path(t3.__file__).parents[2])}, timeout=30)

    out = run("permission", "c1", "turbo")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"ok": True, "mode": "full-access", "source": "member"}
    agents = [dict(a) for a in h.q("select * from agents")]
    assert "c1=full-access" in next(c for c in t3_checks(config.load(h.state), agents) if c.name == "t3 runtime_mode").detail
    assert json.loads(run("permission", "c1", "room").stdout)["mode"] == "auto"
    assert run("permission", "c1", "yolo").returncode != 0
