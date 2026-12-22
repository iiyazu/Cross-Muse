"""`xmuse doctor`: check the install and the workspace, one line per item, with the command that fixes it. Read-only.

Levels: ok, warn (works, but something optional is missing or stale), FAIL (xmuse will not work as configured).
Exit status 1 when anything FAILs.
"""
import json
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import config, db, host

PY_MIN = (3, 12)
NODE_MIN = 20
REPO = config.REPO


@dataclass
class Check:
    level: str  # ok | warn | FAIL
    name: str
    detail: str
    fix: str = ""


def _run(cmd: list[str], timeout: float = 10) -> str | None:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


# ---- install ------------------------------------------------------------------------------------

def python_env() -> list[Check]:
    v = sys.version_info[:3]
    out = [Check("ok" if v[:2] >= PY_MIN else "FAIL", "python", f"{sys.executable} {'.'.join(map(str, v))}",
                 "" if v[:2] >= PY_MIN else f"uv sync --project {REPO / 'hub'} --python 3.12")]
    missing = []
    for mod in ("zstandard",):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    out.append(Check("FAIL" if missing else "ok", "python deps", f"missing: {', '.join(missing)}" if missing
                     else "hub dependencies importable", f"uv sync --project {REPO / 'hub'}" if missing else ""))
    return out


def node_env() -> list[Check]:
    node = shutil.which("node")
    if not node:
        return [Check("FAIL", "node", "not on PATH (the MCP shim runs on node)", f"install node >= {NODE_MIN}")]
    v = _run([node, "--version"]) or "?"
    try:
        major = int(v.lstrip("v").split(".")[0])
    except ValueError:
        major = 0
    out = [Check("ok" if major >= NODE_MIN else "FAIL", "node", f"{node} {v}",
                 "" if major >= NODE_MIN else f"install node >= {NODE_MIN}")]
    shim = REPO / "shim"
    lock, installed = shim / "package-lock.json", shim / "node_modules" / ".package-lock.json"
    if not (shim / "node_modules" / "@modelcontextprotocol" / "sdk").is_dir():
        out.append(Check("FAIL", "shim deps", "shim/node_modules is missing", f"cd {shim} && npm ci"))
    elif lock.exists() and installed.exists() and installed.stat().st_mtime < lock.stat().st_mtime:
        out.append(Check("warn", "shim deps", "package-lock.json is newer than node_modules", f"cd {shim} && npm ci"))
    else:
        out.append(Check("ok", "shim deps", "shim/node_modules present"))
    return out


def dsh_candidate(cfg: dict) -> Path:
    """The dsh binary path before checking it exists (shared with agents.scan). May raise host.HostError."""
    return Path(cfg.get("dsh_exe") or host.win_home() / "AppData/Local/Programs/DeepSeek Harness"
                / "DeepSeek Harness.exe")


def agy_path(cfg: dict) -> str | None:
    """The Antigravity CLI: config agy_bin, then PATH, then ~/.local/bin/agy, then the Windows app install."""
    if cfg.get("agy_bin"):
        return str(cfg["agy_bin"])
    found = shutil.which("agy")
    if found:
        return found
    local = Path.home() / ".local/bin/agy"
    if local.exists():
        return str(local)
    try:
        win = host.win_home() / "AppData/Local/agy/bin/agy.exe"
        return str(win) if win.exists() else None
    except host.HostError:
        return None


def cli_paths(cfg: dict) -> dict[str, str | None]:
    """CLI paths per vendor (shared with agents.scan): lookup only, no checks."""
    try:
        dsh_exe = dsh_candidate(cfg)
        dsh = str(dsh_exe) if dsh_exe.exists() else None
    except host.HostError:
        dsh = None
    oc = shutil.which("opencode") or (str(Path.home() / ".opencode/bin/opencode")
                                      if (Path.home() / ".opencode/bin/opencode").exists() else None)
    return {"claude": cfg.get("claude_bin") or shutil.which("claude"), "opencode": oc, "dsh": dsh,
            "agy": agy_path(cfg)}


def vendor_clis(vendors: set[str], cfg: dict, headless: set[str] | None = None) -> list[Check]:
    """Each vendor CLI: FAIL when a headless agent needs it (the hub runs the CLI), warn when it is merely absent.

    headless: the vendors with a member the hub runs itself (None: every configured vendor). A desktop Claude runs on
    Windows, so its absence in WSL is no FAIL."""
    out = []
    paths = cli_paths(cfg)
    need = vendors if headless is None else headless
    for name, how in (("claude", "install Claude Code (https://docs.anthropic.com/claude-code)"),
                      ("opencode", "install OpenCode (https://opencode.ai)")):
        found = paths[name]
        if found:
            out.append(Check("ok", f"{name} cli", found))
        else:
            out.append(Check("FAIL" if name in need else "warn", f"{name} cli", "not found", how))
    if "dsh" in vendors or cfg.get("dsh_exe"):
        if paths["dsh"] is not None:
            out.append(Check("ok", "dsh", paths["dsh"], ""))
        else:
            try:
                exe = str(dsh_candidate(cfg))
            except host.HostError as e:
                out.append(Check("FAIL", "dsh", str(e), "set XMUSE_WIN_HOME or dsh_exe"))
            else:
                out.append(Check("FAIL", "dsh", exe,
                                 "install DeepSeek Harness on Windows, or set dsh_exe in the hub config.json"))
    if "agy" in vendors or cfg.get("agy_bin"):
        try:
            agy = cfg.get("agy_bin") or shutil.which("agy")
            if not agy:
                candidate = host.win_home() / "AppData/Local/agy/bin/agy.exe"
                if candidate.exists():
                    agy = str(candidate)
            if agy:
                v = _run([str(agy), "--version"]) or "?"
                out.append(Check("ok", "agy", f"{agy} {v}"))
            else:
                out.append(Check("FAIL" if "agy" in vendors else "warn", "agy", "not found",
                                 "install Antigravity CLI (agy) or set agy_bin in config.json"))
        except host.HostError as e:
            out.append(Check("FAIL", "agy", str(e), "set XMUSE_WIN_HOME or agy_bin"))
    return out


def wsl() -> list[Check]:
    if host.WINDOWS:  # Windows-native hub: no distro to find, the home is this user's
        return [Check("ok", "host", "Windows-native hub (no WSL translation)"),
                Check("ok", "windows home", str(host.win_home()))]
    out = []
    try:
        out.append(Check("ok", "wsl distro", host.distro()))
    except host.HostError as e:
        out.append(Check("warn", "wsl distro", str(e), "only needed for Windows-side agents (desktop Claude, dsh)"))
    try:
        out.append(Check("ok", "windows home", str(host.win_home())))
    except host.HostError as e:
        out.append(Check("warn", "windows home", str(e), "only needed for dsh"))
    return out


# ---- workspace ----------------------------------------------------------------------------------

def _same(path: Path, text: str) -> bool:
    return path.exists() and path.read_text(encoding="utf-8") == text


def workspace(state: Path) -> list[Check]:
    from .init import SKILL_DIRS, _dsh_ws_ok, agents_section, skill_text
    from .tools import tools_for
    cfg = config.load(state)
    ws = Path(cfg["workspace"])
    out = [Check("ok", "state dir", str(state))]
    fix_init = f"xmuse init {ws}"
    # hub
    hub = state / "hub.json"
    if not hub.exists():
        out.append(Check("warn", "hub", "not running", f"xmuse --ws {ws} hub start"))
    else:
        h = json.loads(hub.read_text(encoding="utf-8"))
        from .proc import alive as _alive
        alive = _alive(h["pid"])
        out.append(Check("ok" if alive else "FAIL", "hub", f"pid {h['pid']} port {h['port']}" if alive else
                         f"hub.json names pid {h['pid']}, which is not running (stale)",
                         "" if alive else f"xmuse --ws {ws} hub start  # replaces the stale hub.json"))
    # files generated by init: current with this checkout?
    tools = state / "tools.json"
    info = "" if config.info_on(cfg) else " (information layer off)"
    out.append(Check("ok" if tools.exists() and json.loads(tools.read_text(encoding="utf-8")) == tools_for(cfg) else "warn",
                     "tools.json", ("matches this checkout" + info) if tools.exists() else "missing", fix_init))
    skill = skill_text(cfg)
    stale = [d for d in SKILL_DIRS if not _same(ws / d / "xmuse-collab" / "SKILL.md", skill)]
    out.append(Check("warn" if stale else "ok", "skill", f"stale or missing in {', '.join(stale)}" if stale
                     else "xmuse-collab skill current", fix_init if stale else ""))
    section = agents_section(cfg)
    agents_md = (ws / "AGENTS.md").read_text(encoding="utf-8") if (ws / "AGENTS.md").exists() else ""
    out.append(Check("ok" if section.strip() in agents_md else "warn", "AGENTS.md",
                     "xmuse section current" if section.strip() in agents_md else "xmuse section missing or stale",
                     "" if section.strip() in agents_md else fix_init))
    # per agent
    conn = db.connect(state / "hub.db")
    try:
        agents = db.rows(conn.execute("select * from agents where removed=0 order by id"))  # removed members are gone
    finally:
        conn.close()
    if not agents:
        out.append(Check("warn", "agents", "none yet", f"xmuse --ws {ws} agent add <id> --vendor claude|opencode|dsh|agy|t3"))
    else:
        out.append(_instances(ws, agents, cfg))
    for a in agents:
        out += _agent_files(ws, state, a, cfg)
    if any(a["vendor"] == "t3" for a in agents) or cfg.get("t3"):
        out += t3_checks(cfg, agents, state)
    if any(a["vendor"] == "dsh" for a in agents) and not _dsh_ws_ok(ws):
        out.append(Check("warn", "dsh workspace", f"{ws} is not on a Windows drive: dsh cannot write there",
                         "move the workspace under /mnt/<drive>/ (dsh members need it)"))
    if any(db.settings(a).get("foreground") for a in agents):
        try:
            out.append(Check("ok", "dsh bundle config.state", _bundle_state(state)))
        except host.HostError as e:
            out.append(Check("warn", "dsh bundle config.state", str(e)))
    return out


def _bundle_state(state: Path) -> str:
    from .adapters.base import to_win
    return to_win(state)


def _agent_files(ws: Path, state: Path, a: dict, cfg: dict | None = None) -> list[Check]:
    fix = f"xmuse --ws {ws} agent add {a['id']} --vendor {a['vendor']}" + (
        " --desktop" if db.polled(a) else "") + (
        f" --model {a['model']}" if a["vendor"] == "t3" and a.get("model") else "") + (
        f" --cwd {db.settings(a)['cwd']}" if a["vendor"] in ("claude", "t3") and db.settings(a).get("cwd") else "") + (
        f" --effort {db.settings(a)['effort']}" if a["vendor"] == "claude" and db.settings(a).get("effort") else "")
    if a["vendor"] == "claude":
        d = db.workdir(a, ws)  # the member's own directory (agent add --cwd), else the workspace root
        mcp = d / ".mcp.json"
        if not d.is_dir():
            return [Check("FAIL", f"agent {a['id']}", f"member directory {d} does not exist", fix)]
        try:
            srv = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["xmuse"]
        except (OSError, ValueError, KeyError):
            return [Check("FAIL", f"agent {a['id']}", f"{mcp} has no xmuse server", fix)]
        flat = " ".join(_strings(srv))  # not json.dumps: it doubles the backslashes of Windows paths
        problems = [p for p, bad in ((f"not this agent ({a['id']})", f"XMUSE_AGENT={a['id']}" not in flat
                                      and srv.get("env", {}).get("XMUSE_AGENT") != a["id"]),
                                     ("points at another state dir", str(state) not in flat),
                                     ("shim path is not this checkout's", str(config.SHIM) not in flat)) if bad]
        if not (d / ".claude" / "settings.json").exists():
            problems.append(".claude/settings.json missing (hooks)")
        where = f" in {d}" if d != ws else ""
        return [Check("FAIL" if problems else "ok", f"agent {a['id']}",
                      "; ".join(problems) if problems else f"claude: .mcp.json and hooks current{where}",
                      fix if problems else "")]
    if a["vendor"] == "t3":
        from .adapters import t3
        try:
            instance, slug = t3.split_model(a.get("model") or "")
        except ValueError as e:
            return [Check("FAIL", f"agent {a['id']}", f"t3: {e}",
                          f"xmuse --ws {ws} agent add {a['id']} --vendor t3 --model <instance>/<model>")]
        d = db.workdir(a, ws)
        if not d.is_dir():
            return [Check("FAIL", f"agent {a['id']}", f"member directory {d} does not exist", fix)]
        where = f" in {d}" if d != ws else ""
        if config.t3_mcp(cfg):  # T3's own MCP serves the xmuse tools: the directory must not list them a second time
            left = [str(f) for f in (d / ".mcp.json", d / ".agents" / "plugins" / "xmuse" / "mcp_config.json",
                                     d / "opencode.json") if _has_xmuse_server(f)]
            return [Check("warn" if left else "ok", f"agent {a['id']}",
                          f"t3 ({instance}/{slug}): " + (
                              f"project-level xmuse MCP config left over ({', '.join(left)}): every xmuse tool would "
                              f"show up twice" if left else f"xmuse tools come from T3's MCP, no project config{where}"),
                          f"remove the xmuse server from {', '.join(left)}" if left else "")]
        if instance.startswith("claude"):
            mcp = d / ".mcp.json"
            try:
                srv = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["xmuse"]
            except (OSError, ValueError, KeyError, TypeError):
                return [Check("FAIL", f"agent {a['id']}", f"t3 ({instance}/{slug}): {mcp} has no xmuse server", fix)]
            flat = " ".join(_strings(srv))
            problems = [p for p, bad in ((f"not this agent ({a['id']})", f"XMUSE_AGENT={a['id']}" not in flat
                                          and srv.get("env", {}).get("XMUSE_AGENT") != a["id"]),
                                         ("points at another state dir", str(state) not in flat),
                                         ("shim path is not this checkout's", str(config.SHIM) not in flat)) if bad]
            try:
                cs = json.loads((d / ".claude" / "settings.json").read_text(encoding="utf-8"))
                enabled = bool(cs.get("enableAllProjectMcpServers")) or "xmuse" in (cs.get("enabledMcpjsonServers") or [])
                if not enabled:
                    problems.append(".claude/settings.json missing enabledMcpjsonServers ['xmuse']")
                if "mcp__xmuse__*" not in (cs.get("permissions") or {}).get("allow", []):
                    problems.append(".claude/settings.json missing mcp__xmuse__* allow rule")
            except (OSError, ValueError, TypeError, AttributeError):
                problems.append(".claude/settings.json missing or unreadable")
            return [Check("FAIL" if problems else "ok", f"agent {a['id']}",
                          f"t3 ({instance}/{slug}): " + ("; ".join(problems) if problems else
                                                         f".mcp.json and settings current{where}"),
                          fix if problems else "")]
        if instance.startswith("antigravity"):
            plug = d / ".agents" / "plugins" / "xmuse"
            mcp = plug / "mcp_config.json"
            try:
                srv = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["xmuse"]
            except (OSError, ValueError, KeyError, TypeError):
                return [Check("FAIL", f"agent {a['id']}", f"t3 ({instance}/{slug}): {mcp} has no xmuse server", fix)]
            flat = " ".join(_strings(srv))
            problems = [p for p, bad in (("plugin.json missing", not (plug / "plugin.json").is_file()),
                                         (f"not this agent ({a['id']})", f"XMUSE_AGENT={a['id']}" not in flat
                                          and srv.get("env", {}).get("XMUSE_AGENT") != a["id"]),
                                         ("points at another state dir", str(state) not in flat),
                                         ("shim path is not this checkout's", str(config.SHIM) not in flat)) if bad]
            return [Check("FAIL" if problems else "ok", f"agent {a['id']}",
                          f"t3 ({instance}/{slug}): " + ("; ".join(problems) if problems else
                                                         f".agents/plugins/xmuse current{where}"),
                          fix if problems else "")]
        if instance.startswith("opencode"):
            oc = d / "opencode.json"
            try:
                raw = json.loads(oc.read_text(encoding="utf-8"))
                srv = raw["mcp"]["servers"]["xmuse"]
            except (OSError, ValueError, KeyError, TypeError):
                return [Check("FAIL", f"agent {a['id']}", f"t3 ({instance}/{slug}): {oc} has no xmuse server", fix)]
            env = srv.get("environment") if isinstance(srv, dict) else None
            flat = " ".join(_strings(srv))
            rules = raw.get("permissions") if isinstance(raw, dict) else None
            allowed = isinstance(rules, list) and any(
                isinstance(r, dict) and r.get("action") == "xmuse_*" and r.get("effect") == "allow"
                for r in rules)
            problems = [p for p, bad in ((f"not this agent ({a['id']})",
                                          not isinstance(env, dict) or env.get("XMUSE_AGENT") != a["id"]),
                                         ("points at another state dir",
                                          not isinstance(env, dict) or env.get("XMUSE_STATE") != str(state)),
                                         ("shim path is not this checkout's", str(config.SHIM) not in flat),
                                         ("opencode.json missing xmuse_* allow rule", not allowed)) if bad]
            return [Check("FAIL" if problems else "ok", f"agent {a['id']}",
                          f"t3 ({instance}/{slug}): " + ("; ".join(problems) if problems else
                                                         f"opencode.json current{where}"),
                          fix if problems else "")]
        return [Check("ok", f"agent {a['id']}", f"t3 ({instance}/{slug}): provider MCP config managed externally{where}")]
    # adapters import lazily: doctor must still run when a dependency they need (zstandard) is missing
    if a["vendor"] == "opencode":
        from .adapters.opencode import instance_dir
        inst = instance_dir(state, a["id"]) / "opencode.json"
        try:
            env = json.loads(inst.read_text(encoding="utf-8"))["mcp"]["servers"]["xmuse"]["environment"]
        except (OSError, ValueError, KeyError, TypeError):
            env = None
        problems = [p for p, bad in ((f"{inst} missing or has no xmuse server", env is None),
                                     (f"instance config names {env and env.get('XMUSE_AGENT')}",
                                      env is not None and env.get("XMUSE_AGENT") != a["id"]),
                                     ("instance config points at another state dir",
                                      env is not None and env.get("XMUSE_STATE") != str(state)),
                                     ("workspace opencode.json missing", not (ws / "opencode.json").exists()),
                                     ("workspace opencode.json carries an agent identity (shared by every instance)",
                                      "XMUSE_AGENT" in _read(ws / "opencode.json"))) if bad]
        return [Check("FAIL" if problems else "ok", f"agent {a['id']}", "; ".join(problems) if problems else
                      f"opencode: own server config {inst}", fix if problems else "")]
    if a["vendor"] == "dsh" and not db.polled(a):
        try:
            from .adapters.dsh import hooks_owner
        except ImportError as e:
            return [Check("FAIL", f"agent {a['id']}", f"dsh adapter unusable: {e}", "pip install -e hub")]
        owner = hooks_owner(ws)
        note = "desktop presence hooks" if owner == a["id"] else \
            f"headless only (desktop presence hooks belong to {owner})" if owner else "no desktop presence hooks"
        return [Check("ok", f"agent {a['id']}", f"dsh: {note}")]
    return [Check("ok", f"agent {a['id']}", f"{a['vendor']}{' (foreground)' if db.polled(a) else ''}")]


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def _strings(o) -> list[str]:
    """Every string inside a JSON value (keys included)."""
    if isinstance(o, str):
        return [o]
    if isinstance(o, dict):
        return [s for k, v in o.items() for s in (k, *_strings(v))]
    if isinstance(o, list):
        return [s for v in o for s in _strings(v)]
    return []


def _has_xmuse_server(f: Path) -> bool:
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict):
        return False
    servers = d.get("mcpServers") or (d.get("mcp") or {}).get("servers") or {}
    return isinstance(servers, dict) and "xmuse" in servers


def _mcp_slot(a: dict, cfg: dict | None = None) -> str | None:
    """Which single-identity project MCP config file a member writes in its workdir, if any."""
    info = config.mcp_slot(a["vendor"], a.get("model"), cfg)
    return f"{info[0]} ({info[1]})" if info else None


def _instances(ws: Path, agents: list[dict], cfg: dict | None = None) -> Check:
    by: dict[str, list[str]] = {}
    slots: dict[tuple[str, Path], list[dict]] = {}
    for a in agents:
        by.setdefault(a["vendor"], []).append(a["id"])
        slot = _mcp_slot(a, cfg)
        if slot:
            d = ws.resolve() if a["vendor"] == "opencode" else db.workdir(a, ws).resolve()
            slots.setdefault((slot, d), []).append(a)
    shared = {k: [a["id"] for a in mems] for k, mems in slots.items()
              if len(mems) > 1 and not all(a["vendor"] == "agy" for a in mems)
              and not all(a["vendor"] == "opencode" for a in mems)}
    return Check("FAIL" if shared else "ok", "instances",
                 ", ".join(f"{v} x{len(ids)} ({', '.join(ids)})" for v, ids in sorted(by.items())),
                 "one member per project MCP config directory: " + "; ".join(
                     f"{', '.join(ids)} share {slot} in {d}" for (slot, d), ids in shared.items())
                 + f"; give each its own: xmuse --ws {ws} agent add <id> --vendor <vendor> --cwd <dir>" if shared else "")


GENERATED_SCHEMAS = Path("src") / "xmuse" / "toolkit" / "xmuseToolSchemas.generated.ts"
NOT_IN_T3 = {"xmuse_approve"}  # answered on T3's own approval cards, so the fork does not serve it


def generated_tools(path: Path) -> dict[str, list[str]]:
    """{tool name: required top-level parameters} from the fork's generated schema file (it is TypeScript, formatted
    by one tool: each tool has `name: "x",` at 4 spaces and its inputSchema `required: [...]` at 6)."""
    import re
    text = path.read_text(encoding="utf-8")
    out: dict[str, list[str]] = {}
    parts = re.split(r'^    name: "([a-z_]+)",', text, flags=re.M)
    for name, body in zip(parts[1::2], parts[2::2]):
        m = re.search(r"^      required: \[([^\]]*)\]", body, flags=re.M)
        out[name] = re.findall(r'"([^"]+)"', m.group(1)) if m else []
    return out


def schema_drift(state: Path, bridge: Path) -> str | None:
    """None when the room's tools.json and the fork's generated schemas agree on tool names and required parameters,
    else what differs. The fork root is two levels above the bridge (apps/server/scripts/xmuse-bridge.ts)."""
    gen = bridge.parent.parent / GENERATED_SCHEMAS
    if not gen.is_file():
        raise FileNotFoundError(f"{gen} not found")
    theirs = generated_tools(gen)
    mine = {t["name"]: list((t.get("inputSchema") or {}).get("required") or [])
            for t in json.loads((state / "tools.json").read_text(encoding="utf-8")) if t["name"] not in NOT_IN_T3}
    # The T3 manifest is shared across rooms. The hub authorizes this optional tool per room.
    if "xmuse_dependency" not in mine:
        theirs.pop("xmuse_dependency", None)
    diffs = [f"only in the hub: {n}" for n in sorted(mine.keys() - theirs.keys())]
    diffs += [f"only in the fork: {n}" for n in sorted(theirs.keys() - mine.keys())]
    diffs += [f"{n} requires {mine[n]} in the hub, {theirs[n]} in the fork"
              for n in sorted(mine.keys() & theirs.keys()) if sorted(mine[n]) != sorted(theirs[n])]
    return "; ".join(diffs) or None


def t3_checks(cfg: dict, agents: list[dict], state: Path | None = None) -> list[Check]:
    """T3 Code executor checks. Never reads or prints the token file's contents."""
    from .adapters import t3
    need = any(a["vendor"] == "t3" for a in agents)
    bad = "FAIL" if need else "warn"
    t = t3.settings(cfg)
    out: list[Check] = []
    mcp = t3.tools_mode(cfg) == "t3mcp"
    if t.get("tools") not in t3.TOOLS_MODES:
        out.append(Check(bad, "t3 tools", f"unknown mode {t.get('tools')!r} (expected one of {', '.join(t3.TOOLS_MODES)})",
                         'set "t3.tools" in config.json to "t3mcp" or "project"'))
    else:
        out.append(Check("ok", "t3 tools", "t3mcp: xmuse tools come from T3's own MCP (the fork's F2a bridge and "
                         "server)" if mcp else "project: xmuse tools through project-level MCP config (form 1b; T3 "
                         "server with T3CODE_CONFIGURE_MCP=0)"))
    # node runtime for xmuse-bridge.ts
    raw_node = str(t.get("node") or "node")
    resolved = str(Path(raw_node)) if Path(raw_node).is_file() else shutil.which(raw_node)
    if not resolved:
        out.append(Check(bad, "t3 node", f"{raw_node!r} not found",
                         'set "t3.node" in config.json to a Node >= 22 binary'))
    else:
        ver = _run([resolved, "--version"]) or "?"
        try:
            major = int(ver.lstrip("v").split(".")[0])
        except ValueError:
            major = 0
        if major and major < NODE_MIN:
            out.append(Check(bad, "t3 node", f"{resolved} {ver} (too old for xmuse-bridge.ts)",
                             'set "t3.node" in config.json to Node >= 22 (e.g. Node 26)'))
        elif major and major < 22:
            out.append(Check("warn", "t3 node", f"{resolved} {ver} (Node >= 22 recommended for native TS stripping)",
                             'set "t3.node" in config.json to Node >= 22'))
        else:
            out.append(Check("ok", "t3 node", f"{resolved} {ver}"))
    # bridge script
    bridge = t.get("bridge")
    if not bridge:
        out.append(Check(bad, "t3 bridge", "t3.bridge is not set in config.json",
                         'set "t3.bridge" to the path of xmuse-bridge.ts in your T3 checkout'))
    elif not Path(bridge).is_file():
        out.append(Check(bad, "t3 bridge", f"missing: {bridge}",
                         'fix "t3.bridge" in config.json to point at xmuse-bridge.ts'))
    elif mcp and not t3.bridge_binds(bridge):
        out.append(Check(bad, "t3 bridge", f"{bridge} cannot bind threads (no {t3.BIND_MODULE} next to it)",
                         'point "t3.bridge" at the fork\'s apps/server/scripts/xmuse-bridge.ts (F2a), or set '
                         '"t3.tools" to "project"'))
    else:
        out.append(Check("ok", "t3 bridge", str(bridge)))
    if mcp and bridge and t3.bridge_binds(bridge) and state is not None:
        try:
            drift = schema_drift(state, Path(bridge))
            out.append(Check(bad if drift else "ok", "t3 tool schemas",
                             drift or "the fork's generated xmuse tool schemas match this room's tools.json",
                             "regenerate in the fork: node scripts/xmuse/gen-tool-schemas.ts <state>/tools.json "
                             "(then rebuild/restart T3)" if drift else ""))
        except (OSError, ValueError, KeyError, TypeError) as e:
            out.append(Check("warn", "t3 tool schemas", f"cannot compare with the fork's schemas: {e}"))
    # bearer token file (existence and non-empty check only — never read content)
    tok = t.get("token_file")
    if not tok:
        out.append(Check(bad, "t3 token_file", "t3.token_file is not set in config.json",
                         'issue a T3 token (t3 auth session issue ...) and set "t3.token_file" in config.json'))
    else:
        tp = Path(tok)
        if not tp.is_file():
            out.append(Check(bad, "t3 token_file", f"missing: {tok}",
                             "re-issue with `t3 auth session issue --scope orchestration:read --scope orchestration:operate ...`"))
        elif tp.stat().st_size == 0:
            out.append(Check(bad, "t3 token_file", f"empty file: {tok}",
                             "re-issue a non-empty T3 bearer token into t3.token_file"))
        else:
            out.append(Check("ok", "t3 token_file", f"{tok} present (contents not read)"))
    # runtime_mode
    mode = t.get("runtime_mode")
    if mode not in t3.RUNTIME_MODES:
        out.append(Check(bad, "t3 runtime_mode", f"unknown mode {mode!r} (expected one of {', '.join(t3.RUNTIME_MODES)})",
                         'set "t3.runtime_mode" in config.json to one of them, or remove it for "auto"'))
    else:
        seats = ", ".join(f"{a['id']}={m}" for a in agents if a["vendor"] == "t3"
                          for m, src in [t3.runtime_mode(cfg, a)] if src == "member")
        out.append(Check("ok", "t3 runtime_mode", f"{mode}" + (f" (own choice: {seats})" if seats else "")))
    # T3 server reachability
    port = t.get("port")
    url = f"http://127.0.0.1:{port}/"
    try:
        with urllib.request.urlopen(url, timeout=3):
            pass
        out.append(Check("ok", "t3 server", f"127.0.0.1:{port} reachable"))
    except urllib.error.HTTPError as e:
        out.append(Check("ok", "t3 server", f"127.0.0.1:{port} reachable (HTTP {e.code})"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        out.append(Check(bad, "t3 server", f"127.0.0.1:{port} unreachable ({e})",
                         ("start the fork's T3 server on this port (or update t3.port)" if mcp else
                          "start T3 server with T3CODE_CONFIGURE_MCP=0 on this port (or update t3.port)")))
    return out


def run(state: Path | None) -> list[Check]:
    checks = python_env() + node_env() + wsl()
    vendors, headless, cfg = set(), set(), {}
    if state is not None:
        cfg = config.load(state)
        conn = db.connect(state / "hub.db")
        try:
            agents = db.rows(conn.execute("select * from agents where removed=0"))
        finally:
            conn.close()
        vendors = {a["vendor"] for a in agents}
        headless = {a["vendor"] for a in agents if not db.polled(a)}
    checks += vendor_clis(vendors, cfg, headless)
    if state is None:
        checks.append(Check("warn", "workspace", "no xmuse workspace here (no .xmuse.json above the cwd)",
                            "xmuse init <workspace>"))
    else:
        checks += workspace(state)
        checks += otel_checks(cfg)
    return checks


def otel_checks(cfg: dict) -> list[Check]:
    """OTel export readiness.

    Degradation is graceful by design, so problems are warns, never FAILs.
    Never prints headers (they may carry the backend's credentials).
    """
    from . import otel as _otel
    oc = _otel.otel_config(cfg)
    if not oc["enabled"]:
        return [Check("ok", "otel", "disabled (otel.enabled is false; hub exports nothing)")]
    out = []
    try:
        _otel._require_sdk()
        import opentelemetry.sdk.version as _v
        out.append(Check("ok", "otel deps", f"opentelemetry-sdk {_v.__version__} (semconv pinned in hub/pyproject.toml)"))
    except ImportError:
        out.append(Check("warn", "otel deps", "opentelemetry is not installed; hub runs, nothing is exported",
                         "uv sync --project hub --group otel"))
        return out
    try:
        base = urllib.parse.urlparse(oc["endpoint"])
        root = f"{base.scheme}://{base.netloc}/"
        req = urllib.request.Request(root, method="GET")
        try:
            urllib.request.urlopen(req, timeout=3)
            out.append(Check("ok", "otel endpoint", f"{oc['endpoint']} reachable"))
        except urllib.error.HTTPError:
            out.append(Check("ok", "otel endpoint", f"{oc['endpoint']} reachable (root path answers HTTP)"))
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            out.append(Check("warn", "otel endpoint", f"{oc['endpoint']} unreachable ({e}); spans queue as marks"
                             " and ship on recovery",
                             "start the backend (scripts/otel/docker-compose.yml) or fix otel.endpoint"))
    except Exception as e:  # a malformed endpoint must not break doctor
        out.append(Check("warn", "otel endpoint", f"cannot check {oc['endpoint']!r}: {e}",
                         "fix otel.endpoint in the hub config"))
    return out


def report(checks: list[Check], out=sys.stdout) -> int:
    for c in checks:
        print(f"{c.level:4} {c.name}: {c.detail}", file=out)
        if c.fix and c.level != "ok":
            print(f"     fix: {c.fix}", file=out)
    bad = sum(c.level == "FAIL" for c in checks)
    print(f"\n{bad} failed, {sum(c.level == 'warn' for c in checks)} warnings", file=out)
    return 1 if bad else 0


def find_state(ws: Path | None) -> Path | None:
    try:
        return config.find_state(ws)
    except (SystemExit, OSError, ValueError, KeyError):  # no workspace, or a broken .xmuse.json pointer
        return None

