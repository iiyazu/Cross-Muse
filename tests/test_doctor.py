"""`xmuse doctor`: each main check finds its problem and names the fix; it never changes anything."""
import io
import json
import subprocess

import pytest

from conftest import wsl_hub

from xmuse import doctor, init as xinit


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XMUSE_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("XMUSE_STATE", raising=False)
    (tmp_path / "home").mkdir()
    w = tmp_path / "ws"
    w.mkdir()
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    return w


def by_name(checks):
    return {c.name: c for c in checks}


def snapshot(ws):
    return {p: p.read_bytes() for p in ws.rglob("*") if p.is_file() and ".git/" not in str(p)}


def test_fresh_workspace_is_clean(ws):
    state = xinit.init(ws)
    xinit.add_agent(state, "c1", "claude")
    c = by_name(doctor.workspace(state))
    for name in ("tools.json", "skill", "AGENTS.md", "agent c1"):
        assert c[name].level == "ok", c[name]
    assert c["hub"].level == "warn" and "hub start" in c["hub"].fix


def test_stale_files_are_reported_with_the_fix_and_left_alone(ws):
    state = xinit.init(ws)
    xinit.add_agent(state, "c1", "claude")
    (ws / ".claude/skills/xmuse-collab/SKILL.md").write_text("old skill", encoding="utf-8")
    (ws / "AGENTS.md").write_text("# mine\n", encoding="utf-8")
    mcp = json.loads((ws / ".mcp.json").read_text(encoding="utf-8"))
    mcp["mcpServers"]["xmuse"]["env"]["XMUSE_STATE"] = "/elsewhere"
    (ws / ".mcp.json").write_text(json.dumps(mcp), encoding="utf-8")
    (state / "hub.json").write_text(json.dumps({"pid": 99999999, "port": 1}), encoding="utf-8")
    before = snapshot(ws)
    c = by_name(doctor.workspace(state))
    assert c["skill"].level == "warn" and ".claude/skills" in c["skill"].detail and "xmuse init" in c["skill"].fix
    assert c["AGENTS.md"].level == "warn"
    assert c["agent c1"].level == "FAIL" and "another state dir" in c["agent c1"].detail
    assert "agent add c1 --vendor claude" in c["agent c1"].fix
    assert c["hub"].level == "FAIL" and "stale" in c["hub"].detail
    assert snapshot(ws) == before  # read-only
    out = io.StringIO()
    assert doctor.report(list(c.values()), out) == 1
    assert "fix: xmuse --ws" in out.getvalue()


def test_missing_toolchain(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert doctor.node_env()[0].level == "FAIL"
    c = by_name(doctor.vendor_clis({"opencode"}, {}))
    assert c["opencode cli"].level == "FAIL"  # a configured agent needs it
    assert c["claude cli"].level == "warn"    # merely absent


@wsl_hub
def test_dsh_needs_a_windows_home(monkeypatch, tmp_path):
    monkeypatch.delenv("XMUSE_WIN_HOME")
    from xmuse import host
    monkeypatch.setattr(host, "_userprofile", lambda: None)
    assert by_name(doctor.vendor_clis({"dsh"}, {}))["dsh"].level == "FAIL"
    exe = tmp_path / "dsh.exe"
    exe.write_text("", encoding="utf-8")
    assert by_name(doctor.vendor_clis({"dsh"}, {"dsh_exe": str(exe)}))["dsh"].level == "ok"


def test_outside_a_workspace_only_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("XMUSE_STATE", raising=False)
    monkeypatch.chdir(tmp_path)
    assert doctor.find_state(None) is None
    c = by_name(doctor.run(None))
    assert c["workspace"].level == "warn" and "xmuse init" in c["workspace"].fix


def _dummy_http_server():
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503)  # matches T3 server without web bundle
            self.end_headers()

        def log_message(self, *_args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_t3_workspace_doctor_checks_clean_and_never_leaks_token(ws, tmp_path):
    state = xinit.init(ws)
    bridge = tmp_path / "xmuse-bridge.ts"
    bridge.write_text("// stub\n", encoding="utf-8")
    tok = tmp_path / "t3-token"
    secret = "SUPER-SECRET-T3-TOKEN-DO-NOT-PRINT"
    tok.write_text(secret + "\n", encoding="utf-8")
    srv = _dummy_http_server()
    try:
        cfg_path = state / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["t3"] = {"port": srv.server_port, "bridge": str(bridge), "token_file": str(tok),
                     "runtime_mode": "full-access", "node": "node", "tools": "project"}
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        xinit.add_agent(state, "c1", "t3", model="claudeAgent/claude-haiku-5-5")
        xinit.add_agent(state, "g1", "t3", model="antigravity/gemini-3.8-flash")
        before = snapshot(ws)
        checks = doctor.workspace(state)
    finally:
        srv.shutdown()
        srv.server_close()
    c = by_name(checks)
    for name in ("t3 bridge", "t3 token_file", "t3 runtime_mode", "t3 server", "agent c1", "agent g1", "instances"):
        assert c[name].level == "ok", c[name]
    assert "HTTP 503" in c["t3 server"].detail
    out = io.StringIO()
    doctor.report(checks, out)
    assert secret not in out.getvalue()
    assert snapshot(ws) == before  # read-only


def test_t3_workspace_doctor_reports_missing_config_broken_mcp_and_slot_collision(ws, tmp_path):
    state = xinit.init(ws)
    empty_tok = tmp_path / "empty-token"
    empty_tok.write_text("", encoding="utf-8")
    cfg_path = state / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["t3"] = {"port": 1, "bridge": str(tmp_path / "missing-bridge.ts"), "token_file": str(empty_tok),
                 "runtime_mode": "bogus-mode", "node": str(tmp_path / "no-such-node"), "tools": "project"}
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    xinit.add_agent(state, "c1", "t3", model="claudeAgent/claude-haiku-5-5")
    xinit.add_agent(state, "g1", "t3", model="antigravity/gemini-3.8-flash")
    # Break both project-level MCP configs
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {"xmuse": {"env": {"XMUSE_AGENT": "other"}}}}),
                                  encoding="utf-8")
    (ws / ".agents" / "plugins" / "xmuse" / "plugin.json").unlink()
    # Inject a same-dir slot collision (claude + t3 claudeAgent in the same directory)
    from xmuse import db
    conn = db.connect(state / "hub.db")
    try:
        with db.tx(conn):
            conn.execute("insert into agents(id, vendor, model, family, role, settings, token_digest, created_at) "
                         "values('c2', 't3', 'claudeAgent/claude-opus-5-5', 'anthropic', '', '{}', 'x', 0)")
    finally:
        conn.close()
    c = by_name(doctor.workspace(state))
    assert c["t3 node"].level == "FAIL"
    assert c["t3 bridge"].level == "FAIL" and "missing" in c["t3 bridge"].detail
    assert c["t3 token_file"].level == "FAIL" and "empty" in c["t3 token_file"].detail
    assert c["t3 runtime_mode"].level == "FAIL" and "bogus-mode" in c["t3 runtime_mode"].detail
    assert c["t3 server"].level == "FAIL" and "unreachable" in c["t3 server"].detail
    assert c["agent c1"].level == "FAIL" and "not this agent" in c["agent c1"].detail
    assert c["agent g1"].level == "FAIL" and "plugin.json missing" in c["agent g1"].detail
    assert c["instances"].level == "FAIL" and "c1, c2" in c["instances"].fix


def test_t3_opencode_doctor_checks_config_and_slot_collision(ws):
    from xmuse import db

    state = xinit.init(ws)
    cfg_path = state / "config.json"
    cfg_path.write_text(json.dumps({**json.loads(cfg_path.read_text(encoding="utf-8")), "t3": {"tools": "project"}}),
                        encoding="utf-8")
    xinit.add_agent(state, "o1", "t3", model="opencode/opencode-go/muse-spark-1.3-contributor")
    c = by_name(doctor.workspace(state))
    assert c["agent o1"].level == "ok" and "opencode.json current" in c["agent o1"].detail
    assert c["instances"].level == "ok"

    # Break opencode.json (wrong agent + missing xmuse_* allow rule)
    (ws / "opencode.json").write_text(json.dumps({
        "mcp": {"servers": {"xmuse": {"type": "local", "command": ["node", "other"],
                                      "environment": {"XMUSE_STATE": str(state), "XMUSE_AGENT": "wrong"}}}},
        "permissions": [],
    }), encoding="utf-8")
    c2 = by_name(doctor.workspace(state))
    assert c2["agent o1"].level == "FAIL"
    assert "not this agent" in c2["agent o1"].detail
    assert "missing xmuse_* allow rule" in c2["agent o1"].detail

    # Inject a native opencode agent in the same workspace -> symmetric slot collision
    conn = db.connect(state / "hub.db")
    try:
        with db.tx(conn):
            conn.execute("insert into agents(id, vendor, model, family, role, settings, token_digest, created_at) "
                         "values('oc1', 'opencode', 'opencode-go/muse-spark-1.3-contributor', 'opencode', '', '{}', 'x', 0)")
    finally:
        conn.close()
    c3 = by_name(doctor.workspace(state))
    assert c3["instances"].level == "FAIL" and "o1, oc1" in c3["instances"].fix and "opencode.json" in c3["instances"].fix
