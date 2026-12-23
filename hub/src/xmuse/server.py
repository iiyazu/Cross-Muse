"""xmuse-hub process: loopback HTTP for the shim, hooks and the CLI (api.py); runs the engine thread.

Auth: every agent holds a bearer JWT the hub signed (auth.py; tokens/<agent>, 0600; only its sha256 is in
hub.db); the CLI uses tokens/_admin and speaks as 'human'. Simplified from v1 plugin grants +
pairing: one workspace, one user, no remote hosts, so no pairing codes, scopes or expiry.
"""
import json
import logging
import os
import re
import shutil
import signal
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path

from . import agents, align, api, audit, auth, config, db, dispatch, hublock, mail, memoryos, milestone, otel, peer, preset, registry
from . import share, snapshot, threads
from . import wakepack
from . import otel_remote
from . import room as rooms
from .adapters import t3
from .adapters.agy import AgyDriver
from .adapters.t3 import ApprovalGoneError, T3Driver
from .adapters.claude import ClaudeDriver
from .adapters.dsh import DshDriver
from .adapters.opencode import POLICIES, OpenCodeDriver, Server
from .auth import digest  # noqa: F401 - tests and older callers import it from here
from .engine import Engine
from .risk import risky, risky_paths
from .tools import ToolError, tools_for, validate


log = logging.getLogger("xmuse.hub")


class Hub:
    def __init__(self, state: Path, claude_bin: str | None = None, oc_base: str | None = None,
                 human_check: bool = True):
        self.lock = hublock.acquire(state)  # first: one hub per state dir (raises HubLocked); closed by shutdown()
        try:
            self._setup(state, claude_bin, oc_base, human_check)
        except BaseException:
            self.close_lock()
            raise

    def close_lock(self) -> None:
        lock, self.lock = self.lock, None
        if lock:
            lock.close()

    def _setup(self, state: Path, claude_bin: str | None, oc_base, human_check: bool) -> None:
        # human_check is a constructor argument, never config: an agent can edit config.json, not the hub's argv
        self.state, self.cfg, self.human_check = state, config.load(state), human_check
        claude_bin = claude_bin or self.cfg.get("claude_bin", "claude")
        self.ws = Path(self.cfg["workspace"])
        from .init import write_prompts  # init imports this module
        self.tools = tools_for(self.cfg)  # info layer off: only what T-plain may use, here and in tools.json
        write_prompts(self.ws, state, self.cfg)
        if not config.info_on(self.cfg):
            log.warning("information layer off: plain messages only (no entries, injection, routing or dependency wake)")
        self.db = db.Pool(state / "hub.db")
        db.init(state / "hub.db").close()
        from .init import sync_member_dirs
        sync_member_dirs(self.ws, state, self.cfg)  # members' worktrees outside the workspace
        with db.tx(self.db()) as c:  # databases from before T8 stored the shell's family; peers see the model's
            for aid, vendor, model in c.execute("select id, vendor, model from agents").fetchall():
                c.execute("update agents set family=? where id=?", (config.family(vendor, model), aid))
            # standalone operator tokens (POST /v1/operator) live in client memory only; revoke them on hub restart.
            c.execute("delete from operators where member_id is null")
        self.mo = self.cfg["_mo"] = memoryos.Client(self.cfg["memoryos_url"], self.cfg["memoryos_skip"])  # align.view reads it from cfg
        otel_remote.install(self)  # optional: MemoryOS calls in the traces when export is on (otel_remote.py)
        self.curator = memoryos.Curator(self.mo, self.db, self.cfg)
        self.auditor = audit.Auditor(self.mo, self.db, self.cfg)  # supersedes -> /audit, in its own thread
        self.relay_cv = threading.Condition()  # notified after every request; /v1/relay/poll re-checks the db
        self.stopping = threading.Event()
        self.done = threading.Event()  # serve() returns when set (signal, or /v1/admin/shutdown)
        self.key = auth.signing_key(state)
        migrated = auth.migrate(state, self.db())
        if migrated:
            log.warning("re-issued pre-JWT tokens as JWTs for %s; their running MCP shims (and the sidebars) need a "
                        "restart or a re-join", ", ".join(migrated))
        self.admin = digest((state / "tokens" / "_admin").read_text(encoding="utf-8").strip())
        self.view_lock, self.view_fp = threading.Lock(), None  # sidebar view version (room.fingerprint)
        self.join_lock, self.started_at = threading.Lock(), time.time()
        self.version = rooms.stored_version(self.db())
        self.engine = Engine(state, self.cfg, self.db, {}, self.ws)
        self.engine.on_progress = self._notify_relay
        policy = os.environ.get("XMUSE_SHELL_POLICY") or "auto"
        if policy not in POLICIES:
            raise SystemExit(f"XMUSE_SHELL_POLICY must be one of {', '.join(POLICIES)}, not {policy!r}")
        self.engine.shell_policy = policy
        if policy not in ("auto", "allowlist"):
            log.warning("shell approval policy %s: %s", policy,
                        "everything approved, build/test runners flagged, no human" if policy ==
                        "open-experiment" else "bypassable blocklist for unattended experiments")
        self.preset = preset.Orchestrator(self)
        self.engine.drivers["claude"] = ClaudeDriver(self.engine, self.db, claude_bin, self.ws)
        ocs = [r for r in self.db().execute("select * from agents where vendor='opencode' order by id")]
        if ocs:  # one server per OpenCode agent (T12); oc_base: an already running server (tests), str or {agent: url}
            binary = self.cfg.get("opencode_bin", "opencode")
            servers = {a["id"]: Server(self.ws, state, a["id"], binary=binary, cwd=db.workdir(a, self.ws),
                                 base=oc_base.get(a["id"]) if isinstance(oc_base, dict) else oc_base) for a in ocs}
            if oc_base is None:
                for srv in servers.values():
                    srv.start()
            self.engine.drivers["opencode"] = OpenCodeDriver(self.engine, servers, start=oc_base is None)
        if self.db().execute("select 1 from agents where vendor='dsh'").fetchone():
            self.engine.drivers["dsh"] = DshDriver(self.engine, state, self.cfg)
        if self.db().execute("select 1 from agents where vendor='agy'").fetchone():
            self.engine.drivers["agy"] = AgyDriver(self.engine, state, self.cfg)
        if self.db().execute("select 1 from agents where vendor='t3'").fetchone():
            self.engine.drivers["t3"] = T3Driver(self.engine, state, self.cfg)
        self.engine.recover_drivers()
        self.expire_stale_approvals()

    def precheck(self) -> list[str]:
        """Each agent's explicit model must exist before anything is delivered (dsh: about 10 s per model)."""
        errors = []
        for a in db.rows(self.db().execute("select * from agents order by id")):
            if a["vendor"] == "t3" and not db.polled(a) and not a["removed"]:
                instance, _, model = (a["model"] or "").partition("/")
                if not instance or not model:
                    mail.notice(self.db(), mail.dm_id(a["id"], config.HUMAN),
                                f"{a['id']}: T3 模型配置无效，请改为 provider/model 后再派活。")
            check = getattr(self.engine.drivers[a["vendor"]], "precheck", None)
            err = check and not db.polled(a) and check(a, self.ws)  # polled agents never run in the background
            if err:
                errors.append(f"{a['id']}: model {a['model']} unusable: {err}")
        return errors

    def who(self, header: str | None) -> str | None:
        """The agent API's caller: an agent's id, or 'human' for the admin token (an operator token is not one)."""
        p = rooms.principal(self.db(), self.key, self.admin, header)
        if p is None or p.kind == "operator":
            return None
        return config.HUMAN if p.kind == "admin" else p.member

    # ---- request handlers: (caller, body) -> result -----------------------------------
    def tool(self, agent: str, name: str, args: dict, session: str | None = None):
        self.check_session(agent, session)
        args = validate(name, args, self.tools)
        conn = self.db()
        if name == "xmuse_send":
            if len(args["body"]) > self.cfg["body_limit"]:
                raise ToolError("body_too_long", f"body is {len(args['body'])} chars, the limit is "
                                f"{self.cfg['body_limit']}: write the content to a file in the workspace and send its path")
            sender, via = agent, None
            if args.get("on_behalf_of"):  # a desktop coordinator relaying the user's own words
                a = db.row(conn.execute("select * from agents where id=?", (agent,)))
                if not db.settings(a).get("desktop"):
                    raise ToolError("invalid_arguments", "on_behalf_of is only for the desktop coordinator session")
                sender, via = config.HUMAN, agent
            out = mail.send(conn, self.cfg, sender, args["to"], args["body"], args.get("kind", "message"),
                            args.get("mentions"), args.get("why"), None, args.get("scope"), args.get("supersedes"),
                            args.get("resolves"), args.get("depends_on"), via, new_members=args.get("members"),
                            notify=args.get("notify"), reply_to=args.get("reply_to"))
            self.curator.kick(out["thread_id"])
            self.auditor.kick()
            self.engine.kick()
            return {"id": out["id"], "thread": out["thread_id"], "woken": out.get("woken", []),
                    **({"pushed": out["pushed"]} if out.get("pushed") else {}),
                    **({"entries": out["entries"]} if out.get("entries") else {}),
                    **{k: out[k] for k in ("blocked", "released", "routed_to") if out.get(k)},
                    **({"duplicate": True} if out.get("duplicate") else {})}
        if name == "xmuse_dependency":
            out = milestone.act(conn, agent, args)
            self.engine.kick()  # a released step wakes its consumer; a new note is said or delivered
            return out
        if name == "xmuse_inbox":
            return mail.inbox(conn, agent, args.get("unread_only", True))
        if name == "xmuse_ack":
            return {"acked": mail.ack(conn, agent, args["ids"], args.get("outcome"))}
        if name == "xmuse_thread":
            return mail.thread(conn, agent, args["id"], args.get("query"), args.get("limit", 20), args.get("before"))
        if name == "xmuse_leave_thread":
            return threads.leave(conn, agent, args["thread"])
        if name == "xmuse_context" and not config.alignment_on(self.cfg):  # M1 behaviour: recent messages only
            tids = [args["topic"]] if args.get("topic") else [r[0] for r in conn.execute(
                "select thread_id from thread_members where member=? order by 1", (agent,))]
            return {"threads": [mail.thread(conn, agent, t) for t in tids]}
        if name == "xmuse_context":
            return align.view(conn, self.cfg, agent, args.get("topic"), args.get("topic") or "")
        if name == "xmuse_done":
            out = mail.done(conn, agent, args["summary"], args["next"], args.get("declares"), args.get("stage"),
                            outcome=args.get("outcome"), evidence=args.get("evidence"), cfg=self.cfg,
                            answers=args.get("answers"))
            self.engine.kick()  # a result for the host, or a review handoff, may wake someone
            return out
        if name == "xmuse_share":
            out = share.request(conn, self.cfg, agent, args)
            self.engine.kick()
            return out
        if name == "xmuse_approve":  # the user's decision, relayed by the coordinator; recorded with its words
            a = db.row(conn.execute("select * from agents where id=?", (agent,)))
            if not db.settings(a).get("desktop"):
                raise ToolError("invalid_arguments", "xmuse_approve is only for the desktop coordinator session; "
                                                     "ask the user, who decides through the coordinator")
            out = self.admin_approve({"id": args["id"], "decision": args["decision"]},
                                     via=agent, user_said=args["user_said"])
            return out
        return mail.whoami(conn, agent, str(self.ws))

    def snapshot(self, agent: str, body: dict, session: str | None = None):
        """POST /v1/snapshot (F2b): what a t3 member has lost when T3 put it in a new native session inside the same T3
        thread, cut to body["budget_chars"] (snapshot.py). Reads only; no wake, no watermark."""
        self.check_session(agent, session)
        budget = body.get("budget_chars")
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise ToolError("invalid_arguments", "budget_chars must be a non-negative integer")
        a = db.row(self.db().execute("select * from agents where id=? and removed=0", (agent,)))
        if a is None or a["vendor"] != "t3":
            raise ToolError("invalid_arguments", "a snapshot is only for t3 members")
        return snapshot.render(self.db(), self.cfg, a, str(db.workdir(a, self.ws)), budget)

    def hook(self, agent: str, body: dict):
        a = db.row(self.db().execute("select * from agents where id=?", (agent,)))
        if self.engine.drivers[a["vendor"]].on_hook(a, body["event"], body):
            self.engine.kick()
        if body.get("desktop"):  # the hook prints a reminder from these counts (stdout reaches the model)
            out = {"ok": True, **mail.pending(self.db(), agent)}
            if body["event"] == "UserPromptSubmit":
                out["context"] = self._desktop_context(a)
            return out
        return {"ok": True}

    def _desktop_context(self, agent: dict) -> str:
        """Alignment snapshot/delta plus unread list for a desktop coordinator's prompt; advances the session
        watermark (a turn-less wake). Nothing is marked read."""
        conn = self.db()
        s = db.row(conn.execute("select id from sessions where agent_id=? and state='current' and thread_id is null",
                                (agent["id"],))) or \
            db.row(conn.execute("select id from sessions where agent_id=? and state='current' order by id desc limit 1",
                                (agent["id"],)))
        inj = wakepack.inject(conn, self.cfg, agent, s and s["id"])
        if s:
            with db.tx(conn):
                conn.execute("insert or replace into seen values(?,?)", (s["id"], inj.seq))
        log.info("desktop-inject %s mode=%s tokens=%d", agent["id"], inj.mode, inj.tokens)
        return inj.text

    def register(self, agent: str, body: dict):
        a = db.row(self.db().execute("select * from agents where id=?", (agent,)))
        self.engine.drivers[a["vendor"]].register_shim(a, body)
        self.engine.kick()
        return {"ok": True}

    def admin_send(self, body: dict):
        # `xmuse send` is the admin token, readable by any local process: recorded as the user's, but visibly via the CLI
        out = mail.send(self.db(), self.cfg, config.HUMAN, body.get("to") or "#room", body["body"],
                        body.get("kind", "message"), body.get("mentions"), body.get("why"), body.get("idem"),
                        body.get("scope"), body.get("supersedes"), via=config.VIA_CLI)
        self.curator.kick(out["thread_id"])
        self.auditor.kick()
        self.engine.kick()
        return {"id": out["id"], "thread": out["thread_id"], "chain": out["chain_id"], "woken": out.get("woken", []),
                **({"pushed": out["pushed"]} if out.get("pushed") else {}),
                **({"routed_to": out["routed_to"]} if out.get("routed_to") else {})}

    def act_stop(self, p: rooms.Principal, b: dict) -> dict:
        """T8c panel stop button (operator only): cancel queued mail, interrupt running turns."""
        a = self._member(b.get("member"))
        thread = b.get("thread")
        if thread is not None and not isinstance(thread, str):
            raise rooms.ApiError(400, "bad_request", "thread must be a string")
        out = self.engine.call(self.engine.stop, a["id"], thread)
        return {"ok": True, "stopped": bool(out["canceled_deliveries"] or out["interrupted_turns"])}

    RETRACTED = "（用户撤回了这条消息）"

    def act_retract(self, p: rooms.Principal, b: dict) -> dict:
        """Panel "撤回" (operator only): take back one of the user's own messages. Deliveries not yet taken are
        canceled, a running turn that took it is interrupted, and the body is replaced so later reads of the
        thread do not carry it. Returns whose deliveries were canceled and whose turn was interrupted."""
        mid = b.get("id")
        if not isinstance(mid, int) or isinstance(mid, bool):
            raise rooms.ApiError(400, "bad_request", "retract needs id (message id)")
        conn = self.db()
        m = db.row(conn.execute("select * from messages where id=?", (mid,)))
        if m is None:
            raise rooms.ApiError(404, "unknown_message", f"no message {mid}")
        if m["sender"] != config.HUMAN or m["kind"] != "message":
            raise rooms.ApiError(403, "not_yours", "only the user's own messages can be retracted")
        if m.get("retracted_at"):
            return {"ok": True, "already": True, "canceled": [], "interrupted": []}
        with db.tx(conn):
            spared = [r[0] for r in conn.execute(
                "select recipient from deliveries where message_id=?"
                " and (state in ('queued','held','blocked') or (state='passive' and read_at is null))", (mid,))]
            conn.execute("update deliveries set state='canceled', updated_at=? where message_id=?"
                         " and (state in ('queued','held','blocked') or (state='passive' and read_at is null))",
                         (db.now(), mid))
            turns = [r[0] for r in conn.execute(
                "select distinct d.turn_id from deliveries d join turns t on t.id=d.turn_id"
                " where d.message_id=? and d.state='admitted' and t.state='running'", (mid,))]
            conn.execute("update messages set body=?, retracted_at=? where id=?", (self.RETRACTED, db.now(), mid))
        stopped = self.engine.call(self.engine.interrupt_turns, turns) if turns else []
        interrupted = [r[0] for r in conn.execute(
            f"select agent_id from turns where id in ({','.join('?' * len(stopped))})", stopped)] if stopped else []
        self.engine.kick()
        return {"ok": True, "canceled": spared, "interrupted": interrupted}

    def act_compact(self, p: rooms.Principal, b: dict) -> dict:
        """T8c H3 manual compaction (operator only): opencode members only; async, returns at once."""
        from . import compact as _compact_mod
        a = self._member(b.get("member"))
        if a["vendor"] != "opencode":
            raise rooms.ApiError(400, "unsupported", f"{a['vendor']} has no hub-triggered compaction")
        if self.db().execute("select 1 from turns where agent_id=? and state='running'",
                             (a["id"],)).fetchone():
            raise rooms.ApiError(409, "busy", f"{a['id']} is running a turn")
        s = _compact_mod.session_for(self.db(), a["id"], b.get("thread"))
        if s is None:
            raise rooms.ApiError(400, "no_session", f"{a['id']} has no session to compact")
        text = _compact_mod.instructions(self.db(), self.cfg, a["id"])
        drv = self.engine.drivers.get("opencode")
        if drv is None:
            raise rooms.ApiError(400, "unsupported", "no opencode driver in this hub")
        _compact_mod.launch(self.db, drv, a["id"], s["id"], s["vendor_session"], text)
        return {"ok": True}

    def compact_instructions(self, member: str) -> dict:
        """GET /v1/compact_instructions (operator): the current summarization instruction for mod."""
        from . import compact as _compact_mod
        self._member(member)
        return {"text": _compact_mod.instructions(self.db(), self.cfg, member)}

    def admin_stop(self, body: dict):
        return self.engine.call(self.engine.stop, body.get("agent"), body.get("thread"))

    def admin_resume(self, body: dict):
        with db.tx(self.db()) as c:
            c.execute("update agents set paused=0, paused_until=null where id=?", (body["agent"],))
        self.engine.kick()
        return {"ok": True}

    def admin_thread(self, body: dict):
        with db.tx(self.db()) as c:
            c.execute("update threads set owner=? where id=?", (body.get("owner"), body["id"]))
        return {"ok": True}

    def admin_align(self, body: dict):
        out = align.review(self.db(), body["op"], body["id"])
        self.auditor.kick()  # a confirmed proposal may supersede an entry
        self.engine.kick()  # a confirmed entry may unblock a handoff (align.release)
        return out

    def admin_close(self, body: dict):
        self.curator.kick(body["id"], closed=True)  # reads the thread's entries before they are archived
        out = align.close_thread(self.db(), body["id"])
        self.engine.kick()
        return out

    def admin_compact(self, body: dict):
        """Claude's SessionStart(compact) hook: the session is re-told the alignment right now, so its
        watermark is the current version (the next wake sends only a delta)."""
        return self.engine.call(self._compact, body["session_id"])

    def _compact(self, vendor_session: str):
        conn = self.db()
        s = db.row(conn.execute("select id, agent_id from sessions where vendor_session=? order by id desc limit 1",
                                (vendor_session,)))
        if s is None:
            return {"snapshot": None}
        seq = align.current_seq(conn)
        text = wakepack.snapshot(conn, self.cfg, s["agent_id"])
        with db.tx(conn):
            conn.execute("insert or replace into seen values(?,?)", (s["id"], seq))
        return {"snapshot": text}

    def admin_approve(self, body: dict, via: str | None = None, user_said: str | None = None):
        conn = self.db()
        if str(body["id"]).startswith("share:"):  # a DM share request (T3), not an OpenCode permission
            return self.approve_share(body["id"], body["decision"], via, user_said)
        a = db.row(conn.execute("select * from approvals where id=?", (body["id"],)))
        if a is None:
            raise ToolError("unknown_approval", f"no approval {body['id']}")
        if a["state"] == "decided":
            raise ToolError("invalid_arguments", f"approval {a['id']} was already decided ({a['decision']})")
        agent = db.row(conn.execute("select vendor from agents where id=?", (a["agent_id"],))) if a["agent_id"] else None
        vendor = agent["vendor"] if agent else "opencode"
        drv = self.engine.drivers.get(vendor)
        try:
            if drv is None or not hasattr(drv, "approve"):
                raise ConnectionError(f"no {vendor} approval driver in this hub")
            drv.approve(a["vendor_session"], a["id"], body["decision"], a["agent_id"])
        except urllib.error.HTTPError as e:
            if e.code != 404:  # a real refusal from opencode: a JSON error, never a dropped connection
                raise ToolError("approval_failed", f"{vendor} answered HTTP {e.code} for approval {a['id']}")
            return self._expire_approval(conn, a)  # the request no longer exists on its side
        except (ApprovalGoneError, urllib.error.URLError, ConnectionError, TimeoutError):  # gone or already resolved
            return self._expire_approval(conn, a)
        except RuntimeError as e:
            raise ToolError("approval_failed", str(e))
        with db.tx(conn):
            cur = conn.execute("update approvals set state='decided', decision=?, decided_at=? where id=?"
                               " and state='pending'", (body["decision"], db.now(), a["id"]))
        if cur.rowcount == 0:
            return {"ok": True}
        who = f"the user via {via}" + (f' ("{user_said}")' if user_said else "") if via else "the user (terminal)"
        mail.notice(conn, mail.dm_id(a["agent_id"] or "unknown", config.HUMAN),
                    f"approval {a['id']} ({a['action']} {a['resources']}): {body['decision']}, decided by {who}")
        return {"ok": True}

    def _expire_approval(self, conn, a: dict) -> dict:
        """The assistant no longer has this request: close the card (decision 'expired') and say so in its DM."""
        with db.tx(conn):
            conn.execute("update approvals set state='decided', decision='expired', decided_at=? where id=?"
                         " and state='pending'", (db.now(), a["id"]))
        mail.notice(conn, mail.dm_id(a["agent_id"] or "unknown", config.HUMAN),
                    f"审批 {a['id']} 已过期（助手那边的请求已不存在）")
        return {"ok": True, "expired": True}

    def expire_stale_approvals(self) -> int:
        """Startup: opencode serve is this hub's child, so after a restart no earlier pending permission request
        can be answered any more. share: rows (DM share requests) and t3 rows (external T3 server outlives the hub)
        are left alone."""
        conn = self.db()
        rows = db.rows(conn.execute(
            "select * from approvals where state='pending' and id not like 'share:%'"
            " and coalesce(agent_id, '') not in (select id from agents where vendor='t3')"))
        for a in rows:
            self._expire_approval(conn, a)
        return len(rows)

    def approve_share(self, aid: str, decision: str, via: str | None = None, user_said: str | None = None):
        out = share.decide(self.db(), self.cfg, aid, decision)
        self.engine.kick()  # a delivered share may wake its target
        return {"ok": True, **out}

    def admin_run(self, body: dict):
        """Start an orchestration preset run (`xmuse run --preset plan-split-integrate`)."""
        return self.preset.start(body["task"], body["planner"], body["executors"], body.get("limits"),
                                 body.get("preset", preset.PRESET))

    def admin_runs(self, body: dict):
        return self.preset.status(body.get("id"))

    def admin_attach(self, body: dict):
        from . import compact as _compact_mod
        a = db.row(self.db().execute("select * from agents where id=?", (body["agent"],)))
        s = _compact_mod.session_for(self.db(), a["id"], body.get("thread"))
        return {"command": self.engine.drivers[a["vendor"]].attach_command(a, s and s["vendor_session"])}

    def admin_new_session(self, body: dict):
        """Retire a thread's session so its next wake starts fresh (the alignment snapshot bootstraps
        the new session). Without a bound row, legacy room-less hub sessions are retired instead so the
        next wake cannot claim them. Room-less TUI/desktop/relay rows are never touched."""
        agent, tname = body.get("agent"), body.get("thread")
        if not agent or not tname:
            raise ToolError("invalid_arguments", "new_session needs agent and thread")
        conn = self.db()
        with db.tx(conn):
            n = conn.execute("update sessions set state='retired', retired_at=? where agent_id=? and state='current'"
                             " and thread_id=?", (db.now(), agent, tname)).rowcount
            if n == 0:
                n = conn.execute("update sessions set state='retired', retired_at=? where agent_id=?"
                                 " and state='current' and thread_id is null and origin='hub'",
                                 (db.now(), agent)).rowcount
        return {"ok": True, "retired": n}

    def admin_oc_messages(self, body: dict):
        """`xmuse transcript` for an OpenCode agent: its session's messages from the hub-owned server (read-only)."""
        drv = self.engine.drivers.get("opencode")
        if drv is None:
            raise ToolError("invalid_arguments", "no opencode server in this hub")
        srv = drv.server_for(body["session"], body.get("agent"))
        sid, out, cursor = urllib.parse.quote(body["session"], safe=""), [], None
        for _ in range(100):  # pages of 200
            page = srv.api("GET", f"/api/session/{sid}/message?limit=200"
                                  + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""))
            out += page.get("data") or []
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor or not page.get("data"):
                break
        return {"messages": out}

    # ---- dsh relay: a polled (foreground) agent's bundle long-polls instead of the engine waking it ----
    def _polled_agent(self, agent: str) -> dict:
        a = db.row(self.db().execute("select * from agents where id=?", (agent,)))
        if a is None or not db.polled(a):
            raise ToolError("invalid_arguments", "relay is only for polled agents (xmuse agent add <id> --vendor dsh --desktop)")
        return a

    def check_session(self, agent: str, session: str | None, required: bool = False) -> None:
        """Identity enforcement for foreground agents: once /v1/relay/bind named the dsh session that acts as this
        agent, every tool call must carry that session id (header x-xmuse-session). With no binding, tool calls stay
        open (`xmuse tool --agent <id>` for a foreground session without the bundle); relay calls always need one."""
        a = db.row(self.db().execute("select * from agents where id=?", (agent,)))
        if a is None or not db.settings(a).get("foreground"):
            return
        bound = a["bound_session"]
        if bound is None and not required:
            return
        if bound is None:
            raise ToolError("not_bound_session", f"{agent} is not bound to a dsh session; run /xmuse bind {agent} in the "
                                                 f"session that should act as {agent}")
        if session != bound:
            raise ToolError("not_bound_session", f"this agent is bound to dsh session {bound}; run /xmuse bind in the "
                                                 f"session that should act as {agent}")

    def relay_bind(self, agent: str, body: dict, session: str | None = None):
        a = self._polled_agent(agent)
        sid = body.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise ToolError("invalid_arguments", "relay/bind needs session_id (string)")
        if session is not None and session != sid:
            raise ToolError("invalid_arguments", "session_id differs from the x-xmuse-session header")
        old = a["bound_session"]
        if old == sid:
            return {"bound": sid, "replaced": None}
        conn = self.db()
        with db.tx(conn):
            conn.execute("update agents set bound_session=? where id=?", (sid, agent))
        mail.notice(conn, mail.dm_id(agent, config.HUMAN),
                    f"{agent} is now bound to dsh session {sid}" + (f" (was {old}): only that session can act as {agent}"
                                                                     if old else ": only that session can act as " + agent))
        return {"bound": sid, "replaced": old}

    def relay_unbind(self, agent: str, body: dict, session: str | None = None):
        a = self._polled_agent(agent)
        old = a["bound_session"]
        if old is None:
            return {"unbound": None}
        self.check_session(agent, session, True)
        conn = self.db()
        with db.tx(conn):
            conn.execute("update agents set bound_session=null where id=?", (agent,))
        mail.notice(conn, mail.dm_id(agent, config.HUMAN), f"{agent} is no longer bound to dsh session {old}")
        return {"unbound": old}

    def relay_poll(self, agent: str, body: dict, session: str | None = None):
        self._polled_agent(agent)
        self.check_session(agent, session, True)
        cursor = int(body.get("cursor") or 0)
        deadline = time.monotonic() + max(0.0, min(float(body.get("wait_s") or 0), 25.0))
        while True:
            rs = db.rows(self.db().execute(
                "select d.id did, d.wake, m.* from deliveries d join messages m on m.id=d.message_id"
                " where d.recipient=? and d.id>? and d.state='queued' and d.wake=1 and d.acked_at is null"
                " order by d.id limit 20", (agent, cursor)))
            if rs or time.monotonic() >= deadline or self.stopping.is_set():
                break
            with self.relay_cv:
                self.relay_cv.wait(min(0.5, max(0.0, deadline - time.monotonic())))
        if not rs:
            return {"cursor": cursor, "items": [], "text": ""}
        return {"cursor": rs[-1]["did"], "text": wakepack.relayed(self.db(), rs, self.cfg),
                "items": [{"delivery_id": r["did"], "message_id": r["id"], "thread": r["thread_id"], "from": r["sender"],
                           "kind": r["kind"], "mentions": json.loads(r["mentions"]), "wake": bool(r["wake"]),
                           **({"via": r["via"]} if r["via"] else {})}
                          for r in rs]}

    def relay_delivered(self, agent: str, body: dict, session: str | None = None):
        self._polled_agent(agent)
        self.check_session(agent, session, True)
        ids, sid = body.get("delivery_ids"), body.get("session_id")
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids) or not isinstance(sid, str) or not sid:
            raise ToolError("invalid_arguments", "relay/delivered needs delivery_ids (integers) and session_id (string)")
        conn, t = self.db(), db.now()
        with db.tx(conn):
            n = sum(conn.execute("update deliveries set state='delivered', delivered_at=?, delivered_session=?,"
                                 " read_at=coalesce(read_at, ?), updated_at=? where id=? and recipient=?"
                                 " and state in ('queued', 'held', 'passive')", (t, sid, t, t, i, agent)).rowcount
                    for i in ids)
            cur = db.row(conn.execute("select * from sessions where agent_id=? and state='current'", (agent,)))
            if cur is None or cur["vendor_session"] != sid:  # the bundle's bound dsh session; the engine never runs it
                # room binding: only room-less rows are retired here; thread-bound hub sessions survive.
                conn.execute("update sessions set state='retired', retired_at=? where agent_id=? and state='current'"
                             " and thread_id is null", (t, agent))
                conn.execute("insert into sessions(agent_id, vendor_session, cwd, origin, created_at) values(?,?,?,?,?)",
                             (agent, sid, str(self.ws), "relay", t))
            conn.execute("update sessions set wakes=wakes+1 where agent_id=? and state='current'", (agent,))
        return {"delivered": n, "session": sid}

    def risk(self, caller: str, body: dict) -> dict:
        """POST /v1/risk: a member's PreToolUse gate (Claude member, agy) asks whether a shell command, or a file tool
        writing `paths`, needs the user. The workspace is the member's own directory, never one the request names;
        `cwd` (where the command runs) only places its relative paths."""
        root = str(self.ws)
        if caller != config.HUMAN:
            r = db.row(self.db().execute("select settings from agents where id=?", (caller,)))
            root = (r and db.settings(r).get("cwd")) or root
        cwd = body.get("cwd") if isinstance(body.get("cwd"), str) and body.get("cwd") else None
        if "paths" in body:
            paths = body["paths"]
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                raise ToolError("bad_request", "paths must be a list of strings")
            return {"why": risky_paths(paths, root)}
        if not isinstance(body.get("command"), str):
            raise ToolError("bad_request", "risk needs command (string) or paths (list)")
        return {"why": risky(body["command"], root, cwd)}

    HUMAN_ONLY = {"approve", "align", "resume"}  # admin actions that grant power: a person, not just the token

    def agent_pids(self) -> set[int]:
        conn = self.db()
        pids = {r[0] for r in conn.execute("select pid from turns where state='running' and pid is not null")}
        pids |= {r[0] for r in conn.execute("select pid from leases where pid is not null")}
        for srv in getattr(self.engine.drivers.get("opencode"), "servers", {}).values():  # one per instance (T12)
            if srv.proc is not None:
                pids.add(srv.proc.pid)
        return {int(p) for p in pids if str(p).isdigit()}

    def require_human(self, name: str, client_port: int | None) -> None:
        if not self.human_check or name not in self.HUMAN_ONLY:
            return
        why = peer.human_check(client_port or 0, self.api.port, self.agent_pids())
        if why:
            raise ToolError("human_only", f"{name} needs a person: {why}. Run `xmuse {name} ...` in your own "
                                          "terminal, or tell the desktop coordinator your decision so it relays it")

    # ---- sidebars (D2, contract XMUSE2-VIEW-API v0): own error format and HTTP statuses (api.SIDEBAR) -----------
    def view_version(self) -> int:
        conn = self.db()
        with self.view_lock:
            fp = rooms.fingerprint(conn)
            if fp != self.view_fp:
                self.view_fp, self.version = fp, self.version + 1
                rooms.save_version(conn, self.version)
            return self.version

    def _notify_relay(self) -> None:
        with self.relay_cv:
            self.relay_cv.notify_all()

    def wait_change(self, v: int, wait: float) -> int:
        """Long poll: requests notify relay_cv; engine-side changes (turns, statuses) are seen within 0.5 s."""
        deadline = time.monotonic() + wait
        while not self.stopping.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            with self.relay_cv:
                self.relay_cv.wait(min(0.5, left))
            nv = self.view_version()
            if nv != v:
                return nv
        return v

    def sidebar(self, method: str, path: str, query: dict, body: dict, auth: str | None,
                session: str | None, key: str | None = None) -> tuple[int, dict | None]:
        if not isinstance(body, dict):
            raise rooms.ApiError(400, "bad_request", "the body must be a JSON object")
        if path == "/v1/operator":
            p = rooms.principal(self.db(), self.key, self.admin, auth)
            if p is not None and p.kind == "member":
                raise rooms.ApiError(403, "member_forbidden", f"{path} is for sidebars, not for members")
            if not registry.check_key(key):
                raise rooms.ApiError(401, "bad_sidebar_key", "missing or wrong x-xmuse-sidebar key")
            return 200, self.issue_operator(body)
        if path in ("/v1/rooms", "/v1/join"):  # local sidebars: the sidebar key; an agent's member token never works
            p = rooms.principal(self.db(), self.key, self.admin, auth)
            if p is not None and p.kind == "member":
                raise rooms.ApiError(403, "member_forbidden", f"{path} is for sidebars, not for members")
            keyed = path == "/v1/rooms" or not str(body.get("code") or "").strip()
            if keyed and not registry.check_key(key):
                raise rooms.ApiError(401, "bad_sidebar_key", "missing or wrong x-xmuse-sidebar key")
            if path == "/v1/join":
                return 200, self.join_local(body) if keyed else self.join(body)
            return 200, self.create_room(body) if method == "POST" else self.list_rooms()
        if path in ("/v1/agents", "/v1/agents/scan", "/v1/agents/trial", "/v1/agents/model"):
            # machine-local assistant registry: the sidebar key only. A member token never works here.
            p = rooms.principal(self.db(), self.key, self.admin, auth)
            if p is not None and p.kind == "member":
                raise rooms.ApiError(403, "member_forbidden", f"{path} is for sidebars, not for members")
            if not registry.check_key(key):
                raise rooms.ApiError(401, "bad_sidebar_key", "missing or wrong x-xmuse-sidebar key")
            if path == "/v1/agents":
                return 200, {"agents": agents.entries()}
            if path == "/v1/agents/scan":
                return 200, {"agents": agents.scan(self.cfg)}
            if path == "/v1/agents/trial":
                return 200, self.agents_trial(body)
            if path == "/v1/agents/model":
                return 200, self.agents_model(body)
        conn = self.db()
        p = rooms.principal(conn, self.key, self.admin, auth)
        if p is None:
            raise rooms.ApiError(401, "unauthorized", "bad or missing token")
        if path == "/v1/compact_instructions":  # the operator token (task book §4); a member token never works
            if p.kind == "member":
                raise rooms.ApiError(403, "member_forbidden", f"{path} is for the operator, not for members")
            return 200, self.compact_instructions(query.get("member"))
        if p.kind == "member" and path != "/v1/rebind":
            self.check_bound(p.member, session)
        if path == "/v1/view":
            rooms.room_row(conn, self.ws)
            since, wait = int(query.get("since") or 0), min(max(float(query.get("wait", 25)), 0.0), 30.0)
            v = self.view_version()
            if since == v and wait:
                v = self.wait_change(v, wait)
            if since == v:
                return 204, None
            return 200, rooms.view(conn, self.cfg, self.ws, p, v, state=self.state)
        if path == "/v1/timeline":
            before = query.get("before")
            return 200, rooms.timeline(conn, p.reader, int(before) if before else None, int(query.get("limit") or 50),
                                       restrict=p.kind == "member")
        if path == "/v1/act":
            return 200, self.act(p, body)
        if p.kind != "member":
            raise rooms.ApiError(403, "member_only", f"{path} takes the member token")
        if path == "/v1/rebind":
            sid = body.get("session_id")
            if not isinstance(sid, str) or not sid:
                raise rooms.ApiError(400, "bad_request", "rebind needs session_id (string)")
            with db.tx(conn):
                conn.execute("update agents set bound_session=? where id=?", (sid, p.member))
            return 200, {"ok": True, "member_id": p.member}
        with db.tx(conn):  # /v1/leave: unbound; undelivered mail stays
            conn.execute("update agents set bound_session=null where id=?", (p.member,))
        rooms.notice(conn, f"{p.member} left its sidebar session (still a member; mail is kept)")
        return 200, {"ok": True}

    def check_bound(self, member: str, session: str | None) -> None:
        bound = self.db().execute("select bound_session from agents where id=?", (member,)).fetchone()[0]
        if bound and session != bound:
            raise rooms.ApiError(409, "not_bound_session", f"{member} is bound to another session; send its id in "
                                                           "x-xmuse-session, or /v1/rebind from the new session")

    def _via(self, p: rooms.Principal) -> str:
        if p.kind == "admin":
            return config.VIA_CLI
        if p.member is None:
            return f"{p.client} web" if p.client else "web"
        vendor = self.db().execute("select vendor from agents where id=?", (p.member,)).fetchone()[0]
        return f"{vendor} sidebar"

    def issue_operator(self, b: dict) -> dict:
        """POST /v1/operator (sidebar key): mint a standalone operator token (reader='human', no session takeover)."""
        client = b.get("client")
        if not rooms.valid_client(client):
            raise rooms.ApiError(400, "bad_request", "operator needs client (non-empty identifier, e.g. 't3')")
        return {"operator_token": rooms.operator_token(self.db(), self.key, None, client=client)}

    def _member(self, mid) -> dict:
        a = db.row(self.db().execute("select * from agents where id=? and removed=0", (mid,)))
        if a is None:
            raise rooms.ApiError(404, "unknown_member", f"no member {mid!r}")
        return a

    def act(self, p: rooms.Principal, body: dict) -> dict:
        name = body.get("act")
        if name not in rooms.ACTS:
            raise rooms.ApiError(400, "unknown_act", f"act must be one of: {', '.join(sorted(rooms.ACTS))}")
        if p.kind == "member" and name not in rooms.MEMBER_ACTS and not (
                name == "brief" and dispatch.host(self.db()) == p.member):
            # T8a2 H12: brief is the operator's, but the host may also (re)write it with its own token
            raise rooms.ApiError(403, "operator_only", f"{name} needs the operator token (the user, from a sidebar)")
        try:
            return getattr(self, "act_" + name)(p, body)
        except ToolError as e:
            raise rooms.ApiError(threads.STATUS.get(e.code) or (404 if e.code.startswith("unknown_") else 400),
                                 e.code, e.message)

    def act_invoke(self, p: rooms.Principal, b: dict) -> dict:
        # A separate act fails closed against an older hub. Keep the arguments out of the timeline.
        if p.kind != "operator" or p.client != "t3" or p.member is not None:
            raise rooms.ApiError(403, "operator_only", "requires T3 operator")
        a, text, to = b.get("invocation"), b.get("text"), b.get("to")
        if not isinstance(a, dict) or not isinstance(text, str) or not isinstance(to, str):
            raise rooms.ApiError(400, "bad_request", "invalid invocation")
        name, target = a.get("name"), a.get("agentId")
        prefix = {"skill": "$", "command": "/"}.get(a.get("kind")) if isinstance(a.get("kind"), str) else None
        if (not prefix or not isinstance(name, str) or not name or not isinstance(target, str)
                or text.split(maxsplit=1)[:1] != [prefix + name] or text != text.strip()
                or b.get("mentions") != [target] or b.get("reply_to") is not None
                or len(text) > self.cfg["body_limit"]):
            raise rooms.ApiError(400, "bad_request", "requires exactly one bound member and one action")
        binding = {k: a.get(k) for k in ("threadId", "agentId", "instanceId", "cwd", "xmuseThreadId", "sessionKey")}
        out = mail.send(self.db(), self.cfg, config.HUMAN, to, f"@{target} · {prefix}{name}",
                        mentions=[target], via=self._via(p), invocation={"binding": binding, "text": text,
                        "kind": a["kind"], "name": name, "agentId": target, "xmuseThreadId": to})
        self.engine.kick()
        return {"id": out["id"], "thread": out["thread_id"]}

    def act_say(self, p: rooms.Principal, b: dict) -> dict:
        to, text, mentions = b.get("to") or "#room", b.get("text"), b.get("mentions") or []  # no to: the room (§8.4)
        if not isinstance(to, str) or not isinstance(text, str) or not text.strip() or not isinstance(mentions, list):
            raise rooms.ApiError(400, "bad_request", "say needs to (string), text (string), mentions (list)")
        sender, via = (p.member, None) if p.kind == "member" else (config.HUMAN, self._via(p))
        if to.startswith("dm:"):  # a DM thread id: say it to the other side
            ends = to[3:].split("+")
            if sender not in ends or len(ends) != 2:
                raise rooms.ApiError(400, "bad_target", f"{to} is not a conversation of {sender}")
            to = ends[0] if ends[1] == sender else ends[1]
        if p.kind == "member" and len(text) > self.cfg["body_limit"]:
            raise ToolError("body_too_long", f"text is {len(text)} chars, the limit is {self.cfg['body_limit']}")
        out = mail.send(self.db(), self.cfg, sender, to, text, "message", mentions, via=via,
                          reply_to=b.get("reply_to"))
        self.curator.kick(out["thread_id"])
        self.auditor.kick()
        self.engine.kick()
        return {"id": out["id"], "thread": out["thread_id"], **({"routed_to": out["routed_to"]} if out.get("routed_to")
                                                                 else {})}

    def act_wake_host(self, p: rooms.Principal, b: dict) -> dict:
        n = dispatch.wake_host(self.db(), self.cfg)  # the host's held results go out now (§8.4)
        self.engine.kick()
        return {"ok": True, "released": n}

    def act_ack(self, p: rooms.Principal, b: dict) -> dict:
        ids = b.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise rooms.ApiError(400, "bad_request", "ack needs ids (list of message ids)")
        return {"ok": True, "acked": mail.ack(self.db(), p.reader, ids, None)}

    def act_approve(self, p: rooms.Principal, b: dict) -> dict:
        aid, decision = str(b.get("id") or ""), b.get("decision")
        if decision not in ("once", "always", "reject"):
            raise rooms.ApiError(400, "bad_request", "decision must be once, always or reject")
        if re.fullmatch(r"E\d+", aid):  # an alignment proposal (approvals[].kind alignment)
            self.admin_align({"op": "reject" if decision == "reject" else "confirm", "id": aid})
        elif aid.startswith("resume:"):  # a paused member (approvals[].kind resume)
            if decision != "reject":
                self.admin_resume({"agent": self._member(aid[7:])["id"]})
        elif aid.startswith("share:"):  # a member asks to share a user DM (approvals[].kind share)
            return self.approve_share(aid, decision)
        else:
            # admin_approve resolves the driver from the request owner, including in T3-only rooms.
            return {"ok": True, **{k: v for k, v in (self.admin_approve(
                {"id": aid, "decision": decision}, via=self._via(p)) or {}).items() if k == "expired"}}
        return {"ok": True}

    def act_invite(self, p: rooms.Principal, b: dict) -> dict:
        vendor, name = b.get("vendor"), b.get("name") or None
        if vendor not in rooms.VENDORS:
            raise rooms.ApiError(400, "bad_request", f"vendor must be one of: {', '.join(rooms.VENDORS)}")
        if name is not None and not rooms.valid_id(name):
            raise rooms.ApiError(400, "bad_request", "name: letters, digits and '-', not 'human' or 'hub'")
        conn = self.db()
        rooms.room_row(conn, self.ws)
        code, t = rooms.new_code(conn), db.now()
        exp = t + float(self.cfg.get("invite_ttl", 600))
        with db.tx(conn):
            conn.execute("insert into invites(code, vendor, role, description, name, created_by, created_at, expires_at)"
                         " values(?,?,?,?,?,?,?,?)", (code, vendor, str(b.get("role") or ""),
                                                      str(b.get("description") or ""), name, p.reader, t, exp))
        return {"code": code, "expires_at": exp, "command": f"/xmuse join {code}"}

    def act_remove(self, p: rooms.Principal, b: dict) -> dict:
        a, conn = self._member(b.get("member")), self.db()
        if rooms.room_row(conn, self.ws)["host"] == a["id"]:
            raise rooms.ApiError(409, "is_host", f"{a['id']} hosts the room: transfer_host first")
        with db.tx(conn):  # history stays; the token stops working and the member gets no more mail
            conn.execute("update agents set removed=1, paused=1, bound_session=null, token_digest=? where id=?",
                         ("removed:" + a["token_digest"], a["id"]))
            conn.execute("delete from operators where member_id=?", (a["id"],))
        self.engine.call(self.engine.stop, a["id"], None)
        unbound = self._unbind_t3(a)
        rooms.notice(conn, f"{a['id']} was removed from the room")
        if unbound:
            rooms.notice(conn, f"{a['id']}: T3 threads left bound to the member (unbind failed): "
                               f"{', '.join(unbound)}")
        return {"ok": True}

    def _unbind_t3(self, a: dict) -> list[str]:
        """A removed t3 member in "t3mcp" mode: its T3 threads stop being xmuse seats. Returns the ones that stayed."""
        drv = self.engine.drivers.get("t3")
        if a["vendor"] != "t3" or drv is None:
            return []
        try:
            return drv.headless.unbind_member(a["id"])
        except Exception as e:  # noqa: BLE001 - removing a member must not fail on T3 being down
            log.warning("t3 unbind for %s failed: %s", a["id"], e)
            return ["?"]

    def admin_remove(self, b: dict) -> dict:
        """CLI `xmuse agent remove <id>`: the room's remove act, for a member the sidebar cannot take out."""
        return self.act_remove(None, {"member": b.get("agent")})

    def admin_release(self, b: dict) -> dict:
        """CLI `xmuse agent release <id>`: free the member's session binding, so the next join takes it over."""
        a, conn = self._member(b.get("agent")), self.db()
        with db.tx(conn):
            conn.execute("update agents set bound_session=null where id=?", (a["id"],))
        return {"ok": True, "member": a["id"]}

    def act_pause(self, p: rooms.Principal, b: dict) -> dict:
        a = self._member(b.get("member"))
        with db.tx(self.db()) as c:
            c.execute("update agents set paused=1 where id=?", (a["id"],))
        return {"ok": True}

    def act_resume(self, p: rooms.Principal, b: dict) -> dict:
        return self.admin_resume({"agent": self._member(b.get("member"))["id"]})

    def act_permission(self, p: rooms.Principal, b: dict) -> dict:
        """The user picks a T3 member's permission level (null: back to the room's). It applies from the next turn; a
        running turn keeps the level it started with. Operator only: a member must not widen its own."""
        a, mode = self._member(b.get("member")), b.get("mode")
        if a["vendor"] != "t3":
            raise rooms.ApiError(400, "bad_request", f"{a['id']} is not a T3 member: its permissions are not set here")
        if "mode" not in b or (mode is not None and mode not in t3.RUNTIME_MODES):
            raise rooms.ApiError(400, "bad_request", f"mode must be null or one of: {', '.join(t3.RUNTIME_MODES)}")
        conn = self.db()
        with db.tx(conn):
            if mode is None:
                conn.execute("update agents set settings=json_remove(coalesce(settings, '{}'), '$.t3_runtime_mode')"
                             " where id=?", (a["id"],))
            else:
                conn.execute("update agents set settings=json_set(coalesce(settings, '{}'), '$.t3_runtime_mode', ?)"
                             " where id=?", (mode, a["id"]))
        mode, source = t3.runtime_mode(self.cfg, self._member(a["id"]))
        rooms.notice(conn, f"{a['id']} 的权限等级：{mode}" + ("（跟随房间）" if source == "room" else "") + "，下一回合生效")
        return {"ok": True, "mode": mode, "source": source}

    def act_transfer_host(self, p: rooms.Principal, b: dict) -> dict:
        a, conn = self._member(b.get("member")), self.db()
        rooms.room_row(conn, self.ws)
        with db.tx(conn):
            conn.execute("update room set host=?", (a["id"],))
        rooms.notice(conn, f"{a['id']} now hosts the room")
        self.reg_sync()
        return {"ok": True}

    def act_thread_new(self, p: rooms.Principal, b: dict) -> dict:
        return threads.act_new(self.db(), b)

    def act_thread_add(self, p: rooms.Principal, b: dict) -> dict:
        return threads.act_add(self.db(), b)

    def act_thread_remove(self, p: rooms.Principal, b: dict) -> dict:
        return threads.act_remove(self.db(), b)

    def act_align(self, p: rooms.Principal, b: dict) -> dict:
        if b.get("decision") not in ("confirm", "reject"):
            raise rooms.ApiError(400, "bad_request", "decision must be confirm or reject")
        self.admin_align({"op": b["decision"], "id": str(b.get("id") or "")})
        return {"ok": True}

    def act_share_mark(self, p: rooms.Principal, b: dict) -> dict:
        try:
            return share.mark(self.db(), b.get("message_id"), b.get("to") or None)
        except ToolError as e:
            if e.code == "not_shareable":
                raise rooms.ApiError(403, e.code, e.message)
            raise

    def act_brief(self, p: rooms.Principal, b: dict) -> dict:
        """T8a2 H12: the project brief as a global convention entry (operator, or the host itself).
        Replaces the previous brief; the panel writes it, newcomers read it in their entry pack."""
        text = b.get("text")
        if not isinstance(text, str) or not text.strip():
            raise rooms.ApiError(400, "bad_request", "brief needs text (string)")
        text = text.strip()
        statement = text if text.startswith("[brief]") else "[brief] " + text
        author = p.member or config.HUMAN  # the acting sidebar's member (admin: the user)
        conn = self.db()
        with db.tx(conn):
            old = conn.execute("select id from entries where kind='convention' and scope='global'"
                               " and status='active' and statement like '[brief]%' order by id desc limit 1").fetchone()
            eid = align.declare(conn, author, "#room", [], "convention", statement, "global",
                                old[0] if old else None)
        rooms.notice(conn, f"项目简介已更新 E{eid}")
        return {"entry": f"E{eid}"}

    def _text(self, b: dict, key: str) -> str | None:
        v = b.get(key)
        if v is not None and not isinstance(v, str):
            raise rooms.ApiError(400, "bad_request", f"{key} must be a string")
        return v

    def _model_ok(self, vendor: str, model: str) -> None:
        if vendor == "t3":
            inst, _, slug = (model or "").strip().partition("/")
            if not inst or not slug:
                raise rooms.ApiError(400, "bad_request", "model: a t3 member's model is <T3 provider instance>/<model>")
            return
        if not model.strip() or vendor in ("opencode", "dsh") and "/" not in model:  # both split it at "/"
            raise rooms.ApiError(400, "bad_request", "model: a non-empty name (opencode, dsh: <provider>/<model>)")

    def act_member_add(self, p: rooms.Principal, b: dict) -> dict:
        """Register a member the hub runs turns for: `xmuse agent add` without --desktop (the same add_agent)."""
        vendor, name = b.get("vendor"), self._text(b, "name") or None
        if vendor not in rooms.VENDORS:
            raise rooms.ApiError(400, "bad_vendor", f"vendor must be one of: {', '.join(rooms.VENDORS)}")
        role, desc, model = self._text(b, "role"), self._text(b, "description"), self._text(b, "model") or None
        if name is not None and not rooms.valid_id(name):
            raise rooms.ApiError(400, "bad_request", "name: letters, digits and '-', not 'human' or 'hub'")
        if model:
            self._model_ok(vendor, model)
        else:
            model = agents.default_model(vendor)  # T8a2 H11: the registry's model, else the config default
        conn = self.db()
        mid = name or rooms.free_id(conn, vendor)
        if conn.execute("select 1 from agents where id=?", (mid,)).fetchone():
            raise rooms.ApiError(409, "member_exists", f"{mid} is already a member; pick another name")
        from .init import add_agent
        try:
            add_agent(self.state, mid, vendor, model, role or "", None, desc or "")
        except SystemExit as e:
            raise rooms.ApiError(400, "cannot_add", str(e))
        self.ensure_driver(vendor)
        self._member_joined(conn, mid, vendor, model)
        self.engine.kick()
        return {"member_id": mid}

    def _member_joined(self, conn, mid: str, vendor: str, model: str | None) -> None:
        """T8a2 H12: one join event in #room (no repeats) plus a wake delivery for the host, which can
        hand work out at once. A desktop host is never woken by the hub itself; it keeps the delivery."""
        text = f"{mid} 已加入（{vendor} · {model or '?'}）"
        if conn.execute("select 1 from messages where thread_id='#room' and kind='notice' and body=?",
                        (text,)).fetchone():
            return
        rooms.notice(conn, text)
        host = dispatch.host(conn)
        if host and host != mid:
            mid_ = conn.execute("select id from messages where thread_id='#room' and kind='notice' and body=?"
                                " order by id desc limit 1", (text,)).fetchone()[0]
            # The notice itself leaves a passive row for desktop members: upgrade it, don't duplicate it.
            conn.execute("insert into deliveries(message_id, recipient, wake, state, updated_at)"
                         " values(?,?,1,'queued',?) on conflict(message_id, recipient) do update set wake=1,"
                         " state='queued', updated_at=excluded.updated_at", (mid_, host, db.now()))

    def agents_trial(self, b: dict) -> dict:
        """POST /v1/agents/trial (sidebar key): one minimal round with the default (or given) model."""
        from .tools import ToolError
        vendor, model = b.get("vendor"), b.get("model") or None
        if model is not None and not isinstance(model, str):
            raise rooms.ApiError(400, "bad_request", "model must be a string")
        try:
            if vendor == "dsh":
                return self._trial_dsh(model)
            return agents.trial(vendor, model)
        except ToolError as e:
            raise rooms.ApiError(threads.STATUS.get(e.code) or 400, e.code, e.message)

    def _trial_dsh(self, model: str | None) -> dict:
        """A dsh trial through the adapter's minimal no-tools round (precheck). No bare dsh one-shot exists."""
        import tempfile
        from .tools import ToolError
        by = {e["vendor"]: e for e in agents.entries()}
        if not (by.get("dsh") or {}).get("path"):
            raise ToolError("not_installed", "dsh is not installed")
        try:
            self.ensure_driver("dsh")
            precheck = getattr(self.engine.drivers.get("dsh"), "precheck", None)
            if precheck is None:
                return agents.trial("dsh", model, dsh_run=None)
            ws = tempfile.mkdtemp(prefix="xmuse-trial-")
            try:
                err = precheck({"id": "trial-dsh", "model": model or agents.default_model("dsh"),
                                "settings": {}}, Path(ws))
            finally:
                shutil.rmtree(ws, ignore_errors=True)
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001 - a trial records instead of failing the request
            err = f"{type(e).__name__}: {e}"
        return agents.trial("dsh", model, dsh_run=lambda _a, _w: err)

    def agents_model(self, b: dict) -> dict:
        """POST /v1/agents/model (sidebar key): an explicit default model (trial re-verifies it)."""
        vendor, model = b.get("vendor"), b.get("model")
        if vendor not in rooms.VENDORS:
            raise rooms.ApiError(400, "bad_vendor", f"vendor must be one of: {', '.join(rooms.VENDORS)}")
        if not isinstance(model, str) or not model.strip():
            raise rooms.ApiError(400, "bad_request", "model must be a non-empty name")
        self._model_ok(vendor, model)
        return agents.set_model(vendor, model)

    CLAUDE_ALIASES = ("sonnet", "haiku", "opus")  # what `claude --model` takes besides full ids

    def act_models(self, p: rooms.Principal, b: dict) -> dict:
        """The models a member can be switched to (operator only, read-only), for the panel's picker: OpenCode's own
        catalog when its server answers; for every vendor the member's model, the vendor default and the models
        this room has run it on; Claude's aliases. `free` says another name may be typed in (member_edit checks it).
        A switch takes effect at the member's next turn: every adapter reads the model when it starts one."""
        a, conn = self._member(b.get("member")), self.db()
        vendor, opts, note = a["vendor"], [], ""

        def add(value, label=None):
            if isinstance(value, str) and value.strip() and all(o["value"] != value for o in opts):
                opts.append({"value": value, "label": label or value})

        add(a["model"])
        add(agents.default_model(vendor))
        add(config.MODELS.get(vendor))
        if vendor == "claude":
            for m in self.CLAUDE_ALIASES:
                add(m)
        if vendor == "opencode":
            drv = self.engine.drivers.get("opencode")
            try:
                catalog = drv.prompt_for(a["id"]).server.api("GET", "/api/model")["data"] if drv else []
                for m in sorted(catalog, key=lambda m: (str(m.get("providerID")), str(m.get("id")))):
                    if m.get("providerID") and m.get("id"):
                        add(f"{m['providerID']}/{m['id']}", f"{m['providerID']}/{m.get('name') or m['id']}")
            except Exception:  # noqa: BLE001 - the picker still offers what is known
                note = "OpenCode 的模型目录暂时读不到，只列出已知的模型"
        # used in this room: usage records the provider's model id; opencode/dsh keep provider/model, which usage
        # does not carry, so only the vendors that take a bare id get these
        if vendor in ("claude", "agy"):
            for (m,) in conn.execute("select distinct model from usage where vendor=? and model<>'' order by model",
                                     (vendor,)):
                add(m)
        return {"member": a["id"], "vendor": vendor, "current": a["model"], "options": opts, "free": True,
                "format": "<provider>/<model>" if vendor in ("opencode", "dsh") else "", "note": note}

    def act_member_edit(self, p: rooms.Principal, b: dict) -> dict:
        a, conn = self._member(b.get("member")), self.db()
        new = {k: self._text(b, k) for k in ("role", "description", "model")}
        if all(v is None for v in new.values()):
            raise rooms.ApiError(400, "bad_request", "member_edit needs role, description or model")
        if new["model"] is not None:
            self._model_ok(a["vendor"], new["model"])
        with db.tx(conn):
            for k, v in new.items():
                if v is not None:
                    conn.execute(f"update agents set {k}=? where id=?", (v, a["id"]))
            if new["model"] is not None:
                fam = config.family(a["vendor"], new["model"])
                conn.execute("update agents set family=? where id=?", (fam, a["id"]))
        short = lambda s: s if len(s) <= 80 else s[:79] + "…"  # noqa: E731
        changes = ", ".join(f"{k} = {short(v)}" for k, v in new.items() if v is not None)
        rooms.notice(conn, f"{a['id']} was edited: {changes}")
        return {"ok": True}

    def act_promote(self, p: rooms.Principal, b: dict) -> dict:
        """T8a H10: turn a bus message into a decision entry (operator only)."""
        mid = b.get("message_id")
        if isinstance(mid, bool) or not isinstance(mid, int):
            raise rooms.ApiError(400, "bad_request", "promote needs message_id (integer)")
        scope = b.get("scope") or "global"
        if not isinstance(scope, str):
            raise rooms.ApiError(400, "bad_request", "scope must be a string")
        conn = self.db()
        m = db.row(conn.execute("select * from messages where id=?", (mid,)))
        if m is None:
            raise rooms.ApiError(404, "unknown_message", f"no message {mid}")
        with db.tx(conn):
            eid = align.declare(conn, m["sender"], m["thread_id"], mid, "decision", m["body"],
                                scope, via=config.HUMAN)  # promoted by the user
        rooms.notice(conn, f"#{mid} 已设为决定 E{eid}")
        return {"entry": f"E{eid}"}

    def act_read(self, p: rooms.Principal, b: dict) -> dict:
        """T8a H6: move the user's read cursor for a thread forward (operator only)."""
        thread = b.get("thread")
        if not isinstance(thread, str) or not thread:
            raise rooms.ApiError(400, "bad_request", "read needs thread (string)")
        upto = b.get("upto")
        if upto is not None and (isinstance(upto, bool) or not isinstance(upto, int)):
            raise rooms.ApiError(400, "bad_request", "upto must be a message id")
        conn = self.db()
        if upto is None:
            upto = conn.execute("select coalesce(max(id), 0) from messages where thread_id=?",
                               (thread,)).fetchone()[0]
        with db.tx(conn):
            conn.execute("insert into human_reads values(?, ?) on conflict(thread_id) do update"
                         " set last_read_id=max(last_read_id, excluded.last_read_id)", (thread, upto))
            cur = conn.execute("select last_read_id from human_reads where thread_id=?", (thread,)).fetchone()[0]
        return {"ok": True, "thread": thread, "last_read_id": cur}

    def list_rooms(self) -> dict:
        """GET /v1/rooms (sidebar key): this hub's room and who is in it, for the sidebar's room list."""
        conn = self.db()
        r = db.row(conn.execute("select * from room"))
        return {"room": r and {k: r[k] for k in ("id", "name", "dir", "host", "created_at")},
                "members": [{k: m[k] for k in ("id", "vendor", "role", "online")}
                            for m in rooms.members(conn, self.cfg)]}

    def join_local(self, b: dict) -> dict:
        """POST /v1/join without a code (sidebar key checked): a sidebar on this machine joins by directory or room
        id. A named member that exists with the same vendor is taken over by this session, even when another session
        holds it (the sidebar key proves the user); a removed member or another vendor's id: 409."""
        conn, vendor, sid = self.db(), b.get("vendor"), b.get("session_id")
        d, rid, name = b.get("dir"), b.get("room_id"), self._text(b, "name") or None
        role, desc = self._text(b, "role") or "", self._text(b, "description") or ""
        if vendor not in rooms.VENDORS or not isinstance(sid, str) or not sid:
            raise rooms.ApiError(400, "bad_request", "join needs dir or room_id, vendor and session_id")
        if d is None and rid is None:
            raise rooms.ApiError(400, "bad_request", "join needs dir or room_id")
        if d is not None and not isinstance(d, str):
            raise rooms.ApiError(400, "bad_request", "dir must be a string")
        if d is not None and not rooms.same_dir(d, self.ws):
            raise rooms.ApiError(400, "wrong_dir", f"this hub serves {self.ws}, not {d}")
        if rid is not None and rid != rooms.room_id(self.ws):
            raise rooms.ApiError(404, "unknown_room", f"this hub serves room {rooms.room_id(self.ws)}, not {rid!r}")
        if name is not None and not rooms.valid_id(name):
            raise rooms.ApiError(400, "bad_request", "name: letters, digits and '-', not 'human' or 'hub'")
        desktops = db.rows(conn.execute("select settings from agents where removed=0"))
        has_desktop = any(db.settings(a).get("desktop") for a in desktops)
        if not has_desktop and not conn.execute("select 1 from room").fetchone():
            raise rooms.ApiError(404, "no_room", "this hub has no room yet: open it with POST /v1/rooms")
        with self.join_lock:  # name checks and the insert in add_member must not interleave with another join
            rooms.room_row(conn, self.ws)
            mid = name or rooms.free_id(conn, vendor)
            prev = db.row(conn.execute("select bound_session, removed from agents where id=?", (mid,)))
            was_bound_here = bool(prev) and not prev["removed"] and prev["bound_session"] == sid
            self.add_member(mid, vendor, role, desc, sid, takeover=True)  # the sidebar key is the user's own word
            log.info("join member=%s vendor=%s sid=%s was_bound_here=%s", mid, vendor, sid, was_bound_here)
            if role:
                with db.tx(conn):
                    conn.execute("update agents set role=? where id=?", (role, mid))
        if not was_bound_here:  # a sidebar re-joining as the member it already is posts nothing new
            rooms.notice(conn, f"{mid} joined the room ({vendor}{', ' + role if role else ''})"
                               + (f": {desc}" if desc else ""))
        r = rooms.room_row(conn, self.ws)
        return {"member_id": mid, "member_token": self._token_of(mid),
                "operator_token": rooms.operator_token(conn, self.key, mid),
                "room": {k: r[k] for k in ("id", "name", "dir", "host", "created_at")}}

    # rooms and invitations: no token (the caller has none yet)
    def create_room(self, b: dict) -> dict:
        conn = self.db()
        if conn.execute("select 1 from room").fetchone():
            raise rooms.ApiError(409, "room_exists", "this hub already has a room: join it with an invitation code")
        vendor, sid, d = b.get("vendor"), b.get("session_id"), b.get("dir")
        if vendor not in rooms.VENDORS or not isinstance(sid, str) or not sid or not isinstance(d, str):
            raise rooms.ApiError(400, "bad_request", "rooms needs dir, vendor (claude|opencode|dsh|agy) and session_id")
        if not rooms.same_dir(d, self.ws):
            raise rooms.ApiError(400, "wrong_dir", f"this hub serves {self.ws}, not {d}")
        mid = b.get("member_id") or vendor
        if not rooms.valid_id(mid):
            raise rooms.ApiError(400, "bad_request", "member_id: letters, digits and '-', not 'human' or 'hub'")
        self.add_member(mid, vendor, "coordinator", b.get("description"), sid)
        with db.tx(conn):
            conn.execute("insert into room(id, name, dir, host, created_at) values(?,?,?,?,?)",
                         (rooms.room_id(self.ws), str(b.get("name") or self.ws.name), str(self.ws), mid, db.now()))
        rooms.notice(conn, f"{mid} opened the room ({vendor} sidebar)")
        self.reg_sync()
        r = rooms.room_row(conn, self.ws)
        brief_missing = conn.execute("select 1 from entries where kind='convention' and scope='global'"
                                     " and status='active' and statement like '[brief]%'").fetchone() is None
        return {"room": {k: r[k] for k in ("id", "name", "dir", "host", "created_at")}, "member_id": mid,
                "member_token": self._token_of(mid), "operator_token": rooms.operator_token(conn, self.key, mid),
                "brief_missing": brief_missing}

    def join(self, b: dict) -> dict:
        conn, code, vendor, sid = self.db(), str(b.get("code") or "").strip().upper(), b.get("vendor"), b.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise rooms.ApiError(400, "bad_request", "join needs code, vendor and session_id")
        inv = db.row(conn.execute("select * from invites where code=?", (code,)))
        if inv is None:
            raise rooms.ApiError(404, "unknown_code", "no such invitation code")
        if inv["used_at"]:
            raise rooms.ApiError(409, "code_used", "this invitation code was already used")
        if inv["expires_at"] < db.now():
            raise rooms.ApiError(410, "code_expired", "this invitation code has expired: ask for a new one")
        if vendor != inv["vendor"]:
            raise rooms.ApiError(403, "vendor_mismatch", f"this code is for a {inv['vendor']} member, not {vendor}")
        mid = inv["name"] or rooms.free_id(conn, vendor)
        with db.tx(conn):  # claim the code first: two sidebars racing on one code get one member
            if not conn.execute("update invites set used_at=?, used_by=? where code=? and used_at is null",
                                (db.now(), mid, code)).rowcount:
                raise rooms.ApiError(409, "code_used", "this invitation code was already used")
        try:
            self.add_member(mid, vendor, inv["role"], inv["description"], sid)
        except rooms.ApiError:
            with db.tx(conn):  # nothing was joined: the code stays usable
                conn.execute("update invites set used_at=null, used_by=null where code=?", (code,))
            raise
        desc = f": {inv['description']}" if inv["description"] else ""
        rooms.notice(conn, f"{mid} joined the room ({vendor}{', ' + inv['role'] if inv['role'] else ''}){desc}")
        r = rooms.room_row(conn, self.ws)
        return {"member_id": mid, "member_token": self._token_of(mid),
                "operator_token": rooms.operator_token(conn, self.key, mid),
                "room": {k: r[k] for k in ("id", "name", "dir", "host", "created_at")}}

    def add_member(self, mid: str, vendor: str, role: str, description, session: str, takeover: bool = False) -> None:
        """A sidebar's member. An existing member of the same vendor no session holds is taken over (e.g. one
        `xmuse agent add` registered); otherwise a new one: Claude and dsh live in the user's own session (the hub
        never runs them), OpenCode runs on a hub-owned server its TUI attaches to. `takeover` (a keyed sidebar join):
        a member bound to another session moves to this one; the other session's member token is refused from then on."""
        conn = self.db()
        old = db.row(conn.execute("select * from agents where id=?", (mid,)))
        bound_elsewhere = old is not None and old["bound_session"] not in (None, "", session)
        if old and (old["vendor"] != vendor or old["removed"] or (bound_elsewhere and not takeover)):  # same session re-joins
            raise rooms.ApiError(409, "member_exists", f"{mid} is already a member; pick another name")
        if old is None:
            from .init import add_agent
            settings = {"desktop": True} if vendor == "claude" else {"foreground": True} if vendor == "dsh" else {}
            try:
                add_agent(self.state, mid, vendor, role=role or "", settings=settings, description=description or "")
            except SystemExit as e:
                if vendor != "claude" or "already has a claude agent" not in str(e):
                    raise rooms.ApiError(400, "cannot_add", str(e))
                self._add_plain(mid, vendor, role, settings, description)  # the mod's tools; .mcp.json is another's
            self.ensure_driver(vendor)
        with db.tx(conn):
            conn.execute("update agents set bound_session=?, description=coalesce(?, description) where id=?",
                         (session, description or None, mid))

    def _add_plain(self, mid, vendor, role, settings, description) -> None:
        from .init import _token
        tok = _token(self.state, mid)
        m = config.MODELS[vendor]
        with db.tx(self.db()) as c:
            c.execute("insert into agents(id, vendor, model, family, role, settings, token_digest, created_at,"
                      " description) values(?,?,?,?,?,?,?,?,?)", (mid, vendor, m, config.family(vendor, m), role or "",
                                                                   json.dumps(settings), digest(tok), db.now(),
                                                                   description or ""))

    def ensure_driver(self, vendor: str) -> None:
        """A vendor first seen through a sidebar: its driver starts now (on the engine thread)."""
        if vendor in self.engine.drivers:
            return
        def add():
            if vendor == "opencode":
                self.engine.drivers[vendor] = OpenCodeDriver(self.engine, {})
            elif vendor == "dsh":
                self.engine.drivers[vendor] = DshDriver(self.engine, self.state, self.cfg)
            elif vendor == "agy":
                self.engine.drivers[vendor] = AgyDriver(self.engine, self.state, self.cfg)
            elif vendor == "t3":
                self.engine.drivers[vendor] = T3Driver(self.engine, self.state, self.cfg)
        self.engine.call(add)

    def _token_of(self, mid: str) -> str:
        return (self.state / "tokens" / mid).read_text(encoding="utf-8").strip()

    # ---- process -----------------------------------------------------------------------
    def reg_sync(self) -> None:
        """This hub's entry in the machine registry (section 8.1); a registry we cannot write never stops the hub."""
        try:
            r = db.row(self.db().execute("select * from room"))
            registry.register({"room_id": rooms.room_id(self.ws), "name": r["name"] if r else self.ws.name,
                               "dir": str(self.ws), "url": f"http://127.0.0.1:{self.api.port}",
                               "host": r["host"] if r else None, "pid": os.getpid(), "started_at": self.started_at})
            registry.write_install()
        except (OSError, ValueError):
            log.warning("cannot write the hub registry in %s", registry.directory(), exc_info=True)

    def start(self) -> None:
        self.api = api.Server(api.build(self))
        self.loop = threading.Thread(target=self.engine.run_forever, args=(self.stopping,), daemon=True)
        self.loop.start()
        threading.Thread(target=preset.loop, args=(self.preset, self.stopping, self.cfg.get("preset_tick", 2.0)),
                         daemon=True).start()
        (self.state / "hub.json").write_text(json.dumps({"port": self.api.port, "pid": os.getpid(),
                                                         "shell_policy": self.engine.shell_policy}), encoding="utf-8")
        try:
            registry.ensure_key()
        except OSError:
            log.warning("cannot create the sidebar key in %s", registry.directory(), exc_info=True)
        self.reg_sync()
        self.engine.kick()
        self.otel = otel.Exporter(self.state, self.cfg)  # disabled by default: start() is a no-op, hub unchanged
        self.otel.start()
        self.engine.otel_kick = self.otel.kick if self.otel.oc["enabled"] else None

    def shutdown(self) -> None:
        try:  # first: sidebars stop finding a hub that is going away (hub.json goes last: `hub stop` waits for it)
            registry.unregister(rooms.room_id(self.ws))
        except OSError:
            log.warning("cannot update the hub registry", exc_info=True)
        self.stopping.set()
        self.engine.q.put(("stop",))
        self.loop.join(10)
        self.curator.stop()
        self.auditor.stop()
        if getattr(self, "otel", None) is not None:
            self.otel.stop()
        self.api.shutdown()
        for d in self.engine.drivers.values():
            d.close()
        self._drop_hub_json()
        self.db.close()
        self.close_lock()  # last: a new hub may take over only once hub.json is gone

    def _drop_hub_json(self) -> None:
        """Remove hub.json only while it still names this process: one another hub wrote is not ours to delete."""
        path = self.state / "hub.json"
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("pid") != os.getpid():
                log.warning("hub.json names another hub; leaving it")
                return
        except FileNotFoundError:
            return
        except (OSError, ValueError, AttributeError):
            pass  # unreadable or not ours to parse: it describes no live hub, remove it as before
        path.unlink(missing_ok=True)

    def serve(self) -> None:
        errors = self.precheck()
        if errors:
            for d in self.engine.drivers.values():
                d.close()
            self.close_lock()
            raise SystemExit("precheck failed:\n" + "\n".join(errors))
        self.start()
        done = self.done
        signal.signal(signal.SIGTERM, lambda *_: done.set())
        signal.signal(signal.SIGINT, lambda *_: done.set())
        if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break, and what a console close turns into
            signal.signal(signal.SIGBREAK, lambda *_: done.set())
        while not done.wait(1.0):  # a timed wait: on Windows a blocked wait never returns to run signal handlers
            pass
        self.shutdown()

    def admin_shutdown(self, body: dict):
        """`xmuse hub stop` on Windows, which has no SIGTERM: the reply goes out, then serve() shuts down."""
        self.done.set()
        return {"ok": True}
