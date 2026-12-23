"""T3 Code as the executor (form 1b): one wake of a member becomes one T3 run.

The hub keeps scheduling. T3 runs the vendor (Claude Code, Antigravity, Codex, ...) through its own adapters. A small
bridge script inside the fork's checkout (`apps/server/scripts/xmuse-bridge.ts`) speaks the WS RPC T3's own clients
use; this adapter runs it once per turn. Two ways for the member to reach xmuse (config.json "t3"."tools"):
- "t3mcp" (default, F2a): T3's own MCP serves the nine xmuse tools. The bridge binds the T3 thread to the member
  (`bind` in every turn request, before anything is sent), the fork's server forwards the tools to this hub with the
  member's token, and nothing is written into the member's directory. Needs the fork's F2a bridge.
- "project" (form 1b): T3's MCP is off (`T3CODE_CONFIGURE_MCP=0` on the server) and the member reaches xmuse through
  project-level MCP config that write_config leaves in its directory, with a warm-up message for Antigravity.

- Member model: "<T3 provider instance>/<model>", e.g. "claudeAgent/claude-haiku-5-5", "antigravity/gemini-3.8-flash".
- Session: the T3 thread id. Room binding gives each (member, xmuse thread) its own, as for every other vendor.
- Ids come from the hub's turn and the room: a new session's thread is "xmuse-<uid>-<agent>-t<turn>", the run's
  command "xmuse:<uid>:turn:<turn>" and its message "xmuse-<uid>-turn-<turn>", where <uid> is the room's random
  prefix (room_uid). T3's command and thread ids are unique across the whole T3 server, it deduplicates by command
  id and drops a reused id with other content silently (probe 2026-11-26): without the prefix a second room, or this
  room recreated, would reuse "turn 1". A retried turn lands on the same thread and run.
- A run that may have outlived its turn (hub timeout, a bridge that failed after sending, a hub restart) is
  force-stopped in T3, so no run keeps working, and speaking as the member, without a turn.
- The watermark follows the vendor session inside the T3 thread: when T3 reports a different native session for
  the thread, the engine resets the watermark and sends a full snapshot on the next wake.

Configuration (config.json "t3"): port, token_file (a T3 bearer token with orchestration:read/operate scopes,
from `t3 auth session issue`), bridge (path to xmuse-bridge.ts in the T3 checkout), node (a Node new enough
for that checkout), runtime_mode (the room's T3 permission level for members that have not chosen their own,
default "auto"; a member's choice is settings.t3_runtime_mode, see runtime_mode()), timeout (s),
tools ("t3mcp" | "project", default "t3mcp").
"""
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import db
from ..config import SHIM
from .base import Presence, TurnEnd, TurnSpec, Usage

log = logging.getLogger(__name__)

TERMINAL_FRESH = ("Failed to load orchestration V2 thread", "Thread not found")


def _config_rejection_message(spec: TurnSpec, raw_error: str) -> str | None:
    """Classify an explicit T3 member configuration/provider rejection and attach actionable fix guidance.

    Returns None for transient/unknown failures so only definitive configuration rejections pause the member.
    """
    msg = (raw_error or "").strip()
    if not msg:
        return None
    low = msg.lower()
    agent_id = spec.agent["id"]
    model = str(spec.agent.get("model") or "")
    instance = model.partition("/")[0]
    is_codex = instance.lower().startswith("codex") or "codex" in low
    codex_restart_hint = (
        "如改过 Codex 路径或升级 CLI 后仍报旧版本，请重启 T3 服务（`xmuse new-session` 不会更换 T3 服务进程）；"
        if is_codex else ""
    )
    if low.startswith(("diagnostic:missing_project:", "no t3 project at ")):
        return (f"{msg} — 修复：先运行 `t3 project add {spec.cwd}`（或在 T3 中添加该项目），"
                f"完成后运行 `xmuse resume --agent {agent_id}` 重检。")
    if low.startswith("diagnostic:stale_process:"):
        restart_note = codex_restart_hint or "请更新对应 CLI 并重启 T3 服务（`xmuse new-session` 不会更换 T3 服务进程）；"
        return f"{msg} — 修复：{restart_note}完成后运行 `xmuse resume --agent {agent_id}` 重检。"
    if low.startswith(("diagnostic:unauthenticated:", "diagnostic:provider_unavailable:")):
        return (f"{msg} — 修复：请在 T3 中登录或启用实例 `{instance or 'provider'}`，"
                f"完成后运行 `xmuse resume --agent {agent_id}` 重检。")
    if low.startswith(("diagnostic:unsupported_model:", "bridge failed: a t3 member's model is ")):
        return (f"{msg} — 修复：请检查并调整成员模型 `{model}`，{codex_restart_hint}"
                f"完成后运行 `xmuse resume --agent {agent_id}` 重检。")
    return None
# Antigravity gets a plugin's MCP tools only from the second prompt of each ACP process T3 starts (probe 2026-11-26),
# so a new thread opens with this, and the wake goes in right behind it (queue_after_active) as the second prompt.
# Its tokens are not counted in the turn's usage (the bridge reports the wake's run only).
WARMUP = ("[xmuse] Warm-up: this message only gives your tools time to connect; your task arrives in the next "
          "message. Reply with the single word READY. Do not run commands or call tools.")
RUNTIME_MODES = ("approval-required", "auto-accept-edits", "auto", "full-access")  # T3's RuntimeMode, narrowest first
DEFAULT_RUNTIME_MODE = "auto"
TOOLS_MODES = ("t3mcp", "project")
# The bridge that can bind a thread (F2a) has its turn logic in a sibling module; the 1b bridge is one file. Checking
# the sibling's presence tells the two apart without reading the bridge (a comment in it may mention bindThread).
BIND_MODULE = "xmuse-bridge-start.ts"
NOTE_MODULE = "xmuse-bridge-note.ts"  # likewise: an older bridge would read action "note" as a turn to start
REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
APPROVAL_DECISIONS = {"once": "accept", "always": "acceptAlways", "reject": "decline"}
PUBLIC_PROGRESS_KINDS = frozenset(
    ("thinking", "inspect", "command", "file_change", "search", "tool", "approval", "plan", "status", "error")
)
PUBLIC_PROGRESS_STATUSES = frozenset(("in_progress", "completed", "failed", "interrupted", "declined"))
_REDACT_PATTERNS = (
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I), "Bearer [REDACTED]"),
    (re.compile(r"\bBasic\s+[A-Za-z0-9+/=]+", re.I), "Basic [REDACTED]"),
    (re.compile(r"\b(Authorization\s*:\s*)[^\r\n;,]+", re.I), r"\1[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED]"),
    (re.compile(
        r"\b([A-Za-z0-9_]*(?:TOKEN|SECRET|API_KEY|APIKEY|PASSWORD|PASSWD|AUTH|CREDENTIAL|COOKIE|PRIVATE_KEY)[A-Za-z0-9_]*)"
        r"\s*([=:])\s*(?:\"[^\"]*\"|'[^']*'|[^\s;,]+)", re.I), r"\1\2[REDACTED]"),
    (re.compile(r"(?:/[^\s'\"]*)*?/tokens/[^\s'\"]+"), "[REDACTED_PATH]"),
)


def _redact_public_text(raw: str, max_len: int) -> str:
    s = " ".join(str(raw or "").split())
    for pat, repl in _REDACT_PATTERNS:
        s = pat.sub(repl, s)
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _sanitize_progress_items(raw_items) -> list[dict]:
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    for raw in raw_items[-12:]:
        if not isinstance(raw, dict):
            continue
        iid = str(raw.get("id") or "").strip()[:120]
        kind = str(raw.get("kind") or "").strip()
        status = str(raw.get("status") or "").strip()
        if not iid or kind not in PUBLIC_PROGRESS_KINDS or status not in PUBLIC_PROGRESS_STATUSES:
            continue
        if kind == "thinking":
            # Defense in depth: never accept or forward any reasoning body text.
            out.append({"id": iid, "kind": "thinking", "status": status,
                        "label": "正在思考" if status == "in_progress" else "已思考"})
            continue
        label = _redact_public_text(raw.get("label") or "", 120)
        if not label:
            continue
        entry: dict = {"id": iid, "kind": kind, "status": status, "label": label}
        if raw.get("tool"):
            entry["tool"] = _redact_public_text(raw["tool"], 64)
        if raw.get("detail"):
            detail = _redact_public_text(raw["detail"], 160)
            if detail:
                entry["detail"] = detail
        out.append(entry)
    return out


class ApprovalGoneError(Exception):
    """Raised when T3 reports a runtime approval request is no longer pending (resolved/expired/cancelled)."""


def room_uid(state: Path) -> str:
    """Stable random prefix per xmuse state dir so two rooms (or a recreated room) sharing one T3 server
    never collide on T3's globally-unique command_id or thread_id."""
    p = state / "t3_room_uid"
    try:
        val = p.read_text(encoding="utf-8").strip()
        if val:
            return val
    except OSError:
        pass
    val = secrets.token_hex(4)
    state.mkdir(parents=True, exist_ok=True)
    try:
        with os.fdopen(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
            f.write(val + "\n")
        return val
    except FileExistsError:
        return p.read_text(encoding="utf-8").strip() or val


def settings(cfg: dict) -> dict:
    t = dict(cfg.get("t3") or {})
    t.setdefault("port", 47731)
    t.setdefault("runtime_mode", DEFAULT_RUNTIME_MODE)
    t.setdefault("timeout", cfg.get("turn_timeout", 1800))
    t.setdefault("node", "node")
    t.setdefault("tools", "t3mcp")
    return t


def runtime_mode(cfg: dict | None, agent: dict) -> tuple[str, str]:
    """(mode, source) the member's next turn asks T3 for: its own choice ("member"), else the room's ("room"). A stored
    value T3 does not know counts as the narrowest mode, never as a wider one. The bridge steps a mode the provider
    does not offer down to the widest narrower one it does."""
    own = db.settings(agent).get("t3_runtime_mode")
    mode, source = (own, "member") if own is not None else (settings(cfg or {}).get("runtime_mode"), "room")
    return (mode if mode in RUNTIME_MODES else RUNTIME_MODES[0]), source


def tools_mode(cfg: dict | None) -> str:
    """"t3mcp" or "project". An unknown value counts as "project": the safe one, which writes the member's own MCP
    config; precheck and doctor report the bad value."""
    mode = settings(cfg or {}).get("tools")
    return mode if mode in TOOLS_MODES else "project"


def bridge_binds(bridge) -> bool:
    """Whether the bridge script is the F2a one (binds a thread to its member): its sibling module is there."""
    return bool(bridge) and (Path(bridge).parent / BIND_MODULE).is_file()


def split_model(model: str) -> tuple[str, str]:
    """"claudeAgent/claude-haiku-5-5" -> ("claudeAgent", "claude-haiku-5-5")."""
    instance, _, slug = (model or "").partition("/")
    if not instance or not slug:
        raise ValueError(f"a t3 member's model is <T3 provider instance>/<model>, got {model!r}")
    return instance, slug


def usage_of(result: dict, slug: str) -> Usage:
    t = result.get("turnTokenUsage") or {}
    total = result.get("tokenUsage") or {}
    ctx = result.get("contextUsage") or {}
    cached, created = int(t.get("cachedInputTokens") or 0), int(t.get("cacheCreationTokens") or 0)
    inp = int(t.get("inputTokens") or total.get("inputTokens") or 0)
    # turnTokenUsage.inputTokens sums every model call in the turn (not context window occupancy), so never fall back
    # to it for context when tokenUsage / contextUsage is absent (e.g. Antigravity ACP).
    context = int(total.get("usedTokens") or ctx.get("usedTokens") or total.get("inputTokens") or 0)
    return Usage(input=max(inp - cached - created, 0), cache_read=cached, cache_write=created,
                 output=int(t.get("outputTokens") or total.get("outputTokens") or 0),
                 context=context, calls=1 if (inp or t) else 0,
                 mode="code" if (result.get("commands") or result.get("fileChanges")) else "chat", model=slug)


def _thread_id(state: Path, spec: TurnSpec) -> str:
    return spec.session or f"xmuse-{room_uid(state)}-{spec.agent['id']}-t{spec.turn_id}"


class T3Headless:
    name = "t3_bridge"

    def __init__(self, sink, state: Path, cfg: dict):
        self.sink, self.state, self.cfg = sink, state, cfg
        self.runs: dict[int, dict] = {}

    def stop_thread(self, thread_id: str, timeout: float = 15) -> dict:
        t = settings(self.cfg)
        if not thread_id or not t.get("bridge") or not t.get("token_file"):
            return {"ok": False, "error": "t3 stop not configured"}
        try:
            return self.bridge({"action": "stop", "port": t["port"], "tokenFile": str(t["token_file"]),
                                "threadId": thread_id}, timeout)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def bridge(self, request: dict, timeout: float, st: dict | None = None, log_path: Path | None = None,
               turn_id: int | None = None, agent_id: str | None = None) -> dict:
        t = settings(self.cfg)
        if not t.get("bridge"):
            return {"ok": False, "error": "t3.bridge is not configured in config.json"}
        if st is not None and st["stop"].is_set():
            return {"ok": False, "threadId": st.get("thread"), "error": "interrupted before start"}
        argv = [str(t["node"]), str(t["bridge"])]
        p = subprocess.Popen(argv, cwd=str(Path(t["bridge"]).parent.parent), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             errors="replace", bufsize=1)
        if st is not None:
            st["p"] = p
            if st["stop"].is_set() and p.poll() is None:
                p.kill()
        err_chunks: list[str] = []

        def _read_err() -> None:
            if p.stderr is not None:
                err_chunks.append(p.stderr.read())

        err_thread = threading.Thread(target=_read_err, daemon=True)
        err_thread.start()
        timed_out = threading.Event()

        def _kill_timeout() -> None:
            timed_out.set()
            if p.poll() is None:
                p.kill()

        timer = threading.Timer(timeout, _kill_timeout)
        timer.daemon = True
        timer.start()
        out_lines: list[str] = []
        result: dict | None = None
        tools = 0
        lf = None
        try:
            assert p.stdin is not None and p.stdout is not None
            try:
                p.stdin.write(json.dumps(request))
                p.stdin.close()
            except BrokenPipeError:
                pass
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                lf = log_path.open("w", encoding="utf-8")
            for raw in p.stdout:
                out_lines.append(raw)
                if lf is not None:
                    lf.write(raw)
                    lf.flush()
                s = raw.strip()
                if not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if "event" in obj:
                    ev = obj["event"]
                    if ev == "run_started" and st is not None:
                        if obj.get("threadId"):
                            st["thread"] = str(obj["threadId"])
                        st["started"] = True
                    elif ev == "progress" and turn_id is not None and hasattr(self.sink, "progress"):
                        items = _sanitize_progress_items(obj.get("items"))
                        t_count = obj.get("tools")
                        update = {
                            "phase": str(obj.get("phase") or "")[:32] or None,
                            "tools": int(t_count) if isinstance(t_count, int) and not isinstance(t_count, bool) else tools,
                            "last_tool": _redact_public_text(obj.get("lastTool") or "", 64) or None,
                            "items": items,
                        }
                        self.sink.progress(turn_id, update)
                    elif ev == "turn_item" and turn_id is not None and hasattr(self.sink, "progress"):
                        tools += 1
                        it = obj.get("item") or {}
                        self.sink.progress(turn_id, {"tools": tools, "last_tool": str(it.get("type") or "")})
                    elif ev == "approval_request" and obj.get("requestId") and hasattr(self.sink, "approval"):
                        if st is not None:
                            st["pending"].add(str(obj["requestId"]))
                        resources = [x for x in (obj.get("prompt"), obj.get("reason")) if x]
                        current_run = bool(obj.get("currentRun", True))
                        req_payload = {
                            "id": str(obj["requestId"]),
                            "action": str(obj.get("kind") or "approval"),
                            "resources": resources,
                            "current_run": current_run,
                        }
                        if turn_id is not None and current_run:
                            req_payload["turn_id"] = turn_id
                        self.sink.approval(agent_id, obj.get("threadId") or (st or {}).get("thread") or "",
                                           req_payload)
                    elif ev == "approval_resolved" and obj.get("requestId") and hasattr(self.sink, "approval_resolved"):
                        if st is not None:
                            st["pending"].discard(str(obj["requestId"]))
                        self.sink.approval_resolved(str(obj["requestId"]),
                                                    str(obj.get("decision") or obj.get("status") or "resolved"))
                else:
                    result = obj
            p.wait()
            err_thread.join(timeout=2)
            err = "".join(err_chunks)
            if lf is not None and err.strip():
                lf.write("\n--- stderr\n" + err)
                lf.flush()
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
            if lf is not None:
                lf.close()
        if timed_out.is_set():
            tid = (st or {}).get("thread")
            stopped = False
            if tid and request.get("action") != "stop":
                stopped = bool(self.stop_thread(tid, timeout=15).get("ok"))
            # bind the session only to a thread T3 is known to hold: a run_started was seen
            return {"ok": False, "threadId": tid if (st or {}).get("started") else None, "stopped": stopped,
                    "error": f"bridge did not finish within {int(timeout)}s (killed)"}
        if result is None:
            err = "".join(err_chunks)
            return {"ok": False, "error": f"bridge exit {p.returncode}: {(err or ''.join(out_lines)).strip()[-300:]}"}
        return result

    def request(self, spec: TurnSpec) -> dict:
        t = settings(self.cfg)
        if not t.get("token_file"):
            raise ValueError("t3.token_file is not configured in config.json")
        uid = room_uid(self.state)
        instance, slug = split_model(spec.agent["model"])
        mcp = tools_mode(self.cfg) == "t3mcp"
        req = {"port": t["port"], "tokenFile": str(t["token_file"]), "workspace": str(spec.cwd),
                "threadId": spec.session, "threadIdForNew": f"xmuse-{uid}-{spec.agent['id']}-t{spec.turn_id}",
                "instanceId": instance, "model": slug, "runtimeMode": runtime_mode(self.cfg, spec.agent)[0],
                "title": f"xmuse {spec.agent['id']}", "commandId": f"xmuse:{uid}:turn:{spec.turn_id}",
                "messageId": f"xmuse-{uid}-turn-{spec.turn_id}", "text": spec.prompt, "timeoutSec": int(t["timeout"]),
                "warmup": (WARMUP if spec.session is None and instance.startswith("antigravity") and not mcp
                           else None)}
        if a := spec.invocation:
            expected = {"threadId": spec.session, "agentId": spec.agent["id"], "instanceId": instance,
                        "xmuseThreadId": spec.thread, "cwd": str(spec.cwd)}
            if not mcp or not spec.session or any(a["binding"].get(k) != v for k, v in expected.items()):
                raise ValueError("T3 invocation needs the original room, thread, provider and workspace")
            req["invocation"] = {k: a[k] for k in ("kind", "name", "nativeId")}
        effort = db.settings(spec.agent).get("t3_reasoning_effort")
        if effort is not None:
            if effort not in REASONING_EFFORTS:
                raise ValueError("invalid t3_reasoning_effort")
            req["reasoningEffort"] = effort
        if mcp:  # the bridge binds the thread before it opens one or sends anything, every turn (a lost binding heals)
            req["bind"] = {"state": str(self.state), "agentId": spec.agent["id"], "roomUid": uid,
                           "xmuseThreadId": spec.thread or ""}
        return req

    def unbind_member(self, agent_id: str) -> list[str]:
        """The member leaves the room: each of its T3 threads is plain T3 again (no xmuse tools). "t3mcp" only.
        Returns the threads that could not be unbound (they stay bound; the member's token no longer works)."""
        if tools_mode(self.cfg) != "t3mcp":
            return []
        t = settings(self.cfg)
        if not t.get("bridge") or not t.get("token_file"):
            return []
        conn = db.connect(self.state / "hub.db")
        try:
            threads = [r[0] for r in conn.execute(
                "select distinct vendor_session from sessions where agent_id=? and vendor_session is not null",
                (agent_id,))]
        finally:
            conn.close()
        failed = []
        for tid in threads:
            res = self.bridge({"action": "unbind", "port": t["port"], "tokenFile": str(t["token_file"]),
                               "threadId": tid}, 30)
            if not res.get("ok"):
                log.warning("t3 unbind of %s (member %s) failed: %s", tid, agent_id, res.get("error"))
                failed.append(tid)
        return failed

    def start(self, spec: TurnSpec) -> dict:
        # Track the deterministic thread id even on a member's first turn so interrupt() can forceStopThread in T3.
        st = self.runs[spec.turn_id] = {"stop": threading.Event(), "thread": _thread_id(self.state, spec),
                                        "started": False, "pending": set()}
        st["worker"] = threading.Thread(target=self._turn, args=(spec, st), daemon=True)
        st["worker"].start()
        return {"handle": spec.session}

    def _turn(self, spec: TurnSpec, st: dict) -> None:
        slug = (spec.agent.get("model") or "").partition("/")[2] or str(spec.agent.get("model") or "")
        end: TurnEnd | None = None
        try:
            try:
                req = self.request(spec)
                res = self.bridge(req, req["timeoutSec"] + 60, st, spec.run_log, spec.turn_id, spec.agent["id"])
            except Exception as e:  # noqa: BLE001 - a bridge that cannot start still ends the turn
                res = {"ok": False, "sent": False, "error": f"bridge failed: {e}"}
            thread = res.get("threadId") or (st.get("thread") if st.get("started") else None) or spec.session
            usage = usage_of(res, slug) if res.get("ok") else Usage(model=slug)
            native = res.get("nativeId")
            if thread and res.get("compacted"):
                self.sink.compacted(thread)
            reply = res.get("reply")
            # Drain the bridge's last events before stopping. Keep the turn active until the stop
            # returns so a delayed forceStopThread cannot cancel a follow-up on this same thread.
            stopped = res.get("stopped", False)
            if st["stop"].is_set():
                if not stopped:
                    stopped = self.stop_thread(st["thread"]).get("ok")
                end = TurnEnd(spec.turn_id, "interrupted", thread, usage, "interrupted by hub", reply=reply)
            elif not res.get("ok"):
                err = res.get("error") or "bridge failed"
                fresh = not spec.invocation and spec.session is not None and any(s in err for s in TERMINAL_FRESH)
                diag = None if fresh else _config_rejection_message(spec, err)
                if res.get("sent") and not res.get("stopped") and not fresh:
                    # the launch or dispatch went out and the bridge could not stop it (e.g. its socket dropped):
                    # stop it over a fresh connection, or the run keeps working without a turn
                    target = res.get("threadId") or st.get("thread")
                    if target:
                        stopped = self.stop_thread(target).get("ok")
                # Only requeue="hold" when definitely NOT executed (sent is False) and not a native invocation.
                if diag is not None and res.get("sent") is False and not spec.invocation:
                    end = TurnEnd(spec.turn_id, "failed", None if spec.session is None else thread, usage, diag,
                                  requeue="hold")
                else:
                    end = TurnEnd(spec.turn_id, "failed", None if fresh else thread, usage, diag or err,
                                  requeue="fresh" if fresh else None)
            elif res.get("status") == "succeeded":
                end = TurnEnd(spec.turn_id, "succeeded", thread, usage, reply=reply)
            else:
                raw_run_err = str(res.get("runError") or "")
                diag = _config_rejection_message(spec, raw_run_err) if raw_run_err else None
                zero_work = (res.get("commands") == 0 and res.get("fileChanges") == 0
                             and not (reply or "").strip())
                if raw_run_err and raw_run_err.lstrip().startswith("{"):
                    try:
                        failure = json.loads(raw_run_err)
                        error = failure.get("error", failure)
                        if isinstance(error, dict) and error.get("code") == "model_not_found":
                            diag = _config_rejection_message(spec, "diagnostic:unsupported_model: " + raw_run_err)
                    except ValueError:
                        pass
                if (diag is not None and res.get("status") == "failed" and zero_work and not spec.invocation):
                    end = TurnEnd(spec.turn_id, "failed", None if spec.session is None else thread, usage, diag,
                                  requeue="hold")
                else:
                    detail = f": {diag or raw_run_err}" if raw_run_err else ""
                    end = TurnEnd(spec.turn_id, res.get("status") or "failed", thread, usage,
                                  f"T3 run {res.get('runStatus')}{detail}", reply=reply)
            if isinstance(native, str) and native and end.session:
                end.native_id = native
            if stopped:
                for request_id in st["pending"]:
                    self.sink.approval_resolved(request_id, "expired")
        except Exception as e:  # noqa: BLE001 - never leave a turn stuck in running
            end = TurnEnd(spec.turn_id, "failed", spec.session, Usage(model=slug), f"t3 turn finalization error: {e}")
        finally:
            self.runs.pop(spec.turn_id, None)
        self.sink.turn_ended(end)

    def interject(self, turn_id: int, note_id: int, text: str) -> str | None:
        """Say one short text into the T3 run of a turn; it goes on with its task. Returns None once T3 has taken it,
        else why not. The bridge never restarts or interrupts the run for it, and waits while the run is starting."""
        st, t = self.runs.get(turn_id), settings(self.cfg)
        if not st or st["stop"].is_set():
            return "the turn is over"
        if not t.get("bridge") or not (Path(t["bridge"]).parent / NOTE_MODULE).is_file():
            return "this T3 bridge cannot say notes"
        uid = room_uid(self.state)
        res = self.bridge({"action": "note", "port": t["port"], "tokenFile": str(t["token_file"]),
                           "threadId": st["thread"], "turnMessageId": f"xmuse-{uid}-turn-{turn_id}",
                           "commandId": f"xmuse:{uid}:note:{note_id}", "messageId": f"xmuse-{uid}-note-{note_id}",
                           "text": text, "timeoutSec": 60}, 75)
        return None if res.get("ok") else str(res.get("error") or "T3 did not take it")

    def interrupt(self, turn_id: int) -> threading.Thread | None:
        """Kill the bridge. The turn worker force-stops T3 and closes its pending approvals."""
        st = self.runs.get(turn_id)
        if not st:
            return None
        st["stop"].set()
        p = st.get("p")
        if p is not None and p.poll() is None:
            p.kill()
        return st["worker"]


def _merge_json(path: Path, update) -> None:
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except ValueError:
            data = {}
    update(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class T3Driver:
    vendor = "t3"
    push = None  # people use the T3 client on the thread itself; the hub does not push into it

    def __init__(self, sink, state: Path, cfg: dict):
        self.state, self.cfg = state, cfg
        self.headless = T3Headless(sink, state, cfg)

    def presence(self, agent: dict, session: str | None) -> Presence:
        return Presence("free", False, False)

    def precheck(self, agent: dict, ws: Path) -> str | None:
        t = settings(self.cfg)
        try:
            split_model(agent["model"])
        except ValueError as e:
            # Never escalate a single member's broken model into a global Hub startup failure:
            # the member will be diagnosed and paused individually on its first turn.
            log.warning("t3 member %s has invalid model %r (will pause on first turn): %s",
                        agent.get("id"), agent.get("model"), e)
        if t.get("runtime_mode") not in RUNTIME_MODES:
            return f"t3.runtime_mode must be one of {', '.join(RUNTIME_MODES)} (got {t.get('runtime_mode')!r})"
        raw_node = str(t.get("node") or "node")
        if not (Path(raw_node).is_file() or shutil.which(raw_node)):
            return f"t3.node not found ({raw_node!r})"
        for key in ("bridge", "token_file"):
            if not t.get(key) or not Path(t[key]).exists():
                return f"t3.{key} is not set or does not exist ({t.get(key)!r})"
        if t.get("tools") not in TOOLS_MODES:
            return f"t3.tools must be one of {', '.join(TOOLS_MODES)} (got {t.get('tools')!r})"
        if tools_mode(self.cfg) == "t3mcp" and not bridge_binds(t["bridge"]):
            return (f"t3.tools is t3mcp but {t['bridge']} cannot bind threads (no {BIND_MODULE} next to it): point "
                    f"t3.bridge at the fork's apps/server/scripts/xmuse-bridge.ts (F2a), or set t3.tools to project")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{t['port']}/", timeout=5):
                pass
        except urllib.error.HTTPError:
            pass  # any HTTP answer means the server is up (no web bundle answers 503)
        except Exception as e:  # noqa: BLE001
            return f"T3 server not reachable on 127.0.0.1:{t['port']}: {e}"
        return None

    def approve(self, session: str, request_id: str, decision: str, agent_id: str | None = None) -> None:
        mapped = APPROVAL_DECISIONS.get(decision)
        if not mapped:
            raise ValueError(f"decision must be one of {', '.join(APPROVAL_DECISIONS)}, got {decision!r}")
        t = settings(self.cfg)
        if not t.get("bridge") or not t.get("token_file"):
            raise ConnectionError("t3.bridge or t3.token_file is not configured")
        uid = room_uid(self.state)
        res = self.headless.bridge({
            "action": "approve", "port": t["port"], "tokenFile": str(t["token_file"]),
            "threadId": session, "requestId": request_id, "decision": mapped,
            "commandId": f"xmuse:{uid}:approve:{request_id}:{mapped}",
        }, timeout=30)
        if res.get("ok"):
            return
        err = str(res.get("error") or "T3 approval failed")
        low = err.lower()
        if any(s in low for s in ("unreachable", "econnrefused", "connection refused")):
            raise ConnectionError(err)
        if any(s in low for s in ("not found", "already", "resolved", "expired", "cancelled", "canceled", "no pending")):
            raise ApprovalGoneError(err)
        raise RuntimeError(err)

    def recover_turn(self, turn: dict, vendor_session: str | None) -> str | None:
        """Hub restart recovery: stop the T3 run a turn left running when the hub went down. Returns the thread it
        stopped (its pending approvals died with the run), None when the stop did not go through."""
        uid = room_uid(self.state)
        tid = vendor_session or f"xmuse-{uid}-{turn['agent_id']}-t{turn['id']}"
        return tid if self.headless.stop_thread(tid, timeout=10).get("ok") else None

    def on_hook(self, agent: dict, event: str, payload: dict) -> bool:
        return False

    @staticmethod
    def write_config(ws: Path, agent: dict, state: Path, cfg: dict | None = None) -> list[Path]:
        """MCP only: T3 answers permission requests itself, and xmuse's vendor hooks would fire inside T3's
        sessions and read as a person at the keyboard. Claude reads the project .mcp.json (the Agent SDK loads
        every settings source when T3 sets none); Antigravity reads project plugins even under T3's private
        GEMINI_HOME; OpenCode reads project opencode.json on the first prompt (code-mode tools); Codex keeps
        the user's CODEX_HOME, so its config is left to the user. With cfg given and "t3.tools" "t3mcp" nothing is
        written: T3's own MCP serves the xmuse tools, and a project-level copy would list each of them twice."""
        if cfg is not None and tools_mode(cfg) == "t3mcp":
            return []
        ws = Path(db.settings(agent).get("cwd") or ws)
        instance = (agent.get("model") or "").partition("/")[0]
        server = {"command": "node", "args": [str(SHIM)],
                  "env": {"XMUSE_STATE": str(state), "XMUSE_AGENT": agent["id"]}}
        out: list[Path] = []
        if instance.startswith("claude"):
            _merge_json(ws / ".mcp.json", lambda d: d.setdefault("mcpServers", {}).__setitem__("xmuse", server))
            (ws / ".claude").mkdir(exist_ok=True)

            def allow(d):
                servers = [x for x in (d.get("enabledMcpjsonServers") or []) if x != "xmuse"]
                d["enabledMcpjsonServers"] = servers + ["xmuse"]
                rules = d.setdefault("permissions", {}).setdefault("allow", [])
                if "mcp__xmuse__*" not in rules:
                    rules.append("mcp__xmuse__*")
            _merge_json(ws / ".claude" / "settings.json", allow)
            out += [ws / ".mcp.json", ws / ".claude" / "settings.json"]
        elif instance.startswith("antigravity"):
            plug = ws / ".agents" / "plugins" / "xmuse"
            plug.mkdir(parents=True, exist_ok=True)
            (plug / "plugin.json").write_text(json.dumps({"name": "xmuse"}, indent=2) + "\n", encoding="utf-8")
            (plug / "mcp_config.json").write_text(json.dumps({"mcpServers": {"xmuse": server}}, indent=2) + "\n",
                                                  encoding="utf-8")
            out += [plug / "plugin.json", plug / "mcp_config.json"]
        elif instance.startswith("opencode"):
            oc_server = {"type": "local", "command": ["node", str(SHIM)],
                         "environment": {"XMUSE_STATE": str(state), "XMUSE_AGENT": agent["id"]}}
            oc_allow = {"action": "xmuse_*", "resource": "*", "effect": "allow"}

            def patch_oc(d):
                d.setdefault("$schema", "https://opencode.ai/config.json")
                d.setdefault("mcp", {}).setdefault("servers", {})["xmuse"] = oc_server
                rules = d.setdefault("permissions", [])
                if isinstance(rules, list) and not any(
                    isinstance(r, dict) and r.get("action") == "xmuse_*" and r.get("effect") == "allow"
                    for r in rules
                ):
                    rules.insert(0, oc_allow)
            _merge_json(ws / "opencode.json", patch_oc)
            out.append(ws / "opencode.json")
        else:
            log.warning("t3 member %s on instance %r: no project-level MCP config written; add the xmuse shim to "
                        "that provider's own config", agent["id"], instance)
        return out

    def attach_command(self, agent: dict, session: str | None) -> str:
        port = settings(self.cfg)["port"]
        return (f"open the member's T3 thread{' ' + session if session else ''} in a T3 client connected to "
                f"127.0.0.1:{port}")

    def close(self) -> None:
        """Hub shutdown: stop every running T3 run, all at once, waiting at most 10 s in total."""
        stoppers = [s for s in (self.headless.interrupt(t) for t in list(self.headless.runs)) if s is not None]
        deadline = time.monotonic() + 10
        for s in stoppers:
            s.join(timeout=max(0.0, deadline - time.monotonic()))
