"""Claude Code: headless `-p --resume` (autonomous) and channel push (human present).

Lease (M0 §4): Claude does not serialize writers; a TUI and a headless resume on the same
session silently fork it. Project hooks report TUI ownership (SessionStart/SessionEnd with
CLAUDE_PID), human input (UserPromptSubmit not starting with "<channel") and turn end (Stop).
While a TUI holds the session the hub never writes headless; it pushes through the shim's
channel endpoint or waits. A transcript branch count before/after each resume is the backstop.
"""
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from .. import db, proc
from ..config import SHIM, is_home
from ..env import clean_env
from .base import Presence, TurnEnd, TurnSpec, Usage
from .dsh import to_win as win_path  # WSL path -> Windows form (\wsl.localhost\... or C:\...)

CODE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"}


def transcript(cwd: Path, session: str) -> Path:
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{session}.jsonl"


def branch_points(path: Path) -> int:
    """Parents with more than one user prompt as child: two writers resumed the same leaf (ported from
    an early probe, cc-tree.py). Parallel tool calls also give a parent several children (one assistant record
    per tool_use, results hanging off different records), so only prompts count, not tool results."""
    if not path.exists():
        return 0
    kids: dict = {}
    for line in path.open(encoding="utf-8"):
        o = json.loads(line)
        if o.get("type") != "user" or "uuid" not in o or o.get("isSidechain"):
            continue
        c = (o.get("message") or {}).get("content")
        if isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
            continue
        kids.setdefault(o.get("parentUuid"), []).append(o["uuid"])
    return sum(1 for p, k in kids.items() if p is not None and len(k) > 1)


def parse_stream(lines) -> tuple[dict, Usage]:
    """stream-json of one `claude -p` run -> (result info, usage). result.usage is per run."""
    info, u, last, seen = {}, Usage(), None, set()
    for line in lines:
        if not line.startswith("{"):
            continue
        o = json.loads(line)
        if o.get("type") == "system" and o.get("subtype") == "init":
            info["session"], u.model = o.get("session_id"), o.get("model", "")
        elif o.get("type") == "assistant":
            m = o["message"]
            seen.add(m.get("id"))
            last = m.get("usage") or last
            if any(c.get("type") == "tool_use" and c.get("name") in CODE_TOOLS for c in m.get("content", [])):
                u.mode = "code"
        elif o.get("type") == "rate_limit_event" and o["rate_limit_info"].get("status") == "rejected":
            info["retry_at"] = o["rate_limit_info"].get("resetsAt") or time.time() + 3600
        elif o.get("type") == "result":
            r = o.get("usage") or {}
            u.input, u.output = r.get("input_tokens", 0), r.get("output_tokens", 0)
            u.cache_read, u.cache_write = r.get("cache_read_input_tokens", 0), r.get("cache_creation_input_tokens", 0)
            info.update(session=o.get("session_id"), ok=o.get("subtype") == "success" and not o.get("is_error"),
                        error=None if o.get("subtype") == "success" else o.get("subtype"),
                        denied=[d.get("tool_name") for d in o.get("permission_denials") or []])
            if isinstance(o.get("result"), str):
                info["reply"] = o["result"]  # H13: the run's final assistant text
    if last:
        u.context = last.get("input_tokens", 0) + last.get("cache_read_input_tokens", 0) + \
            last.get("cache_creation_input_tokens", 0)
    u.calls = len(seen)
    return info, u


def scan_claude_line(acc: dict, line: str) -> bool:
    """Fold one stream-json line into a live progress accumulator (H4). True when tools or text changed."""
    if not line.startswith("{"):
        return False
    try:
        o = json.loads(line)
    except ValueError:
        return False
    if o.get("type") != "assistant":
        return False
    changed = False
    for c in (o.get("message") or {}).get("content") or []:
        if c.get("type") == "tool_use":
            acc["tools"] = acc.get("tools", 0) + 1
            acc["last_tool"] = c.get("name", acc.get("last_tool"))
            changed = True
        elif c.get("type") == "text" and isinstance(c.get("text"), str):
            acc["text"] = c["text"]
            changed = True
    return changed


def transcript_usage(path: Path, after_uuid: str | None = None, since: float = 0) -> Usage:
    """Usage of an interactive (channel) turn read from the transcript (ported from an early probe, cc-usage.py)."""
    u, seen, last = Usage(), set(), None
    for line in path.open(encoding="utf-8"):
        o = json.loads(line)
        ts = o.get("timestamp")
        if o.get("type") != "assistant" or not ts or _epoch(ts) < since:
            continue
        m = o.get("message") or {}
        if m.get("id") in seen:
            continue
        seen.add(m.get("id"))
        x = m.get("usage") or {}
        u.input += x.get("input_tokens", 0)
        u.cache_read += x.get("cache_read_input_tokens", 0)
        u.cache_write += x.get("cache_creation_input_tokens", 0)
        u.output += x.get("output_tokens", 0)
        u.model = m.get("model", u.model)
        last = x
        if any(c.get("type") == "tool_use" and c.get("name") in CODE_TOOLS for c in m.get("content", [])):
            u.mode = "code"
    if last:
        u.context = last.get("input_tokens", 0) + last.get("cache_read_input_tokens", 0) + \
            last.get("cache_creation_input_tokens", 0)
    u.calls = len(seen)
    return u


def transcript_reply(path: Path, since: float = 0) -> str | None:
    """The last assistant text of an interactive (channel) turn, read from the transcript (H13)."""
    reply = None
    for line in path.open(encoding="utf-8"):
        o = json.loads(line)
        ts = o.get("timestamp")
        if o.get("type") != "assistant" or not ts or _epoch(ts) < since:
            continue
        content = (o.get("message") or {}).get("content") or []
        text = content if isinstance(content, str) else "".join(
            c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
        if text.strip():
            reply = text
    return reply


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


_alive = proc.alive


def _distro() -> str:
    from ..host import distro
    return distro()


EFFORTS = ("low", "medium", "high", "xhigh", "max")  # claude 2.1.296: --effort <level>


def config_dir(ws: Path, agent: dict) -> Path:
    """The directory a Claude member's .mcp.json and .claude/ are written to: its settings.cwd, else the workspace.
    A project .mcp.json carries one identity, so one Claude member per directory."""
    return db.workdir(agent, ws)


def clean_config(d: Path, agent_id: str) -> list[Path]:
    """Remove the configs write_config wrote for agent_id in d (a member that moved to another directory).
    .mcp.json goes only if it names this agent; the hook files only together with it (and only if they are xmuse's)."""
    mcp = d / ".mcp.json"
    try:
        srv = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["xmuse"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    flat = json.dumps(srv)
    if f"XMUSE_AGENT={agent_id}" not in flat and (srv.get("env") or {}).get("XMUSE_AGENT") != agent_id:
        return []
    gone = [mcp]
    mcp.unlink()
    if strip_settings(d / ".claude" / "settings.json"):  # xmuse's entries only; the project's own settings stay
        gone.append(d / ".claude" / "settings.json")
    f = d / ".claude" / "xmuse-hook.py"
    try:
        if "xmuse" in f.read_text(encoding="utf-8"):
            f.unlink()
            gone.append(f)
    except OSError:
        pass
    try:
        (d / ".claude").rmdir()  # only when empty
    except OSError:
        pass
    return gone


def _write_desktop_config(ws: Path, agent: dict, state: Path) -> list[Path]:
    """Claude desktop app (Windows side): shim and hooks run in WSL through wsl.exe (a Windows-native hub: directly).
    No channel, no bash syntax in commands (the host may run them with Git Bash or cmd); hook.py and the shim
    swallow their own errors."""
    aid = agent["id"]
    ws = config_dir(ws, agent)
    old = None
    try:
        srv = json.loads((ws / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["xmuse"]
        if srv.get("command") != "wsl.exe" and (srv.get("env") or {}).get("XMUSE_DESKTOP") != "1":
            old = (srv.get("env") or {}).get("XMUSE_AGENT")  # a CLI-mode identity is being replaced
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if old:
        print(f"one interactive Claude identity per directory; {aid} (desktop) replaces {old}")
    if proc.WINDOWS:
        mcp = {"mcpServers": {"xmuse": {"command": "node", "args": [str(SHIM)], "env": {
            "XMUSE_STATE": str(state), "XMUSE_AGENT": aid, "XMUSE_DESKTOP": "1"}}}}
        def hook(ev: str) -> str:
            return f'"{sys.executable}" .claude/xmuse-hook.py {ev}'
    else:
        mcp = {"mcpServers": {"xmuse": {"command": "wsl.exe", "args": [
            "-d", _distro(), "--", "env", f"XMUSE_STATE={state}", f"XMUSE_AGENT={aid}", "XMUSE_DESKTOP=1", "node",
            str(SHIM)]}}}

        def hook(ev: str) -> str:
            # without the copy in the session's directory, pass: python3 would exit 2, which Claude Code reads as
            # "block the prompt" (one double-quoted sh -c works under both Git Bash and cmd)
            return (f'wsl.exe -d {_distro()} -- sh -c "test ! -f .claude/xmuse-hook.py'
                    f' || exec python3 .claude/xmuse-hook.py {ev}"')
    (ws / ".mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")
    # Git Bash (which runs desktop hooks) rewrites every argument starting with "/": the commands carry only
    # relative paths; state, agent and the venv python are baked into a per-workspace copy of hook.py instead.
    (ws / ".claude").mkdir(exist_ok=True)
    baked = {"state": str(state), "agent": aid, "desktop": True, "python": sys.executable}
    (ws / ".claude" / "xmuse-hook.py").write_text(
        "# generated by `xmuse agent add --desktop` from xmuse/hook.py; do not edit\n"
        f"BAKED = {baked!r}\n" + (Path(__file__).parents[1] / "hook.py").read_text(encoding="utf-8"), encoding="utf-8")
    hooks = {ev: [{"hooks": [{"type": "command", "command": hook(ev), "timeout": 10}]}]
             for ev in ("SessionStart", "SessionEnd", "UserPromptSubmit", "Stop")}
    hooks["SessionStart"].append({"matcher": "compact", "hooks": [{
        "type": "command", "timeout": 10, "command": hook("compact")}]})
    merge_settings(ws / ".claude" / "settings.json", hooks)
    return [ws / ".mcp.json", ws / ".claude" / "settings.json", ws / ".claude" / "xmuse-hook.py"]


def write_config(ws: Path, agent: dict, state: Path) -> list[Path]:
    if is_home(config_dir(ws, agent)):
        raise SystemExit(f"{config_dir(ws, agent)} is a home folder: its .claude/ is the user's own Claude Code "
                         "configuration, not a project's. Use a project folder for this member.")
    if db.settings(agent).get("desktop"):
        return _write_desktop_config(ws, agent, state)
    ws = config_dir(ws, agent)  # the member's own directory (settings.cwd), else the workspace root
    env = {"XMUSE_STATE": str(state), "XMUSE_AGENT": agent["id"], "XMUSE_CHANNEL": "1"}
    mcp = {"mcpServers": {"xmuse": {"command": "node", "args": [str(SHIM)], "env": env}}}
    (ws / ".mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")
    if proc.WINDOWS:  # Claude Code on Windows runs hooks with Git Bash: quote the backslashed paths
        q = shlex.quote
        hook = f"XMUSE_STATE={q(str(state))} XMUSE_AGENT={agent['id']} {q(sys.executable)} " \
               f"{q(str(Path(__file__).parents[1] / 'hook.py'))}"
        compact = f"XMUSE_STATE={q(str(state))} {q(sys.executable)} -m xmuse hook compact"
    else:
        hook = f"XMUSE_STATE={state} XMUSE_AGENT={agent['id']} python3 {Path(__file__).parents[1] / 'hook.py'}"
        compact = f"XMUSE_STATE={state} {sys.executable} -m xmuse hook compact"
    hooks = {ev: [{"hooks": [{"type": "command", "command": f"{hook} {ev}", "timeout": 10}]}]
             for ev in ("SessionStart", "SessionEnd", "UserPromptSubmit", "Stop")}
    hooks["SessionStart"].append({"matcher": "compact", "hooks": [{  # stdout lands in the model's context
        "type": "command", "timeout": 10, "command": compact}]})
    # auto mode: a hub-run member may run Bash (ClaudeResume); this gate asks the hub (POST /v1/risk) and sends what
    # it flags to the user
    hooks["PreToolUse"] = [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"{hook} PreToolUse",
                                                         "timeout": 10}]}]
    (ws / ".claude").mkdir(exist_ok=True)
    merge_settings(ws / ".claude" / "settings.json", hooks)
    return [ws / ".mcp.json", ws / ".claude" / "settings.json"]


def _is_xmuse_hook(group) -> bool:
    """A hooks entry xmuse wrote: its command runs xmuse's hook (the baked copy, hook.py with XMUSE_STATE, or
    `xmuse hook compact`)."""
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return any(isinstance(h, dict) and ("xmuse-hook.py" in str(h.get("command", ""))
                                        or "XMUSE_STATE=" in str(h.get("command", ""))) for h in hooks or [])


def _load_settings(path: Path) -> dict:
    try:
        s = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return s if isinstance(s, dict) else {}


def merge_settings(path: Path, hooks: dict) -> None:
    """Adds xmuse's MCP server, permission and hooks to a .claude/settings.json and keeps everything else in it
    (the project's own settings), replacing only the hook entries xmuse wrote before."""
    s = _load_settings(path)
    servers = [x for x in s.get("enabledMcpjsonServers") or [] if x != "xmuse"]
    s["enabledMcpjsonServers"] = servers + ["xmuse"]
    perms = s.get("permissions") if isinstance(s.get("permissions"), dict) else {}
    allow = [x for x in perms.get("allow") or [] if x != "mcp__xmuse__*"]
    s["permissions"] = {**perms, "allow": allow + ["mcp__xmuse__*"]}
    old = s.get("hooks") if isinstance(s.get("hooks"), dict) else {}
    merged = {ev: [g for g in groups if not _is_xmuse_hook(g)] for ev, groups in old.items() if isinstance(groups, list)}
    for ev, groups in hooks.items():
        merged[ev] = merged.get(ev, []) + groups
    s["hooks"] = merged
    path.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")


def strip_settings(path: Path) -> bool:
    """Takes xmuse's entries out of a .claude/settings.json; the file goes only if nothing else was in it."""
    if not path.exists():
        return False
    s = _load_settings(path)
    if not s:
        return False
    s["enabledMcpjsonServers"] = [x for x in s.get("enabledMcpjsonServers") or [] if x != "xmuse"]
    if isinstance(s.get("permissions"), dict):
        s["permissions"]["allow"] = [x for x in s["permissions"].get("allow") or [] if x != "mcp__xmuse__*"]
        s["permissions"] = {k: v for k, v in s["permissions"].items() if v}
    if isinstance(s.get("hooks"), dict):
        s["hooks"] = {ev: kept for ev, groups in s["hooks"].items() if isinstance(groups, list)
                      for kept in [[g for g in groups if not _is_xmuse_hook(g)]] if kept}
    s = {k: v for k, v in s.items() if v not in ([], {}, None)}
    if s:
        path.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    else:
        path.unlink()
    return True


class ClaudeResume:
    name = "claude_resume"

    def __init__(self, sink, claude_bin: str = "claude"):
        self.sink, self.bin, self.procs = sink, claude_bin, {}

    def start(self, spec: TurnSpec) -> dict:
        s = db.settings(spec.agent)
        sid = spec.session or str(uuid.uuid4())
        cmd = [*proc.argv(self.bin), "-p", spec.prompt, "--output-format", "stream-json", "--verbose",
               "--model", spec.agent["model"], *(["--effort", s["effort"]] if s.get("effort") else []),
               *(["--resume", sid] if spec.session else ["--session-id", sid]),
               "--permission-mode", s.get("permission_mode", "acceptEdits"),
               "--allowedTools", "mcp__xmuse__*", *s.get("allowed_tools", [])]
        before = branch_points(transcript(spec.cwd, sid)) if spec.session else 0
        err = spec.run_log.with_suffix(".err").open("w", encoding="utf-8")
        p = proc.popen(cmd, cwd=spec.cwd, env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=err, text=True, encoding="utf-8")
        self.procs[spec.turn_id] = {"p": p, "interrupted": False}
        threading.Thread(target=self._watch, args=(spec, p, sid, before, err), daemon=True).start()
        return {"pid": p.pid, "handle": sid}

    def _watch(self, spec: TurnSpec, p, sid: str, before: int, err):
        lines = []
        prog = {"tools": 0, "last_tool": None, "text": ""}
        with spec.run_log.open("w", encoding="utf-8") as out:
            for line in p.stdout:
                out.write(line)
                out.flush()  # evidence.py reads this log while the turn still runs (at xmuse_done)
                lines.append(line)
                if scan_claude_line(prog, line):
                    self.sink.progress(spec.turn_id, dict(prog))
        p.wait()
        err.close()
        info, usage = parse_stream(lines)
        sid = info.get("session") or sid
        st = self.procs.pop(spec.turn_id, {})
        note = None
        if spec.session and branch_points(transcript(spec.cwd, sid)) > before:
            note = "fork_detected"
        if st.get("interrupted"):
            status, error = "interrupted", "interrupted by hub"
        elif info.get("ok"):
            status, error = "succeeded", None
        else:
            tail = spec.run_log.with_suffix(".err").read_text(encoding="utf-8")[-400:].strip()
            status, error = "failed", info.get("error") or f"exit {p.returncode}: {tail}"
        retry_at = info.get("retry_at") if status == "failed" else None
        if retry_at:
            error = "usage limit reached"
        if info.get("denied"):
            note = (note + "; " if note else "") + "permission_denied: " + ", ".join(info["denied"])
        self.sink.turn_ended(TurnEnd(spec.turn_id, status, sid, usage, error, note, retry_at,
                                     reply=info.get("reply")))

    def interrupt(self, turn_id: int) -> None:
        st = self.procs.get(turn_id)
        if not st:
            return
        st["interrupted"] = True
        if proc.WINDOWS:  # no SIGINT for a console-less child: end its process tree
            proc.kill_tree(st["p"])
            return
        try:
            os.killpg(st["p"].pid, signal.SIGINT)
            try:
                st["p"].wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(st["p"].pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


class ClaudeChannel:
    """Push into a live TUI through the shim's channel endpoint; the TUI's Stop hook ends the turn."""
    name = "claude_channel"
    flush_wait = 3.0  # seconds to wait for a turn's transcript records after its Stop hook

    def __init__(self, sink, dbf):
        self.sink, self.db, self.turns = sink, dbf, {}  # session -> turn info

    def start(self, spec: TurnSpec) -> dict:
        lease = db.row(self.db().execute(
            "select * from leases where vendor_session=? and holder='tui' and channel_url is not null"
            " order by updated_at desc limit 1", (spec.session,)))
        self.turns[spec.session] = {"turn_id": spec.turn_id, "since": time.time(), "cwd": spec.cwd}
        try:
            req = urllib.request.Request(lease["channel_url"], method="POST",
                                         data=json.dumps({"content": spec.prompt,
                                                          "meta": {"turn": str(spec.turn_id)}}).encode(),
                                         headers={"x-xmuse-nonce": lease["channel_nonce"],
                                                  "content-type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # the TUI went away between presence() and start()
            self.turns.pop(spec.session, None)
            threading.Thread(target=self.sink.turn_ended, daemon=True, args=(
                TurnEnd(spec.turn_id, "failed", spec.session, error=f"channel push failed: {e}"),)).start()
        return {"pid": lease["pid"], "handle": spec.session}

    def stopped(self, session: str, transcript_path: str | None) -> bool:
        t = self.turns.pop(session, None)
        if t is None:
            return False
        path = Path(transcript_path) if transcript_path else transcript(t["cwd"], session)
        read = lambda: transcript_usage(path, since=t["since"] - 1) if path.exists() else Usage()  # noqa: E731
        said = lambda: transcript_reply(path, since=t["since"] - 1) if path.exists() else None  # noqa: E731
        usage = read()
        if usage.calls:
            self.sink.turn_ended(TurnEnd(t["turn_id"], "succeeded", session, usage, reply=said()))
            return True

        def settle(usage=usage):
            # The Stop hook can run before the TUI flushes the turn's assistant records (r7 2026-10-11: a one-call
            # turn was logged ctx=0, its records landed ~0.1 s after Stop): wait for them briefly off the hook path.
            for _ in range(int(self.flush_wait / 0.1)):
                if usage.calls:
                    break
                time.sleep(0.1)
                usage = read()
            self.sink.turn_ended(TurnEnd(t["turn_id"], "succeeded", session, usage, reply=said()))
        threading.Thread(target=settle, daemon=True).start()
        return True

    def interrupt(self, turn_id: int) -> None:
        """A TUI turn cannot be interrupted remotely; stop tracking it (the human can press Esc)."""
        for s, t in list(self.turns.items()):
            if t["turn_id"] == turn_id:
                self.turns.pop(s)
                self.sink.turn_ended(TurnEnd(turn_id, "interrupted", s, error="stopped tracking channel turn"))


class ClaudeDriver:
    vendor = "claude"

    def __init__(self, sink, dbf, claude_bin: str = "claude", ws: Path | None = None):
        self.db, self.ws = dbf, ws
        self.headless = ClaudeResume(sink, claude_bin)
        self.push = ClaudeChannel(sink, dbf)

    def presence(self, agent: dict, session: str | None) -> Presence:
        if session is None:
            return Presence()
        for lease in db.rows(self.db().execute(
                "select * from leases where vendor_session=? and holder='tui'", (session,))):
            if _alive(lease["pid"]):
                return Presence("tui", bool(lease["human_turn"]), bool(lease["channel_url"]))
            with db.tx(self.db()):
                self.db().execute("delete from leases where pid=?", (lease["pid"],))
        return Presence()

    def on_hook(self, agent: dict, event: str, p: dict) -> bool:
        """Hook report from hook.py: {event, session_id, pid (CLAUDE_PID), entrypoint, channels, prompt, ...}."""
        if p.get("desktop"):
            return self._desktop_hook(agent, event, p)
        if p.get("entrypoint") != "cli":  # headless runs are hub-owned; their hooks carry no news
            return False
        pid, sid, now = p["pid"], p.get("session_id"), db.now()
        with db.tx(self.db()):
            if event == "SessionStart":
                self.db().execute(
                    "insert into leases(pid, agent_id, vendor_session, holder, entrypoint, updated_at)"
                    " values(?,?,?,?,?,?) on conflict(pid) do update set vendor_session=excluded.vendor_session,"
                    " updated_at=excluded.updated_at", (pid, agent["id"], sid, "tui", "cli", now))
                self._adopt(agent["id"], sid)
            elif event == "SessionEnd":
                self.db().execute("delete from leases where pid=?", (pid,))
            elif event == "UserPromptSubmit":
                human = not str(p.get("prompt", "")).lstrip().startswith("<channel")
                if human:
                    self.db().execute("update leases set human_turn=1, updated_at=? where pid=?", (now, pid))
            elif event == "Stop":
                self.db().execute("update leases set human_turn=0, updated_at=? where pid=?", (now, pid))
        if event == "Stop":
            self.push.stopped(sid, p.get("transcript_path"))
        return True

    def _desktop_hook(self, agent: dict, event: str, p: dict) -> bool:
        """Claude desktop app: its pid is a Windows pid (never probe /proc), no TUI lease, no push, no headless
        resume. SessionStart makes the session current; SessionEnd only marks it offline."""
        sid = p.get("session_id")
        cur = db.row(self.db().execute(
            "select vendor_session from sessions where agent_id=? and state='current' and thread_id is null",
            (agent["id"],)))
        if sid and event in ("SessionStart", "SessionEnd", "UserPromptSubmit"):
            with db.tx(self.db()):
                if event == "SessionStart" or (event == "UserPromptSubmit" and (cur or {}).get("vendor_session") != sid):
                    self._adopt(agent["id"], sid, "desktop")  # a missed SessionStart is repaired by the first prompt
                    self.db().execute("update sessions set online=1 where agent_id=? and vendor_session=?",
                                      (agent["id"], sid))
                    if event == "SessionStart" and p.get("source") == "compact":  # next prompt re-tells the alignment
                        self.db().execute("delete from seen where session_id in (select id from sessions where"
                                          " agent_id=? and vendor_session=?)", (agent["id"], sid))
                elif event == "UserPromptSubmit":
                    pass
                else:
                    self.db().execute("update sessions set online=0 where agent_id=? and vendor_session=?",
                                      (agent["id"], sid))
        return False

    def register_shim(self, agent: dict, p: dict) -> None:
        """The shim inside a TUI announces its push endpoint (dynamic port) and nonce."""
        with db.tx(self.db()):
            self.db().execute(
                "insert into leases(pid, agent_id, vendor_session, holder, entrypoint, channel_url, channel_nonce,"
                " updated_at) values(?,?,?,?,?,?,?,?) on conflict(pid) do update set"
                " channel_url=excluded.channel_url, channel_nonce=excluded.channel_nonce,"
                " vendor_session=coalesce(leases.vendor_session, excluded.vendor_session),"
                " updated_at=excluded.updated_at",
                (p["claude_pid"], agent["id"], p.get("session_id"), "tui", "cli",
                 f"http://127.0.0.1:{int(p['port'])}/push", p["nonce"], db.now()))

    def _cwd(self, agent_id: str) -> str | None:
        a = db.row(self.db().execute("select * from agents where id=?", (agent_id,)))
        return db.settings(a).get("cwd") if a else None  # None: the workspace (transcript falls back to it)

    def _adopt(self, agent_id: str, sid: str, origin: str = "tui") -> None:
        """A TUI opened for this agent becomes its current session: the hub continues it after.
        Room-less only (v1): thread-bound hub sessions are never adopted or retired here."""
        if origin == "desktop":  # the sidebar member follows the desktop session, so its next join from here is not refused
            self.db().execute("update agents set bound_session=? where id=? and removed=0 and bound_session is not null"
                              " and bound_session!=?", (sid, agent_id, sid))  # callers hold the transaction
        cur = db.row(self.db().execute(
            "select * from sessions where agent_id=? and state='current' and thread_id is null", (agent_id,)))
        if cur and cur["vendor_session"] == sid:
            return
        if cur:
            self.db().execute("update sessions set state='retired', retired_at=?, online=0 where id=?",
                              (db.now(), cur["id"]))
        old = db.row(self.db().execute(
            "select * from sessions where agent_id=? and vendor_session=? and thread_id is null", (agent_id, sid)))
        if old:
            self.db().execute("update sessions set state='current', retired_at=null where id=?", (old["id"],))
        else:
            # cwd: the transcript lives under the project directory the session ran in (a member's own directory)
            self.db().execute("insert into sessions(agent_id, vendor_session, cwd, origin, created_at) values(?,?,?,?,?)",
                              (agent_id, sid, self._cwd(agent_id), origin, db.now()))

    write_config = staticmethod(write_config)

    def attach_command(self, agent: dict, session: str | None) -> str:
        s = db.settings(agent)
        if s.get("desktop"):
            where = win_path(db.workdir(agent, self.ws)) if self.ws else "the workspace"
            if proc.WINDOWS:
                monitor = f'"{sys.executable}" -m xmuse --ws "{self.ws}" watch --agent {agent["id"]}'
            else:
                monitor = (f"MSYS_NO_PATHCONV=1 wsl.exe -d {_distro()} -- {sys.executable} -m xmuse --ws {self.ws} watch --agent {agent['id']}")
            return (f"Open {where} in the Claude desktop app (Code tab), start a new session and call xmuse_whoami "
                    f"to verify.\nMonitor command (run once per session): {monitor}")
        cd = f"cd {shlex.quote(s['cwd'])} && " if s.get("cwd") else ""  # the session's transcript is per directory
        effort = f" --effort {s['effort']}" if s.get("effort") else ""
        return (f"{cd}claude --model {agent['model']}{effort} {'--resume ' + session if session else ''}"
                " --dangerously-load-development-channels server:xmuse")

    def close(self) -> None:
        for t in list(self.headless.procs):
            self.headless.interrupt(t)
