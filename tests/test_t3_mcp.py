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
