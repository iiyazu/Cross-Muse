"""Paths, defaults and the per-workspace state directory."""
import hashlib
import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger(__name__)

HUMAN = "human"
HUB = "hub"
VIA_CLI = "cli"  # `via` of messages sent with the admin token (`xmuse send`): human, but from a terminal command

# Runaway guards (design §4.4 item 4). Safety stops, not budgets.
DEFAULTS = {
    "wake": "mention",               # experiment switch: mention | all (group threads wake every agent member; group A)
    "alignment": "on",               # experiment switch: on | off (off: no pack section, no curate, xmuse_context = recent messages)
    # T14 master switch (team group T-plain): off = only kind=message. No decision/assumption/question/handoff entries,
    # no injection, no scope or question routing, no dependency wake; tools and prompts no longer offer them.
    "info_layer": "on",
    "milestones": False,             # opt-in local handoff prototype; T3 must refresh its tool manifest
    "interject": True,               # say a new need or artifact into the teammate's running turn (engine._say_notes);
                                     # off: it is delivered when that turn ends
    "review_gate": True,             # done next=none is handed to a member with role "reviewer" first (evidence.py)
    "stall_notice": True,            # a turn that ends with handoffs unreturned notifies the assigner (stall.py)
    "preset_tick": 2.0,             # seconds between checks of a running orchestration preset (preset.py)
    # Chain control plane (is the collaboration running away?): serial hand-offs and revisits, not wakes. A fan-out of
    # five is one hop; A->B->C->D is a pipeline; A->B->A->B is a loop, which the revisit cap stops.
    "max_chain_depth": 8,            # serial turns along one chain (a message's depth = the hop that sent it)
    "max_chain_revisits": 3,         # turns one agent runs on one chain; its next wake caps the chain
    "chain_host_renewals": 0,        # times a depth/revisit cap renews itself (one more set of the two limits) before
                                     # it holds the chain for the human; never for the wake/token fuses below
    # Fuses: a fan-out runaway and the cost insurance. A long focused single-agent task may well be token-heavy.
    "max_chain_wakes": 40,           # wakes per causal chain
    "max_chain_tokens": 100_000_000,  # processed tokens per chain
    "chat_warn_tokens": 50_000,      # chat wakes over this log a warning (M1c task 2)
    "code_warn_tokens": None,        # code wakes never warn (dsh 12-44w is normal); empty on purpose
    "agent_hourly_turns": 40,
    "agent_hourly_tokens": 30_000_000,
    "turn_timeout": 1800,            # seconds before a running turn is interrupted
    "sweep_interval": 15,            # low-frequency fallback scan
    "recent_n": 8,                   # thread messages in a fresh-session bootstrap pack
    "align_global_cap": 40,          # active entries per view layer (design §4.5.1 item 4)
    "align_role_cap": 20,
    "align_thread_cap": 15,
    "align_snapshot_tokens": 12_000,  # injected alignment budgets, estimated as len(text)//3
    "align_delta_tokens": 2_000,
    "body_limit": 4_000,             # chars per xmuse_send body; bigger content goes in a workspace file
    "session_notice_tokens": 400_000,  # one notice per session when its context first passes this
    "memoryos_url": "",              # MemoryOS base URL; empty = not used (contract XMUSE2-M2-MO-CONTRACT)
    "memoryos_skip": [],             # capabilities to leave unused, e.g. ["curate.collab"] for the auditor alone
    "compact_drop_ratio": 0.5,       # a turn's context below this share of the last one's means the vendor compacted
    "recall_budget_tokens": 2_000,  # per over-cap layer, sent as /recall budget_tokens
    "curate_timeout_s": 480,         # /curate collab (background): 2 attempts x 200 s worst case (max_repairs 1)
    "similar_timeout_s": 30,         # /similar (background); a cold embedding cache takes ~3 s
    "audit_timeout_s": 300,          # /audit (background): an expansion and a judge LLM call
    "audit_top": 20,                 # messages the /audit judge reads per superseded entry (DepRecall: top-20)
    "audit_poll_s": 5,               # the auditor looks for new supersedes this often, and after every send
    "audit_retry_s": 60,             # a failed audit is tried once more, at the first poll this long after
    "host_batch_max_s": 600,         # completed results wait at most this long after the first for the host's batch (T0)
    "route_by_duty": False,          # T8a H8: duty routing (route.pick, T4 §8.7) wakes unmentioned members; off by default
    "file_overlap_notice": True,   # per-turn git snapshot of the member workdir; overlapping edits notify the host
    "overlap_window_s": 6 * 3600,  # two members touching the same repo-relative path within this are "overlapping"
    "auto_compact_tokens": 500000,   # T8c H3: an idle member's session past this context is compacted once, automatically
    # OTel trace export: off unless enabled. headers may carry the backend's
    # credentials: never print them, never write them to logs. Endpoint: file config, else the standard
    # OTEL_EXPORTER_OTLP_* env vars, else a local Phoenix.
    "otel": {"enabled": False, "endpoint": "", "headers": {}, "capture_content": False,
             "body_clip": 2000, "interval": 5},
}

MODELS = {"claude": "claude-opus-5-5", "opencode": "opencode-go/muse-spark-1.3-contributor",
          "dsh": "opencode-go/muse-spark-1.3-contributor", "agy": "gemini-3.8-flash-high",
          "t3": "claudeAgent/claude-haiku-5-5"}
FAMILIES = {"claude": "anthropic", "opencode": "opencode", "dsh": "deepseek", "agy": "google", "t3": "t3"}  # fallback when the model says nothing
# The family a peer sees is the model's, not the shell's (audit C; T8): dsh running muse-spark is not "deepseek".
MODEL_FAMILIES = [("claude", "anthropic"), ("deepseek", "deepseek"), ("muse-spark", "opencode"), ("gpt-", "openai"),
                  ("gemini", "google"), ("qwen", "qwen"), ("glm", "zhipu"), ("kimi", "moonshot")]


def family(vendor: str, model: str | None) -> str:
    m = (model or "").lower()
    return next((f for key, f in MODEL_FAMILIES if key in m), FAMILIES[vendor])


def t3_mcp(cfg: dict | None) -> bool:
    """True when t3 members get their xmuse tools from T3's own MCP (config "t3"."tools", default "t3mcp"): they write
    no project-level MCP config. Without a config (None) the question is not asked: the 1b answer, False."""
    return cfg is not None and ((cfg.get("t3") or {}).get("tools") or "t3mcp") == "t3mcp"


def mcp_slot(vendor: str, model: str | None = None, cfg: dict | None = None) -> tuple[str, str] | None:
    """Which single-identity project MCP config file a member writes in its workdir: (slot_name, file_label) or None.
    Shared by init.add_agent and doctor._instances so collision checks stay symmetric across claude/agy/opencode/t3.
    With cfg given, a t3 member in "t3mcp" mode has no slot (T3's MCP serves its tools, nothing is written)."""
    if vendor == "claude":
        return ("claude", ".mcp.json")
    if vendor == "agy":
        return ("antigravity", ".agents/plugins/xmuse/mcp_config.json")
    if vendor == "opencode":
        return ("opencode", "opencode.json")
    if vendor == "t3":
        if t3_mcp(cfg):
            return None
        inst = (model or "").partition("/")[0]
        if inst.startswith("claude"):
            return ("claude", ".mcp.json")
        if inst.startswith("antigravity"):
            return ("antigravity", ".agents/plugins/xmuse/mcp_config.json")
        if inst.startswith("opencode"):
            return ("opencode", "opencode.json")
    return None

REPO = Path(__file__).resolve().parents[3]
SHIM = REPO / "shim" / "server.ts"
SKILL = REPO / "skill" / "xmuse-collab"
TEMPLATES = REPO / "templates"
HOOK = Path(__file__).resolve().parent / "hook.py"
DSH_HOOK = Path(__file__).resolve().parent / "dsh_hook.py"


def is_home(ws: Path) -> bool:
    """A user's home folder (this user's ~, or a Windows profile such as C:\\Users\\<name> or /mnt/c/Users/<name>).
    Its .claude/ is that user's own Claude Code configuration, so a room there would put xmuse's project hooks into
    every session the user starts anywhere."""
    profile = r"(?i)(/mnt/[a-z]|[a-z]:)[/\\]Users[/\\][^/\\]+"
    if re.fullmatch(profile, str(ws).rstrip("/\\")):  # before resolve: on Linux "C:/Users/x" resolves to a relative path
        return True
    p = str(Path(ws).expanduser().resolve()).rstrip("/\\")
    return p == str(Path.home().resolve()).rstrip("/\\") or re.fullmatch(profile, p) is not None


def state_root() -> Path:
    if os.environ.get("XMUSE_STATE_ROOT"):
        return Path(os.environ["XMUSE_STATE_ROOT"])
    if os.name == "nt":  # Windows-native hub (D1): %LOCALAPPDATA%\xmuse\<room>-<hash>
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "xmuse"
    return Path.home() / ".local" / "state" / "xmuse"


def state_dir_for(ws: Path) -> Path:
    ws = ws.resolve()
    return state_root() / f"{ws.name}-{hashlib.sha256(str(ws).encode()).hexdigest()[:8]}"


def find_state(start: Path | None = None) -> Path:
    """Walk up from `start` (default cwd) to the workspace pointer written by `xmuse init`."""
    if os.environ.get("XMUSE_STATE"):
        return Path(os.environ["XMUSE_STATE"])
    p = (start or Path.cwd()).resolve()
    for d in (p, *p.parents):
        f = d / ".xmuse.json"
        if f.exists():
            return Path(json.loads(f.read_text(encoding="utf-8"))["state"])
    raise SystemExit(f"no xmuse workspace at or above {p}; run `xmuse init <workspace>` first")


def load(state: Path) -> dict:
    cfg = json.loads((state / "config.json").read_text(encoding="utf-8"))
    return {**DEFAULTS, **cfg}


# Keys a running hub picks up without a restart (refresh() below). Everything else still needs one: a half-applied
# workspace or model change is worse than a restart notice.
HOT_KEYS = ("agent_hourly_turns", "agent_hourly_tokens")


def refresh(state: Path, cfg: dict) -> bool:
    """Re-read HOT_KEYS from config.json when the file changed. Updates cfg in place (it is shared with the engine,
    curator and auditor, and carries runtime keys like _mo) and never swaps the object. A broken file or a wrongly
    typed value keeps the old value and logs one warning per file version; never raises. Returns True when a key
    changed."""
    path = state / "config.json"
    try:
        st = path.stat()
    except OSError:
        return False
    mark = (st.st_mtime_ns, st.st_size)
    if cfg.get("_config_mark") == mark:
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        if cfg.get("_config_bad_mark") != mark:
            log.warning("xmuse config refresh: cannot parse %s (%s); keeping previous values", path, e)
            cfg["_config_bad_mark"] = mark
        return False
    if not isinstance(raw, dict):
        if cfg.get("_config_bad_mark") != mark:
            log.warning("xmuse config refresh: %s is not a JSON object; keeping previous values", path)
            cfg["_config_bad_mark"] = mark
        return False
    changed = False
    for key in HOT_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            log.warning("xmuse config refresh: ignoring %s=%r (need a number); keeping %r", key, value, cfg.get(key))
            continue
        if value != cfg.get(key):
            cfg[key] = value
            changed = True
    cfg["_config_mark"] = mark
    return changed


def info_on(cfg: dict) -> bool:
    return cfg.get("info_layer", "on") != "off"


def alignment_on(cfg: dict) -> bool:
    """Alignment shown to agents (packs, xmuse_context view, curate): needs the info layer too."""
    return info_on(cfg) and cfg.get("alignment", "on") != "off"
