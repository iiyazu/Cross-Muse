"""The t3 vendor with T3's own MCP serving the xmuse tools (F2a, config "t3"."tools": "t3mcp", the default).

The fork's bridge is faked as in test_t3_engine; a stub `xmuse-bridge-start.ts` next to it marks it as one that binds."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from xmuse import config, db, doctor, init as xinit, wakepack
from xmuse.adapters import t3

FAKE = Path(__file__).parent / "fakes" / "fake_t3_bridge.py"
BIND_KEYS = {"state", "agentId", "roomUid", "xmuseThreadId"}


def fork(tmp_path: Path, binds: bool = True) -> Path:
    """A stand-in for the fork's apps/server tree: the bridge, optionally its sibling module, the generated schemas."""
    scripts = tmp_path / "fork" / "apps" / "server" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    bridge = scripts / "xmuse-bridge.py"
    bridge.write_text(FAKE.read_text(encoding="utf-8"), encoding="utf-8")
    if binds:
        (scripts / t3.BIND_MODULE).write_text("// stub\n", encoding="utf-8")
    return bridge


def t3_make(make, tmp_path, agents=(("c1", "t3"),), tools=None, binds=True, **cfg):
    tok = tmp_path / "t3-token"
    tok.write_text("not-a-real-token\n")
    t = {"bridge": str(fork(tmp_path, binds)), "node": sys.executable, "token_file": str(tok), "port": 1}
    if tools:
        t["tools"] = tools
    return make(list(agents), t3=t, **cfg)


def plan(h, *steps):
    d = h.home / "fake-t3"
    d.mkdir(parents=True, exist_ok=True)
    (d / "plan.json").write_text(json.dumps(list(steps)))
    (d / "n").write_text("0")


def calls(h):
    f = h.home / "fake-t3" / "calls.jsonl"
    return [json.loads(x) for x in f.open()] if f.exists() else []


def test_the_default_is_t3mcp_and_an_unknown_value_is_the_safe_one():
    assert t3.settings({})["tools"] == "t3mcp" and t3.tools_mode({}) == "t3mcp"
    assert t3.tools_mode({"t3": {"tools": "project"}}) == "project"
    assert t3.tools_mode({"t3": {"tools": "nonsense"}}) == "project"
    assert config.t3_mcp({"t3": {}}) and not config.t3_mcp({"t3": {"tools": "project"}}) and not config.t3_mcp(None)


def test_every_turn_request_binds_the_thread_to_its_member_and_there_is_no_warmup(make, tmp_path):
    h = t3_make(make, tmp_path)
    h.add_raw("g1", "t3", {"model": "antigravity/gemini-3.8-flash"})
    plan(h, {}, {}, {})
    for to, text in (("c1", "ping"), ("c1", "again"), ("g1", "ping")):
        h.send(to, text)
        h.wait_quiet()
    c_new, c_next, g_new = calls(h)
    uid = t3.room_uid(h.state)
    for c, agent in ((c_new, "c1"), (c_next, "c1"), (g_new, "g1")):
        assert set(c["bind"]) == BIND_KEYS  # the bridge refuses a bind with a key missing
        assert c["bind"]["state"] == str(h.state) and c["bind"]["agentId"] == agent and c["bind"]["roomUid"] == uid
        thread = c["bind"]["xmuseThreadId"]
        assert thread and h.q("select 1 from messages where thread_id=?", thread)  # the room thread the turn serves
    assert g_new["warmup"] is None and g_new["threadId"] is None  # Antigravity sees the tools on its first prompt
    assert c_next["threadId"] == c_new["threadIdForNew"]  # the bind goes with every turn, also a resumed one


def test_codex_seat_preserves_effort_across_private_turns_and_routes_a_handoff(make, tmp_path):
    h = t3_make(make, tmp_path)
    h.add_raw("gpt", "t3", {"model": "codex/gpt-test", "t3_reasoning_effort": "high"})
    h.add_raw("g1", "t3", {"model": "antigravity/gemini-3.8-flash"})
    plan(h, {}, {}, {"state": str(h.state), "as": "gpt", "calls": [
        ["xmuse_send", {"to": "g1", "kind": "handoff", "body": "Check the sample title.", "why": {
            "what": "sample title", "why": "second look", "tradeoff": "none",
            "open_questions": "none", "next_action": "read the title",
        }}],
        ["xmuse_done", {"summary": "Handed off", "next": "none"}],
    ]}, {"state": str(h.state), "as": "g1", "calls": [
        ["xmuse_done", {"summary": "Checked the sample title", "next": "none"}],
    ]})
    for text in ("private", "follow-up"):
        h.send("gpt", text)
        h.wait_quiet()
    first, followup = calls(h)
    for request in (first, followup):
        assert request["instanceId"] == "codex"
        assert request["model"] == "gpt-test"
        assert request["reasoningEffort"] == "high"
        assert request["bind"]["agentId"] == "gpt"
    assert followup["threadId"] == first["threadIdForNew"]
    assert [t["agent_id"] for t in h.turns()] == ["gpt", "gpt"]
    h.send("gpt", "handoff")
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["gpt", "gpt", "gpt", "g1"]
    last = calls(h)[-1]
    assert last["instanceId"] == "antigravity" and last["bind"]["agentId"] == "g1"
    assert "Check the sample title." in last["text"]
    assert "reasoningEffort" not in last


def test_project_mode_is_form_1b_no_bind_and_a_warmup_for_antigravity(make, tmp_path):
    h = t3_make(make, tmp_path, tools="project")
    h.add_raw("g1", "t3", {"model": "antigravity/gemini-3.8-flash"})
    plan(h, {}, {})
    for to in ("c1", "g1"):
        h.send(to, "ping")
        h.wait_quiet()
    c, g = calls(h)
    assert "bind" not in c and "bind" not in g
    assert g["warmup"] == t3.WARMUP and "call_mcp_tool" in g["text"]
    assert "mcp_t3-code_xmuse" not in g["text"]


def test_t3mcp_writes_no_project_config_and_two_members_may_share_a_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XMUSE_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("XMUSE_STATE", raising=False)
    (tmp_path / "home").mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    state = xinit.init(ws)
    xinit.add_agent(state, "c1", "t3", model="claudeAgent/claude-haiku-5-5")
    xinit.add_agent(state, "c2", "t3", model="claudeAgent/claude-haiku-5-5")  # one slot, one directory: fine now
    xinit.add_agent(state, "g1", "t3", model="antigravity/gemini-3.8-flash")
    xinit.add_agent(state, "o1", "t3", model="opencode/opencode-go/muse-spark-1.3-contributor")
    for f in (".mcp.json", ".agents/plugins/xmuse", "opencode.json"):
        assert not (ws / f).exists(), f
    agent = {"id": "c1", "model": "claudeAgent/claude-haiku-5-5", "settings": "{}"}
    assert t3.T3Driver.write_config(ws, agent, state, {"t3": {}}) == []
    assert t3.T3Driver.write_config(ws, agent, state, {"t3": {"tools": "project"}}) == [
        ws / ".mcp.json", ws / ".claude" / "settings.json"]
    # project mode keeps the one-identity-per-directory rule
    cfg_path = state / "config.json"
    cfg_path.write_text(json.dumps({**json.loads(cfg_path.read_text()), "t3": {"tools": "project"}}))
    with pytest.raises(SystemExit):
        xinit.add_agent(state, "c3", "t3", model="claudeAgent/claude-haiku-5-5")


def test_precheck_refuses_a_bridge_that_cannot_bind_in_t3mcp_mode_only(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    tok = tmp_path / "tok"
    tok.write_text("x\n")
    agent = {"id": "c1", "model": "claudeAgent/claude-haiku-5-5"}

    def check(tools, binds):
        bridge = fork(tmp_path / ("b" if binds else "nb"), binds)
        cfg = {"t3": {"bridge": str(bridge), "token_file": str(tok), "node": sys.executable, "port": 1,
                      **({"tools": tools} if tools else {})}}
        return t3.T3Driver(None, state, cfg).precheck(agent, tmp_path)

    err = check(None, binds=False)
    assert err and "cannot bind" in err and t3.BIND_MODULE in err and "xmuse-bridge.ts" in err
    assert "cannot bind" not in (check("project", binds=False) or "")  # 1b bridge, 1b mode: fine (only the server check)
    assert "cannot bind" not in (check("t3mcp", binds=True) or "")
    assert "t3.tools must be" in check("sideways", binds=True)


def test_removing_a_member_unbinds_each_of_its_t3_threads(make, tmp_path):
    h = t3_make(make, tmp_path, agents=(("c1", "t3"), ("c2", "t3")))
    plan(h, {}, {})
    for to in ("c2", "c2"):
        h.send(to, "ping")
        h.wait_quiet()
    h.q("select 1")
    threads = [r["vendor_session"] for r in h.q("select vendor_session from sessions where agent_id='c2'")]
    assert threads and all(threads)
    before = len(calls(h))
    h.hub.admin_remove({"agent": "c2"})
    unbinds = [c for c in calls(h)[before:] if c.get("action") == "unbind"]
    assert sorted(c["threadId"] for c in unbinds) == sorted(set(threads))
    assert all(set(c) >= {"port", "tokenFile", "threadId"} for c in unbinds)


def test_removing_a_member_in_project_mode_calls_no_unbind(make, tmp_path):
    h = t3_make(make, tmp_path, agents=(("c1", "t3"),), tools="project")
    plan(h, {})
    h.send("c1", "ping")
    h.wait_quiet()
    h.hub.admin_remove({"agent": "c1"})
    assert not [c for c in calls(h) if c.get("action") == "unbind"]


def test_wakepack_names_the_tools_as_each_vendor_sees_them_through_t3(make, tmp_path):
    cfg_mcp, cfg_proj = {"t3": {}}, {"t3": {"tools": "project"}}
    claude = {"vendor": "t3", "id": "c1", "model": "claudeAgent/claude-haiku-5-5"}
    agy = {"vendor": "t3", "id": "g1", "model": "antigravity/gemini-3.8-flash"}
    oc = {"vendor": "t3", "id": "o1", "model": "opencode/opencode-go/muse-spark-1.3-contributor"}
    h = wakepack.tools_hint(claude, True, cfg_mcp)
    assert "mcp__t3-code__xmuse_send" in h and "ToolSearch" in h and "select:mcp__t3-code__xmuse_send" in h
    assert wakepack.tools_hint(claude, False, cfg_mcp) is None
    for fresh in (True, False):  # Antigravity: every wake, as natively
        h = wakepack.tools_hint(agy, fresh, cfg_mcp)
        assert "mcp_t3-code_xmuse_send" in h and "call_mcp_tool" not in h and "tool --agent" not in h
    h = wakepack.tools_hint(oc, True, cfg_mcp)
    assert "t3-code-<threadId>" in h and "xmuse_send" in h and 'search({query: "xmuse"})' in h
    assert wakepack.tools_hint(oc, False, cfg_mcp) is None
    # "project" mode (and a caller without a config) keeps the 1b hints
    for c in (cfg_proj, None):
        assert wakepack.tools_hint(claude, True, c) is None
        assert "call_mcp_tool" in wakepack.tools_hint(agy, True, c) and "tool --agent g1 done" in wakepack.tools_hint(agy, True, c)
        assert "tools.xmuse.xmuse_send" in wakepack.tools_hint(oc, True, c)
    assert wakepack.tools_hint({"vendor": "claude", "id": "x"}, True, cfg_mcp) is None


# ---- doctor ---------------------------------------------------------------------------------------------------

TOOLS_GENERATED = '''export const XMUSE_TOOL_SCHEMAS = [
  {
    name: "xmuse_whoami",
    description: "x",
    inputSchema: {
      type: "object",
      properties: {},
      required: [],
    },
  },
  {
    name: "xmuse_send",
    description: "x",
    inputSchema: {
      type: "object",
      properties: {
        to: { type: "string" },
        why: { type: "object", required: ["inner"] },
      },
      required: ["to", "body"],
    },
  },
];
'''


def doctor_room(tmp_path, monkeypatch, tools="t3mcp", binds=True):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XMUSE_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("XMUSE_STATE", raising=False)
    (tmp_path / "home").mkdir(exist_ok=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    state = xinit.init(ws)
    bridge = fork(tmp_path, binds)
    gen = bridge.parent.parent / doctor.GENERATED_SCHEMAS
    gen.parent.mkdir(parents=True)
    gen.write_text(TOOLS_GENERATED, encoding="utf-8")
    tok = tmp_path / "tok"
    tok.write_text("secret\n")
    cfg_path = state / "config.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["t3"] = {"port": 1, "bridge": str(bridge), "token_file": str(tok), "runtime_mode": "full-access",
                 "node": sys.executable, "tools": tools}
    cfg_path.write_text(json.dumps(cfg))
    xinit.add_agent(state, "c1", "t3", model="claudeAgent/claude-haiku-5-5")
    return ws, state, gen


def named(checks):
    return {c.name: c for c in checks}


def test_generated_tools_reads_names_and_top_level_required_only(tmp_path):
    f = tmp_path / "g.ts"
    f.write_text(TOOLS_GENERATED)
    assert doctor.generated_tools(f) == {"xmuse_whoami": [], "xmuse_send": ["to", "body"]}


def test_doctor_reports_the_mode_the_bridge_and_schema_drift(tmp_path, monkeypatch):
    ws, state, gen = doctor_room(tmp_path, monkeypatch)
    # the room's tools.json (all ten) against a fork file with two tools: drift, named
    c = named(doctor.workspace(state))
    assert c["t3 tools"].level == "ok" and "t3mcp" in c["t3 tools"].detail
    assert c["t3 bridge"].level == "ok"
    assert c["t3 tool schemas"].level == "FAIL" and "only in the hub: xmuse_inbox" in c["t3 tool schemas"].detail
    assert "xmuse_approve" not in c["t3 tool schemas"].detail  # the fork does not serve it
    # in step with tools.json (minus xmuse_approve): ok
    tools = [t for t in json.loads((state / "tools.json").read_text()) if t["name"] != "xmuse_approve"]
    lines = ['export const XMUSE_TOOL_SCHEMAS = [']
    for t in tools:
        req = ", ".join(json.dumps(r) for r in t["inputSchema"].get("required") or [])
        lines.append(f'  {{\n    name: "{t["name"]}",\n    description: "x",\n    inputSchema: {{\n      type: "object",\n'
                     f'      required: [{req}],\n    }},\n  }},')
    gen.write_text("\n".join(lines) + "\n];\n")
    assert named(doctor.workspace(state))["t3 tool schemas"].level == "ok"
    # a required parameter that differs
    gen.write_text(gen.read_text().replace('required: ["to", "body"]', 'required: ["to"]'))
    d = named(doctor.workspace(state))["t3 tool schemas"]
    assert d.level == "FAIL" and "xmuse_send requires" in d.detail


def test_doctor_fails_a_bridge_without_the_bind_module_and_skips_the_checks_in_project_mode(tmp_path, monkeypatch):
    _, state, _ = doctor_room(tmp_path, monkeypatch, binds=False)
    c = named(doctor.workspace(state))
    assert c["t3 bridge"].level == "FAIL" and "cannot bind" in c["t3 bridge"].detail
    assert "t3 tool schemas" not in c
    cfg = json.loads((state / "config.json").read_text())
    cfg["t3"]["tools"] = "project"
    (state / "config.json").write_text(json.dumps(cfg))
    c = named(doctor.workspace(state))
    assert c["t3 bridge"].level == "ok" and "t3 tool schemas" not in c and "project" in c["t3 tools"].detail
    cfg["t3"]["tools"] = "sideways"
    (state / "config.json").write_text(json.dumps(cfg))
    assert named(doctor.workspace(state))["t3 tools"].level == "FAIL"


def test_doctor_warns_about_project_xmuse_config_left_in_a_t3mcp_members_directory(tmp_path, monkeypatch):
    ws, state, _ = doctor_room(tmp_path, monkeypatch)
    assert named(doctor.workspace(state))["agent c1"].level == "ok"
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {"xmuse": {"command": "node"}}}))
    c = named(doctor.workspace(state))["agent c1"]
    assert c.level == "warn" and ".mcp.json" in c.detail and "twice" in c.detail


@pytest.mark.parametrize(("decision", "expected"), [("once", "accept"), ("reject", "decline")])
def test_room_operator_can_decide_t3_approval_without_opencode(make, tmp_path, decision, expected):
    from test_room import act, call, view

    h = t3_make(make, tmp_path)
    assert "opencode" not in h.hub.engine.drivers
    with db.tx(h.conn()) as c:
        c.execute("insert into approvals(id, agent_id, vendor_session, action, resources, created_at)"
                  " values(?,?,?,?,?,?)", ("req-1", "c1", "t-1", "command", '["echo ok"]', db.now()))
    status, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert status == 200
    operator = issued["operator_token"]
    assert [a["id"] for a in view(h, operator)[1]["approvals"]] == ["req-1"]
    assert act(h, operator, act="approve", id="req-1", decision=decision) == (200, {"ok": True})
    assert view(h, operator)[1]["approvals"] == []
    assert act(h, operator, act="approve", id="unknown", decision=decision)[0] == 404
    assert act(h, operator, act="approve", id="req-1", decision=decision)[0] == 400
    request, = calls(h)
    assert (request["action"], request["threadId"], request["requestId"], request["decision"]) == (
        "approve", "t-1", "req-1", expected)
    assert h.q("select decision from approvals where id='req-1'") == [{"decision": decision}]


@pytest.mark.parametrize("stop_ok", [True, False])
def test_interrupted_t3_turn_expires_only_its_pending_requests_after_confirmed_stop(
        make, tmp_path, monkeypatch, stop_ok):
    h = t3_make(make, tmp_path)
    driver = h.hub.engine.drivers["t3"].headless
    if not stop_ok:
        monkeypatch.setattr(driver, "stop_thread", lambda *args, **kwargs: {"ok": False})
    plan(h, {"events": [
        {"event": "run_started", "threadId": "t-1", "runId": "r-1"},
        {"event": "approval_request", "threadId": "t-1", "requestId": "closed"},
        {"event": "approval_resolved", "requestId": "closed", "decision": "decline"},
        {"event": "approval_request", "threadId": "t-1", "requestId": "open"},
    ], "sleep": 10})
    h.send("c1", "check")
    h.wait(lambda: h.q("select 1 from approvals where id='open'"), what="pending request")
    h.hub.engine.stop("c1")
    h.wait_quiet()
    assert h.turns()[0]["state"] == "interrupted"
    assert h.q("select id, state, decision from approvals order by id") == [
        {"id": "closed", "state": "decided", "decision": "decline"},
        {"id": "open", "state": "decided" if stop_ok else "pending", "decision": "expired" if stop_ok else None},
    ]


def test_t3_room_confirmation_wakes_original_thread_despite_early_inbox_and_ack(make, tmp_path):
    from test_room import act, call, view
    from xmuse import align, mail

    h = t3_make(make, tmp_path)
    h.add_raw("planner", "t3", {"model": "codex/test"})
    plan(h, {}, {"state": str(h.state), "as": "c1", "calls": [
        ["xmuse_done", {"summary": "Offsets checked", "next": "none"}],
    ]})
    status, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert status == 200
    operator = issued["operator_token"]
    status, first = act(h, operator, act="say", to="#room", text="Prepare the parser", mentions=["c1"])
    assert status == 200
    h.wait_quiet()
    initial, = calls(h)

    # A curator proposal and a planner's handoff share the existing room. No planner turn is run.
    with db.tx(h.conn()) as c:
        proposal = align.add(c, "decision", "thread:#room", "#room", "Offsets use bytes", first["id"],
                             "curate", status="proposed")
    dep = f"E{proposal}"
    task = h.hub.tool("planner", "xmuse_send", {
        "to": "#room", "mentions": ["c1"], "kind": "handoff", "depends_on": [dep],
        "body": "Implement the agreed offsets", "why": {
            "what": "parser", "why": "consistent offsets", "tradeoff": "none",
            "open_questions": "none", "next_action": "Update the tokenizer",
        },
    })
    assert task["blocked"] == ["c1"] and not task["woken"]
    before = view(h, operator)[1]
    assert [a["id"] for a in before["approvals"]] == [dep]
    assert next(m for m in before["members"] if m["id"] == "c1")["unread"] == 0
    assert mail.pending(h.conn(), "c1") == {"pending": 0, "mentions": 0}
    # A session may poll its inbox while the operator is still reviewing the dependency.
    inbox = h.hub.tool("c1", "xmuse_inbox", {"unread_only": False})
    ack = h.hub.tool("c1", "xmuse_ack", {"ids": [task["id"]]})
    assert h.q("select state, read_at, acked_at from deliveries where recipient='c1' and message_id=?",
               task["id"]) == [{"state": "blocked", "read_at": None, "acked_at": None}]
    assert len(calls(h)) == 1
    assert act(h, operator, act="approve", id=dep, decision="once") == (200, {"ok": True})
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["c1", "c1"]
    assert task["id"] not in [m["id"] for m in inbox] and ack == {"acked": 0}
    _, resumed = calls(h)
    assert resumed["threadId"] == initial["threadIdForNew"]
    assert resumed["bind"] == initial["bind"] and resumed["bind"]["xmuseThreadId"] == "#room"
    assert f"{dep} [decision] Offsets use bytes" in resumed["text"]
    assert f"{task['entries'][0]} [assignment] Implement the agreed offsets -> c1 (needs {dep})" in resumed["text"]
    assert "next_action: Update the tokenizer" in resumed["text"]
    assert h.turns()[-1]["align_mode"] == "delta"
    assert h.q("select state from deliveries where recipient='c1' and message_id=?", task["id"]) == [{"state": "done"}]
    assert align.watermark(h.conn(), h.turns()[-1]["session_id"]) == align.current_seq(h.conn())


def test_t3_room_verified_dependency_resumes_only_the_consumer(make, tmp_path):
    from hashlib import sha256
    from test_room import act, call, view

    h = t3_make(make, tmp_path, agents=(("reader", "t3"), ("maker", "t3"), ("observer", "t3")), milestones=True)
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]
    digest, digest2 = (sha256(facts).hexdigest() for facts in (b"unit=ms", b"unit=ms; rounded"))
    command = "grep -Fx unit=ms contract.txt"

    def dep(action, **args):
        return ["xmuse_dependency", {"thread": "#room", "action": action, **args}]

    def turn(name, *actions, **options):
        return {"state": str(h.state), "as": name, **options, "calls": [
            *actions, ["xmuse_done", {"summary": "checkpoint", "next": "none"}]]}

    proof = [{"event": "turn_item", "item": {"type": "command_execution", "status": "completed",
              "input": f"/bin/bash -lc '{command}'", "output": "unit=ms", "exitCode": 0}}]
    plan(h, turn("reader", dep("need", step="convert", candidate="maker", requirement="private request")),
         turn("maker", dep("claim", consumer="reader", step="convert", key="units"),
              dep("publish", key="units", version=1, facts="unit=ms", test=command), events=proof, pause=0.25),
         turn("reader", dep("pull", step="convert"), dep("adopt", step="convert", version=1, digest=digest)),
         turn("maker", dep("publish", key="units", version=2, facts="unit=ms; rounded", test=command),
              events=proof, pause=0.25),
         turn("reader", dep("adopt", step="convert", version=2, digest=digest2)))
    # The need wakes its idle candidate, whose artifact wakes the reader; so does the revision of an adopted artifact.
    for who, version, sha in [("reader", 1, digest), ("maker", 2, digest2)]:
        assert act(h, operator, act="say", to="#room", text="checkpoint", mentions=[who])[0] == 200
        h.wait_quiet()
        step, = view(h, operator)[1]["dependencies"]
        assert step["status"] == "adopted" and step["digest"] == sha
        assert step["adopted"] == step["version"] == version
        assert "private request" not in str(step) and "unit=ms" not in str(step)
    assert [t["agent_id"] for t in h.turns()] == ["reader", "maker", "reader", "maker", "reader"]
    initial, producer, resumed, revised, reviewed = [c for c in calls(h) if "action" not in c]
    assert "private request" in producer["text"] and "units v2" in reviewed["text"]
    assert resumed["threadId"] == initial["threadIdForNew"] and resumed["bind"] == initial["bind"]
    assert "unit=ms" in resumed["text"] and digest in resumed["text"]
    assert revised["threadId"] == producer["threadIdForNew"]


def test_init_milestones_preserves_existing_room_and_refreshes_manifest(tmp_path, monkeypatch):
    from xmuse import cli

    ws, state, _ = doctor_room(tmp_path, monkeypatch)
    initial = json.loads((state / "config.json").read_text())
    assert "xmuse_dependency" not in {x["name"] for x in json.loads((state / "tools.json").read_text())}
    cli.main(["init", str(ws), "--milestones"])
    cli.main(["init", str(ws)])
    assert json.loads((state / "config.json").read_text()) == {**initial, "milestones": True}
    assert "xmuse_dependency" in {x["name"] for x in json.loads((state / "tools.json").read_text())}


def test_codex_antigravity_revision_handoff_replays_snapshot_then_delta(make, tmp_path):
    """Script the MCP replies, then inspect the actual prompts and deliveries independently."""
    h = t3_make(make, tmp_path, agents=(("observer", "t3"),), milestones=True)
    h.add_raw("gpt", "t3", {"model": "codex/gpt-test"})
    h.add_raw("peer", "t3", {"model": "antigravity/gemini-test"})
    v1, v2 = "banner v1 | JADE | K49", "banner v2 | AMBER | P83"

    def send(kind, body, mentions, **extra):
        return ["xmuse_send", {"to": "#room", "kind": kind, "body": body, "mentions": mentions, **extra}]

    def turn(actor, summary, *messages):
        return {"state": str(h.state), "as": actor, "result": {"nativeId": f"fixture-{actor}"},
                "calls": [*messages, ["xmuse_done", {"summary": summary, "next": "none"}]]}

    def handoff(entry):
        return send("handoff", f"Read the decision {entry}", ["peer"], depends_on=[entry],
                    why={"what": "banner", "why": "verify revision", "tradeoff": "text only",
                         "open_questions": "none", "next_action": "report the active text"})

    plan(h, turn("gpt", "first", send("decision", v1, []), handoff("E1")),
         turn("peer", "received", send("message", f"ACK E1 {v1}", ["gpt"])),
         turn("gpt", "revised", send("decision", v2, [], supersedes="E1"), handoff("E3")),
         turn("peer", f"FINAL E3 {v2}"))
    h.send("#room", "start", mentions=["gpt"])
    h.wait_quiet()
    turns = h.turns()
    assert [(t["agent_id"], t["state"]) for t in turns] == [
        (who, "succeeded") for who in ("gpt", "peer", "gpt", "peer")]
    first, read, ack, revised = calls(h)
    for before, after, vendor in [(first, ack, "codex"), (read, revised, "antigravity")]:
        assert before["instanceId"] == after["instanceId"] == vendor
        assert before["threadIdForNew"] == after["threadId"] and before["bind"] == after["bind"]
    assert turns[1]["align_mode"] == "snapshot" and turns[3]["align_mode"] == "delta"
    assert f"E1 [decision] {v1}" in read["text"] and v2 not in read["text"]
    assert f"ACK E1 {v1}" in ack["text"]
    assert f"+ E3 [decision] {v2}" in revised["text"] and "superseded E1 (by E3)" in revised["text"]
    assert "needs E3" in revised["text"] and "E1 [decision]" not in revised["text"]
    assert not h.q("select 1 from deliveries where recipient='observer' and wake=1")


def test_member_action_is_unicast_and_keeps_native_arguments_out_of_room(make, tmp_path):
    from test_room import act, call, view

    h = t3_make(make, tmp_path, wake="all")
    h.add_raw("other", "t3", {"model": "antigravity/gemini-3.8-flash"})
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]
    plan(h, {}, {}, {}, {})
    assert act(h, operator, act="say", to="#room", text="warmup", mentions=["c1"])[0] == 200
    h.wait_quiet()
    sessions = view(h, operator)[1]["t3Sessions"]
    seat = next(s for s in sessions if s["agentId"] == "c1")
    payload = dict(act="invoke", to="#room", mentions=["c1"], text="$check private-args",
                   invocation=dict(seat, kind="skill", name="check"))
    for bad in ({"mentions": []}, {"mentions": ["c1", "other"]}, {"text": "/other"},
                *({"invocation": {**payload["invocation"], k: "wrong"}} for k in
                  ("threadId", "instanceId", "cwd", "agentId", "xmuseThreadId", "sessionKey"))):
        assert act(h, operator, **{**payload, **bad})[0] == 400
    before = len(calls(h))
    seen = h.q("select * from seen")
    status, receipt = act(h, operator, **payload)
    assert status == 200, receipt
    h.wait_quiet()
    action, = calls(h)[before:]
    assert action["threadId"] == seat["threadId"] and action["text"] == "$check private-args"
    assert action["invocation"] == {"name": "check", "kind": "skill", "nativeId": "native-1"}
    assert h.q("select recipient from deliveries where message_id=?", receipt["id"]) == [{"recipient": "c1"}]
    assert "private-args" not in str(view(h, operator)[1]["timeline"])
    assert h.q("select * from seen") == seen

    # Crash after admission but before a receipt. The native command is not safe to replay.
    from xmuse.engine import Engine

    h.stop_hub()
    conn = h.conn()
    conn.execute("update turns set state='running' where id in (select turn_id from deliveries where message_id=?)",
                 (receipt["id"],))
    conn.execute("update deliveries set state='admitted' where message_id=?", (receipt["id"],))
    Engine(h.state, {}, lambda: conn, {}, h.ws)
    assert conn.execute("select state from deliveries where message_id=?", (receipt["id"],)).fetchone()[0] == "failed"
    assert conn.execute("select 1 from messages where body like '%未自动重试%'").fetchone()


def test_human_group_messages_deliver_passively_and_accumulated_context_reads_on_later_wake(make, tmp_path):
    from test_room import act, call, view

    h = t3_make(make, tmp_path, agents=(("iris", "t3"), ("moss", "t3"), ("observer", "t3")), wake="all")
    with db.tx(h.conn()) as c:
        c.execute("insert into room(id, name, dir, host, created_at) values('r-chat', 'chat', ?, 'observer', ?)",
                  (str(h.ws), db.now()))
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]
    plan(h, {}, {}, {})

    # Create #room with a thread owner to confirm neither owner, host, nor wake=all wakes unmentioned members.
    st, m1 = act(h, operator, act="say", to="#room", text="背景约定：TOKEN=PASSIVE-99", mentions=[])
    assert st == 200
    assert h.admin("thread", id="#room", owner="observer")["result"]["ok"]
    h.wait_quiet()
    assert h.turns() == []
    assert {r["recipient"]: (r["wake"], r["state"], r["read_at"]) for r in h.q(
        "select recipient, wake, state, read_at from deliveries where message_id=?", m1["id"])} == {
        "iris": (0, "passive", None), "moss": (0, "passive", None), "observer": (0, "passive", None)}

    # Invalid @mention sent explicitly is rejected; unresolved @text with mentions=[] never broadcasts.
    assert act(h, operator, act="say", to="#room", text="@ghost 你好", mentions=["ghost"])[0] == 400
    st, m_bad = act(h, operator, act="say", to="#room", text="@ghost @al 你好", mentions=[])
    assert st == 200
    h.wait_quiet()
    assert h.turns() == []
    assert {r["wake"] for r in h.q("select wake from deliveries where message_id=?", m_bad["id"])} == {0}

    # Explicit valid @iris wakes ONLY iris, delivering accumulated passive #room messages on turn 1.
    st, m2 = act(h, operator, act="say", to="#room", text="@iris 请复述背景约定", mentions=["iris"])
    assert st == 200
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["iris"]
    turn1_prompt = calls(h)[0]["text"]
    assert "背景约定：TOKEN=PASSIVE-99" in turn1_prompt and "@iris 请复述背景约定" in turn1_prompt
    # Only iris marked #room passive messages read; moss and observer still have unread passive deliveries.
    read_map = {r["recipient"]: r["read_at"] is not None for r in h.q(
        "select recipient, read_at from deliveries where message_id=?", m1["id"])}
    assert read_map == {"iris": True, "moss": False, "observer": False}

    # Accumulate another passive message in #room, one retracted message, and one passive message in #other.
    st, m3 = act(h, operator, act="say", to="#room", text="第二段背景：TOKEN=PASSIVE-100", mentions=[])
    assert st == 200
    st, m_ret = act(h, operator, act="say", to="#room", text="待撤回：SECRET-GONE", mentions=[])
    assert st == 200
    assert act(h, operator, act="retract", id=m_ret["id"])[0] == 200
    st, m_other = act(h, operator, act="say", to="#other", text="别的频道消息", mentions=[])
    assert st == 200
    h.wait_quiet()
    assert len(h.turns()) == 1  # zero wakes from all passive sends

    # Resumed session turn for iris receives PASSIVE-100 (not PASSIVE-99 again, not retracted),
    # and keeps #other unread for xmuse_inbox.
    st, m4 = act(h, operator, act="say", to="#room", text="@iris 读取第二段", mentions=["iris"])
    assert st == 200
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["iris", "iris"]
    turn2_prompt = calls(h)[1]["text"]
    assert "第二段背景：TOKEN=PASSIVE-100" in turn2_prompt
    assert "TOKEN=PASSIVE-99" not in turn2_prompt
    assert "SECRET-GONE" not in turn2_prompt
    assert "Also 1 unread message(s)" in turn2_prompt
    assert h.q("select read_at from deliveries where message_id=? and recipient='iris'",
               m_other["id"]) == [{"read_at": None}]

    # Waking moss later delivers all accumulated non-retracted #room messages in chronological order.
    st, _ = act(h, operator, act="say", to="#room", text="@moss 汇总前面内容", mentions=["moss"])
    assert st == 200
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["iris", "iris", "moss"]
    moss_prompt = calls(h)[2]["text"]
    assert "背景约定：TOKEN=PASSIVE-99" in moss_prompt
    assert "第二段背景：TOKEN=PASSIVE-100" in moss_prompt
    assert "SECRET-GONE" not in moss_prompt
    assert moss_prompt.index("TOKEN=PASSIVE-99") < moss_prompt.index("TOKEN=PASSIVE-100")
    assert view(h, operator)[1]["approvals"] == []


def test_approvals_expose_structured_trigger_message_and_keep_unlinked_safe(make, tmp_path):
    from test_room import act, call, view
    from xmuse import align

    h = t3_make(make, tmp_path, agents=(("iris", "t3"), ("moss", "t3")))
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]
    plan(h, {
        "events": [
            {"event": "run_started", "threadId": "t-iris-1", "runId": "r-1"},
            {"event": "approval_request", "threadId": "t-iris-1", "requestId": "req-linked",
             "kind": "command_execution", "prompt": "Run pytest", "currentRun": True},
            {"event": "approval_request", "threadId": "t-iris-1", "requestId": "req-stale-run",
             "kind": "command_execution", "prompt": "Old run command", "currentRun": False},
        ],
        "wait_approved": "req-linked",
    })
    st, trigger = act(h, operator, act="say", to="#room", text="@iris 请运行测试", mentions=["iris"])
    assert st == 200
    h.wait(lambda: len(h.q("select id from approvals where state='pending'")) == 2, what="both approvals pending")

    # Add an alignment proposal referencing `trigger`, a paused member (`resume:moss`), and a share approval.
    with db.tx(h.conn()) as c:
        eid = align.add(c, "decision", "thread:#room", "#room", "use passive default", trigger["id"],
                        "iris", status="proposed")
        c.execute("update agents set paused=1 where id='moss'")
    st, dm_msg = act(h, operator, act="say", to="moss", text="private dm secret")
    assert st == 200
    h.hub.tool("moss", "xmuse_share", {"message_id": dm_msg["id"], "to": "#room", "why": "share context"})

    _, snap = view(h, operator)
    by_id = {a["id"]: a for a in snap["approvals"]}
    assert by_id["req-linked"]["thread"] == "#room" and by_id["req-linked"]["message_id"] == trigger["id"]
    assert "message_id" not in by_id["req-stale-run"]
    assert by_id[f"E{eid}"]["thread"] == "#room" and by_id[f"E{eid}"]["message_id"] == trigger["id"]
    assert "message_id" not in by_id["resume:moss"]
    share_item = next(a for a in snap["approvals"] if a["kind"] == "share")
    assert share_item["thread"] == "dm:human+moss" and share_item["message_id"] == dm_msg["id"]

    assert act(h, operator, act="approve", id="req-linked", decision="once") == (200, {"ok": True})
    h.wait_quiet()


def test_failed_t3_start_preserves_passive_read_at_and_delivers_on_retry(make, tmp_path):
    """Dot's CEDAR-7Q4 failure-retry bug: failing before native delivery must not consume passive read_at
    or leave a phantom current session row; retry must still carry CEDAR-7Q4 (both fresh and resumed)."""
    from test_room import act, call

    h = t3_make(make, tmp_path, agents=(("gpt", "t3"), ("observer", "t3")))
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]

    # Step 0 fails before reaching native T3 (unregistered project); Step 1 succeeds on fresh retry;
    # Step 2 fails on resumed session; Step 3 succeeds on resumed retry.
    plan(
        h,
        {"result": {"ok": False, "threadId": None, "sent": False, "stopped": False,
                    "error": "no T3 project at /tmp/test: run t3 project add"}},
        {"state": str(h.state), "as": "gpt", "calls": [
            ["xmuse_send", {"to": "#room", "body": "CEDAR-7Q4"}],
            ["xmuse_done", {"summary": "replied on fresh retry", "next": "none"}],
        ]},
        {"result": {"ok": False, "sent": False, "stopped": False, "error": "bridge disconnected"}},
        {"state": str(h.state), "as": "gpt", "calls": [
            ["xmuse_send", {"to": "#room", "body": "PINE-9K1"}],
            ["xmuse_done", {"summary": "replied on resumed retry", "next": "none"}],
        ]},
    )

    st, note1 = act(h, operator, act="say", to="#room", text="Team note: banner code is CEDAR-7Q4.")
    assert st == 200
    h.wait_quiet()
    assert h.turns() == []

    # First wake fails before delivery.
    st, _ = act(h, operator, act="say", to="#room", text="@gpt reply with the banner code", mentions=["gpt"])
    assert st == 200
    h.wait_quiet()
    assert [(t["agent_id"], t["state"]) for t in h.turns()] == [("gpt", "failed")]
    # Passive note #1 must still be unread and no phantom vendor_session=None current session may remain.
    assert h.q("select read_at from deliveries where message_id=? and recipient='gpt'", note1["id"]) == [{"read_at": None}]
    assert h.q("select id from sessions where agent_id='gpt' and state='current' and vendor_session is null") == []

    # A mention cannot silently override a pause. Resume retries the original queued work.
    assert h.q("select paused from agents where id='gpt'") == [{"paused": 1}]
    assert h.q("select 1 from messages where body like '%xmuse resume --agent gpt%'")
    st, _ = act(h, operator, act="say", to="#room", text="@gpt retry banner code", mentions=["gpt"])
    assert st == 200
    h.wait_quiet()
    assert len(h.turns()) == 1
    h.admin("resume", agent="gpt")
    h.wait_quiet()
    assert [(t["agent_id"], t["state"]) for t in h.turns()] == [("gpt", "failed"), ("gpt", "succeeded")]
    retry_call = calls(h)[1]
    assert retry_call["threadId"] is None  # fresh retry, not fooled by a phantom session
    assert "CEDAR-7Q4" in retry_call["text"]
    assert retry_call["text"].count("@gpt reply with the banner code") == 1
    assert h.q("select read_at from deliveries where message_id=? and recipient='gpt'", note1["id"])[0]["read_at"] is not None

    # Resumed session failure-retry must also keep unread passive messages until turn succeeds.
    st, note2 = act(h, operator, act="say", to="#room", text="Second note: PINE-9K1.")
    assert st == 200
    st, _ = act(h, operator, act="say", to="#room", text="@gpt read PINE-9K1", mentions=["gpt"])
    assert st == 200
    h.wait_quiet()
    assert h.turns()[-1]["state"] == "failed"
    assert h.q("select read_at from deliveries where message_id=? and recipient='gpt'", note2["id"]) == [{"read_at": None}]

    st, _ = act(h, operator, act="say", to="#room", text="@gpt retry PINE-9K1", mentions=["gpt"])
    assert st == 200
    h.wait_quiet()
    assert h.turns()[-1]["state"] == "succeeded"
    resumed_retry = calls(h)[3]
    assert resumed_retry["threadId"] is not None
    assert "PINE-9K1" in resumed_retry["text"]
    assert h.q("select read_at from deliveries where message_id=? and recipient='gpt'", note2["id"])[0]["read_at"] is not None


def test_ordinary_agent_group_reply_never_wakes_while_explicit_mentions_and_handoffs_do(make, tmp_path):
    """Dot's MAPLE-82F / #9 bug: ordinary agent group messages with mentions=[] must NOT wake other agents
    even when resolving an earlier question entry, under wake='all', or with thread.owner set; explicit @
    and structured handoffs with depends_on remain intact."""
    from test_room import act, call

    h = t3_make(make, tmp_path, agents=(("gpt", "t3"), ("observer", "t3")), wake="all")
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]

    # Turn 1 (gpt): opens a question E1 on done (just like Dot's Turn 2 #6).
    # Turn 2 (observer): replies MAPLE-82F with mentions=[], reply_to=human_msg, resolves=["E1"] (Dot's #9).
    # Turn 3 (gpt): woken ONLY by explicit mention later.
    # Turn 4 (observer): woken by released structured handoff (depends_on).
    plan(
        h,
        {"state": str(h.state), "as": "gpt", "calls": [
            ["xmuse_done", {"summary": "asked question", "next": "human",
                            "declares": [{"kind": "question", "statement": "What is the banner code?"}]}],
        ]},
        {"state": str(h.state), "as": "observer", "calls": [
            ["xmuse_send", {"to": "#room", "body": "MAPLE-82F", "resolves": ["E1"]}],
            ["xmuse_done", {"summary": "posted MAPLE-82F", "next": "none"}],
        ]},
        {"state": str(h.state), "as": "gpt", "calls": [
            ["xmuse_done", {"summary": "explicit mention handled", "next": "none"}],
        ]},
        {"state": str(h.state), "as": "observer", "calls": [
            ["xmuse_done", {"summary": "question seen", "next": "none"}],
        ]},
        {"state": str(h.state), "as": "observer", "calls": [
            ["xmuse_done", {"summary": "handoff handled", "next": "none"}],
        ]},
    )

    assert act(h, operator, act="say", to="#room", text="@gpt check", mentions=["gpt"])[0] == 200
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["gpt"]
    assert h.admin("thread", id="#room", owner="gpt")["result"]["ok"]

    assert act(h, operator, act="say", to="#room", text="QA status: MAPLE-82F.")[0] == 200
    assert act(h, operator, act="say", to="#room", text="@observer post code", mentions=["observer"])[0] == 200
    h.wait_quiet()
    # Strictly NO extra gpt turn from observer's ordinary reply MAPLE-82F (despite resolves=['E1'], wake='all', owner='gpt').
    assert [t["agent_id"] for t in h.turns()] == ["gpt", "observer"]
    [maple_msg] = h.q("select id from messages where sender='observer' and body='MAPLE-82F'")
    assert h.q("select recipient, wake, state from deliveries where message_id=?", maple_msg["id"]) == [
        {"recipient": "gpt", "wake": 0, "state": "passive"}
    ]
    assert h.q("select status from entries where id=1")[0]["status"] == "resolved"

    # Explicit @mention from agent still wakes target.
    explicit = h.tool("observer", "xmuse_send", to="#room", body="please check @gpt", mentions=["gpt"])["result"]
    assert explicit["woken"] == ["gpt"]
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["gpt", "observer", "gpt"]

    # Structured handoff with depends_on is NEVER downgraded to an ordinary passive message.
    # Use a human-created dependency question (or decision) so only the released handoff wakes observer.
    why = {"what": "integrate", "why": "spec", "tradeoff": "none", "open_questions": "none", "next_action": "verify"}
    q_dep = h.tool("gpt", "xmuse_send", to="#room", body="blocking dep?", kind="question")["result"]["entries"]
    h.wait_quiet()
    turns_before_handoff = len(h.turns())
    ho = h.tool("gpt", "xmuse_send", to="#room", body="run downstream", kind="handoff", why=why,
                mentions=["observer"], depends_on=q_dep)["result"]
    assert ho.get("blocked") == ["observer"]
    h.wait_quiet()
    assert len(h.turns()) == turns_before_handoff  # still blocked
    rel = h.tool("gpt", "xmuse_send", to="#room", body="dep done", resolves=q_dep)["result"]
    assert rel.get("released") == ["observer"]
    h.wait_quiet()
    assert len(h.turns()) == turns_before_handoff + 1 and h.turns()[-1]["agent_id"] == "observer"


def test_readonly_history_tool_reads_uninjected_already_read_and_post_failure_messages_with_auth(make, tmp_path):
    """Active read-only history lookup (`xmuse_thread`) works independently of auto-wakepack:
    returns passive/uninjected, already-read, and pre-failure messages, supports pagination/query,
    excludes retracted text, never mutates read_at or wakes anyone, and enforces thread authorization."""
    from test_room import act, call

    h = t3_make(make, tmp_path, agents=(("gpt", "t3"), ("observer", "t3")))
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]

    # 1. Passive messages never woken (including one that will be retracted, and one before a failed start).
    m1 = act(h, operator, act="say", to="#room", text="OLD-NOTE-1: baseline")[1]
    m2 = act(h, operator, act="say", to="#room", text="SECRET-RETRACTED-NOTE")[1]
    m3 = act(h, operator, act="say", to="#room", text="MID-NOTE-2: CEDAR-7Q4")[1]
    assert act(h, operator, act="retract", id=m2["id"])[0] == 200

    # Mark m1 already read AND acked for observer to prove xmuse_thread still returns already-read history.
    with db.tx(h.conn()) as c:
        c.execute("update deliveries set read_at=100, acked_at=100 where message_id=? and recipient='observer'",
                  (m1["id"],))

    # Create a failed startup attempt for gpt before querying history.
    plan(h, {"result": {"ok": False, "threadId": None, "sent": False, "error": "startup failed"}})
    act(h, operator, act="say", to="#room", text="@gpt trigger failure", mentions=["gpt"])
    h.wait_quiet()
    assert h.turns()[-1]["state"] == "failed"

    # Also create an unauthorized private group (#secret without observer) and a private DM (gpt+human).
    assert act(h, operator, act="thread_new", id="#secret", members=["gpt"])[0] == 200
    assert act(h, operator, act="say", to="#secret", text="TOP-SECRET-GROUP")[0] == 200
    assert act(h, operator, act="say", to="gpt", text="TOP-SECRET-DM")[0] == 200
    h.wait_quiet()

    # Snapshot read_at and turns before read-only history calls.
    before_reads = h.q("select id, read_at from deliveries order by id")
    before_turns = len(h.turns())

    # Observer actively queries #room history (includes already-read m1, passive m3, excludes retracted m2).
    page1 = h.tool("observer", "xmuse_thread", id="#room", limit=2)["result"]
    assert len(page1["messages"]) == 2
    assert page1["has_more"] is True
    assert isinstance(page1["oldest_id"], int)
    page2 = h.tool("observer", "xmuse_thread", id="#room", limit=10, before=page1["oldest_id"])["result"]
    all_bodies = [m["body"] for m in page2["messages"]] + [m["body"] for m in page1["messages"]]
    assert "OLD-NOTE-1: baseline" in all_bodies
    assert "MID-NOTE-2: CEDAR-7Q4" in all_bodies
    assert "SECRET-RETRACTED-NOTE" not in all_bodies

    # Post-failure seat (gpt) can also actively search history directly.
    found = h.tool("gpt", "xmuse_thread", id="#room", query="CEDAR-7Q4")["result"]
    assert [m["body"] for m in found["messages"]] == ["MID-NOTE-2: CEDAR-7Q4"]

    # Strictly read-only: zero read_at mutations and zero wakes/turns triggered.
    assert h.q("select id, read_at from deliveries order by id") == before_reads
    assert len(h.turns()) == before_turns

    # Strict authorization boundaries: observer cannot read #secret or dm:gpt+human.
    assert h.tool("observer", "xmuse_thread", id="#secret")["error"]["code"] == "unknown_thread"
    assert h.tool("observer", "xmuse_thread", id="dm:gpt+human")["error"]["code"] == "unknown_thread"


def test_t3_public_progress_projects_real_events_without_leaking_reasoning_secrets_or_waking(make, tmp_path):
    """Real T3 progress events surface in room view scoped by member/turn/thread, strip hidden reasoning
    and credentials defensively, never trigger wakes or formal messages, and keep private threads isolated."""
    from test_room import act, call, view

    h = t3_make(make, tmp_path, agents=(("gpt", "t3"), ("observer", "t3")))
    _, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    operator = issued["operator_token"]
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJncHQifQ.secretSignature99"

    plan(h, {
        "events": [
            {"event": "run_started", "threadId": "t-gpt-1", "runId": "r-1"},
            {"event": "progress", "threadId": "t-gpt-1", "runId": "r-1",
             "phase": "command", "tools": 2, "lastTool": "command_execution",
             "items": [
                 {"id": "i1", "kind": "thinking", "status": "completed",
                  "label": "LEAKED_REASONING_ATTEMPT", "detail": "HIDDEN_COT"},
                 {"id": "i2", "kind": "inspect", "status": "completed",
                  "tool": "xmuse_thread", "label": "已查历史 #room", "detail": "读取 2 条记录"},
                 {"id": "i3", "kind": "command", "status": "in_progress",
                  "tool": "command_execution",
                  "label": f"curl -H Bearer {jwt} API_KEY=sk-1234567890abcdef",
                  "detail": "/tmp/state/tokens/gpt"},
             ]},
            {"event": "approval_request", "threadId": "t-gpt-1", "requestId": "req-hold-prog",
             "kind": "command_execution", "prompt": "pytest -q", "currentRun": True},
        ],
        "wait_approved": "req-hold-prog",
        "after_events": [
            {"event": "progress", "threadId": "t-gpt-1", "runId": "r-1",
             "phase": "command", "tools": 2, "lastTool": "command_execution",
             "items": [
                 {"id": "i1", "kind": "thinking", "status": "completed", "label": "已思考"},
                 {"id": "i2", "kind": "inspect", "status": "completed",
                  "tool": "xmuse_thread", "label": "已查历史 #room", "detail": "读取 2 条记录"},
                 {"id": "i3", "kind": "command", "status": "completed",
                  "tool": "command_execution", "label": "pytest -q", "detail": "exit 0 · 2 passed"},
             ]},
        ],
        "state": str(h.state), "as": "gpt", "calls": [
            ["xmuse_send", {"to": "#room", "body": "done checking"}],
            ["xmuse_done", {"summary": "checked", "next": "none"}],
        ],
    })

    st, _ = act(h, operator, act="say", to="#room", text="@gpt run check", mentions=["gpt"])
    assert st == 200
    h.wait(lambda: any(a["id"] == "req-hold-prog" for a in h.q("select id from approvals where state='pending'")),
           what="gpt paused on approval with live progress")

    _, live_view = view(h, operator)
    raw_live = json.dumps(live_view, ensure_ascii=False)
    # Hidden reasoning and secrets must NEVER appear in room view.
    assert "LEAKED_REASONING_ATTEMPT" not in raw_live
    assert "HIDDEN_COT" not in raw_live
    assert jwt not in raw_live
    assert "sk-1234567890abcdef" not in raw_live
    assert "/tokens/gpt" not in raw_live

    gpt_member = next(m for m in live_view["members"] if m["id"] == "gpt")
    assert gpt_member["progress"] is not None
    assert gpt_member["progress"]["thread"] == "#room"
    assert [it["kind"] for it in gpt_member["progress"]["items"]] == ["thinking", "inspect", "command"]
    assert gpt_member["progress"]["items"][0]["label"] == "已思考"
    assert "detail" not in gpt_member["progress"]["items"][0]

    [tp] = live_view["turn_progress"]
    assert (tp["member"], tp["thread"], tp["status"]) == ("gpt", "#room", "running")
    # Progress must NEVER create formal chat messages or wake observer.
    assert [t["agent_id"] for t in h.turns()] == ["gpt"]
    assert h.q("select id from messages where body like '%已查历史%'") == []

    # Reject approval and let turn finish cleanly.
    assert act(h, operator, act="approve", id="req-hold-prog", decision="reject") == (200, {"ok": True})
    h.wait_quiet()
    assert [t["agent_id"] for t in h.turns()] == ["gpt"]  # observer still never woken

    _, after_view = view(h, operator)
    gpt_after = next(m for m in after_view["members"] if m["id"] == "gpt")
    assert gpt_after["progress"] is None  # members[].progress clears on turn end (H4)
    [tp_done] = after_view["turn_progress"]
    assert tp_done["status"] == "succeeded"
    assert tp_done["items"][-1]["detail"] == "exit 0 · 2 passed"
