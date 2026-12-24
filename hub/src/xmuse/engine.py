"""Delivery engine (design §4.4): admission, completion, caps, cancel. Event-driven on one thread.

Admission is the only switch point: an agent with queued wake deliveries, no running turn,
no human input in flight, and a writable session gets ALL its queued messages merged into one
turn through its vendor driver. Every other thread only enqueues events.
"""
import json
import logging
import queue
import threading
import time
from pathlib import Path

from . import align, db, dispatch, mail, memoryos, milestone, overlap, stall, wakepack
from . import compact
from .adapters.base import TurnEnd, TurnSpec
from .adapters.opencode import auto_decision, names_runner
from .config import HUB, HUMAN, refresh as refresh_config
from .tools import ToolError

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, state: Path, cfg: dict, dbf, drivers: dict, workspace: Path):
        self.state, self.cfg, self.db, self.drivers, self.ws = state, cfg, dbf, drivers, workspace
        self.q: queue.Queue = queue.Queue()
        self.adapters = {}  # turn id -> adapter that runs it
        self.shell_policy = "auto"  # Hub sets it from its own environment (XMUSE_SHELL_POLICY), never from config
        self.progress_state = cfg["_progress"] = {}  # H4: turn_id -> {tools, last_tool, text, ...}; memory only
        self.turn_activity = cfg["_turn_activity"] = {}  # memory-only public execution progress per turn (max 20)
        self.otel_kick = None  # Hub sets this to the OTel exporter's kick when export is enabled; else None
        self.on_progress = None  # Hub sets this to wake long-poll view waiters on progress ticks
        self._progress_lock = threading.Lock()
        self._progress_tick = 0.0
        self._overlap_pre = {}  # turn id -> (snapshot entries, head): taken before adapter.start
        self._pending_passive: dict[int, list[int]] = {}  # turn id -> passive delivery ids committed only on turn success
        self._turn_meta: dict[int, dict] = {}  # turn id -> {member, thread, started_at}
        self._recover()

    # ---- events from other threads -------------------------------------------------
    def kick(self) -> None:
        self.q.put(("kick",))

    def turn_ended(self, end: TurnEnd) -> None:
        self.q.put(("end", end))

    def approval(self, agent_id, session: str, request: dict, ancestors=(), human: bool = False) -> None:
        self.q.put(("approval", agent_id, session, request, ancestors, human))

    def approval_resolved(self, request_id: str, decision: str | None = None) -> None:
        self.q.put(("approval_resolved", request_id, decision))

    def progress(self, turn_id: int, update: dict) -> None:
        """Live turn progress from an adapter thread (H4). Memory only; the DB fingerprint moves at most once a
        second so long-polling sidebars refresh without a storm."""
        now = db.now()
        ticked = False
        with self._progress_lock:
            meta = self._turn_meta.get(turn_id)
            if meta is None:
                row = self.db().execute(
                    "select t.agent_id, c.thread_id, t.started_at from turns t"
                    " left join chains c on c.id=t.chain_id where t.id=?",
                    (turn_id,),
                ).fetchone()
                if row and row[0] and row[1]:
                    meta = {"member": row[0], "thread": row[1], "started_at": row[2] or now}
                    self._turn_meta[turn_id] = meta
            e = self.progress_state.setdefault(
                turn_id, {"tools": 0, "last_tool": None, "text": "", "phase": None, "items": [],
                          "thread": meta["thread"] if meta else None}
            )
            if meta and not e.get("thread"):
                e["thread"] = meta["thread"]
            if "tools" in update:
                e["tools"] = update["tools"]
            if "last_tool" in update:
                e["last_tool"] = update["last_tool"]
            if "phase" in update:
                e["phase"] = update["phase"]
            if "items" in update and isinstance(update["items"], list):
                e["items"] = [dict(it) for it in update["items"][-12:] if isinstance(it, dict)]
            if "text" in update and isinstance(update["text"], str):
                e["text"] = update["text"][-400:]  # the latest part: the panel draws it as the member's live draft
            e["updated_at"] = now
            if meta:
                self.turn_activity[turn_id] = {
                    "turn": turn_id,
                    "member": meta["member"],
                    "thread": meta["thread"],
                    "status": "running",
                    "phase": e.get("phase"),
                    "tools": int(e.get("tools") or 0),
                    "last_tool": e.get("last_tool"),
                    "items": [dict(it) for it in (e.get("items") or [])],
                    "started_at": meta["started_at"],
                    "ended_at": None,
                    "updated_at": now,
                }
                self._prune_turn_activity()
            if now - self._progress_tick >= 1.0:
                self._progress_tick = now
                ticked = True
                conn = self.db()
                conn.execute("insert into meta(key, value) values('progress_tick', '1')"
                             " on conflict(key) do update set value=cast(value as integer)+1")
        if ticked and self.on_progress is not None:
            self.on_progress()

    def _prune_turn_activity(self) -> None:
        if len(self.turn_activity) <= 20:
            return
        completed = sorted(k for k, v in self.turn_activity.items() if v.get("status") != "running")
        for k in completed[: max(0, len(self.turn_activity) - 20)]:
            self.turn_activity.pop(k, None)

    def compacted(self, vendor_session: str) -> None:
        """The vendor compacted this session: its next wake gets a full alignment snapshot."""
        self.q.put(("compacted", vendor_session))

    def notice(self, agent_id: str, text: str) -> None:
        """A hub notice for the user in the member's private chat (from an adapter thread)."""
        mail.notice(self.db(), mail.dm_id(agent_id, HUMAN), text)

    def _on_compacted(self, vendor_session: str) -> None:
        conn = self.db()
        for r in conn.execute("select id from sessions where vendor_session=?", (vendor_session,)).fetchall():
            align.reset_watermark(conn, r[0])

    def call(self, fn, *args, timeout: float = 60):
        """Run fn on the engine thread (state changes stay single-threaded) and return its result."""
        box: queue.Queue = queue.Queue(maxsize=1)
        self.q.put(("call", fn, args, box))
        out = box.get(timeout=timeout)
        if isinstance(out, Exception):
            raise out
        return out

    def _on_call(self, fn, args, box) -> None:
        try:
            box.put(fn(*args))
        except Exception as e:
            box.put(e)

    def run_forever(self, stop: threading.Event) -> None:
        last_sweep = time.time()
        while not stop.is_set():
            try:
                ev = self.q.get(timeout=1)
                if ev[0] == "stop":  # sentinel from Hub.shutdown: do not sit out the get timeout
                    break
                getattr(self, "_on_" + ev[0])(*ev[1:])
            except queue.Empty:
                pass
            if time.time() - last_sweep >= self.cfg["sweep_interval"]:
                last_sweep = time.time()
                self.sweep()

    def drain(self, timeout: float = 5) -> None:
        """Process queued events on the caller's thread (tests)."""
        end = time.time() + timeout
        while time.time() < end:
            try:
                ev = self.q.get(timeout=0.05)
            except queue.Empty:
                return
            getattr(self, "_on_" + ev[0])(*ev[1:])

    # ---- admission -----------------------------------------------------------------
    def _on_kick(self) -> None:
        refresh_config(self.state, self.cfg)  # hourly caps stay tunable while running
        conn = self.db()
        self._say_notes(conn)
        dispatch.tick(conn, self.cfg)  # the host's batches that are due (timeouts included: sweeps kick too)
        for agent in db.rows(conn.execute("select * from agents where paused=0 and coalesce(paused_until, 0)<=? order by id",
                                          (db.now(),))):
            if mail.running_turn(conn, agent["id"]) is None:
                self._admit(conn, agent)
        self._compact_tick(conn)
        if self.otel_kick is not None:  # OTel export rides the same wakeups (plus its own interval); kick only
            self.otel_kick()

    def _say_notes(self, conn) -> None:
        """Say new dependency notes into the turns that run now (milestone.py), the way a person adds a sentence to an
        agent at work. Nothing waits for the answer: a note that does not get through, or that a vendor cannot take, is
        settled like one the member did not act on, by a delivery when its turn ends."""
        if not self.cfg.get("interject", True):
            return
        by_turn: dict[int, list[dict]] = {}
        for n in milestone.unsaid(conn):
            by_turn.setdefault(n["turn_id"], []).append(n)
        for tid, notes in by_turn.items():
            say = getattr(self.adapters.get(tid), "interject", None)
            if say is None:
                continue
            conn.executemany("update milestone_notes set sent_at=? where id=?", [(db.now(), n["id"]) for n in notes])
            threading.Thread(target=self._say, args=(say, tid, notes), daemon=True).start()

    def _say(self, say, tid: int, notes: list[dict]) -> None:
        text = "[xmuse] " + "\n".join(n["text"] for n in notes) + "\nYour current task goes on."
        try:
            error = say(tid, notes[0]["id"], text)
        except Exception as e:  # noqa: BLE001 - the turn end settles it
            error = str(e) or type(e).__name__
        if error:
            log.info("note %s not said into turn %s: %s", notes[0]["id"], tid, error)
            self.db().executemany("update milestone_notes set error=? where id=?", [(error, n["id"]) for n in notes])

    def _compact_tick(self, conn) -> None:
        """T8c H3 auto-compact: idle sessions past the threshold get one background compaction each.
        Marks reset once the context drops back under, so a re-exceed triggers again. No new polling:
        this runs on the existing kick path (sends, turn ends, sweeps)."""
        compact.auto_reset(conn, self.cfg)
        drv = self.drivers.get("opencode")
        if drv is None:
            return
        for s in compact.auto_due(conn, self.cfg):
            with db.tx(conn):
                conn.execute("update sessions set auto_compacted=1 where id=?", (s["id"],))
            compact.launch(self.db, drv, s["agent_id"], s["id"], s["vendor_session"],
                                     compact.instructions(conn, self.cfg, s["agent_id"]))

    def _admit(self, conn, agent: dict) -> None:
        if db.polled(agent):
            return  # desktop / foreground sessions live on the Windows side: never woken in the background, only polled
        with db.tx(conn):  # no wake for mail already handled (audit B2-3): acked, or read (xmuse_inbox mid-turn) and
            # answered in its thread afterwards. Read but unanswered mail still wakes: a missed wake breaks the chain.
            conn.execute(
                "update deliveries set state='done', updated_at=? where recipient=? and wake=1 and state='queued'"
                " and not exists (select 1 from milestone_waits w where w.message_id=deliveries.message_id)"
                " and not exists (select 1 from milestone_notes n where n.message_id=deliveries.message_id)"
                " and (acked_at is not null or (read_at is not null and exists (select 1 from messages m0 join"
                " messages r on r.thread_id=m0.thread_id where m0.id=deliveries.message_id and r.sender=?"
                " and r.created_at>=deliveries.read_at)))", (db.now(), agent["id"], agent["id"]))
        pending = db.rows(conn.execute(
            "select d.id did, m.*, i.payload invocation, c.state cstate, c.wakes cwakes, c.max_wakes, c.tokens ctokens, c.max_tokens"
            " from deliveries d join messages m on m.id=d.message_id join chains c on c.id=m.chain_id"
            " left join t3_invocations i on i.message_id=m.id"
            " where d.recipient=? and d.wake=1 and d.state='queued' order by m.id", (agent["id"],)))
        if not pending:
            return
        for cid in {p["chain_id"] for p in pending}:
            hop = max(p["depth"] for p in pending if p["chain_id"] == cid) + 1
            tname = next(p["thread_id"] for p in pending if p["chain_id"] == cid)
            while (why := self._over(conn, cid, agent["id"], hop)) and self._cap_chain(conn, cid, tname, why,
                                                                                         agent["id"]):
                pass  # renewed: check the other limits too
        pending = [p for p in pending if conn.execute(
            "select state from chains where id=?", (p["chain_id"],)).fetchone()[0] == "open"]
        if not pending or self._agent_capped(conn, agent):
            return
        driver = self.drivers[agent["vendor"]]
        # room binding: one turn serves one thread (the earliest pending one); each (agent, thread)
        # pair resumes its own vendor session, so opening a thread pulls that thread's session.
        # A released host batch is answered in one thread (dispatch.batch_thread), so it still wakes once.
        route = dispatch.batch_thread(conn, agent["id"], pending)
        rooms = {}
        for p in pending:
            rooms.setdefault(route.get(p["id"], p["thread_id"]), []).append(p)
        tname = min(rooms, key=lambda t: rooms[t][0]["id"])
        mine = rooms[tname]
        # Native commands must start at byte zero, never batched with a wake pack.
        boundary = next((i for i, m in enumerate(mine) if m["invocation"]), len(mine))
        mine = mine[:boundary or 1]
        action = json.loads(mine[0]["invocation"]) if not boundary else None
        session = db.row(conn.execute(
            "select * from sessions where agent_id=? and state='current' and thread_id=?", (agent["id"], tname)))
        claimed = False
        if session is None:
            # pre-binding sessions are room-less: the first thread that wakes claims hub-owned ones.
            # TUI/desktop/relay rows stay room-less (v1: that side carries no thread context).
            session = db.row(conn.execute(
                "select * from sessions where agent_id=? and state='current' and thread_id is null"
                " and origin='hub' order by id desc limit 1", (agent["id"],)))
            claimed = session is not None
        pres = None
        if session is None:
            # a live TUI holding one of this agent's room-less sessions keeps today's behavior (push
            # into it, or queue while the human uses it). Only claude reports holder='tui'; anywhere
            # else no room-less session means this thread gets a fresh one of its own.
            for cand in db.rows(conn.execute(
                    "select * from sessions where agent_id=? and state='current' and thread_id is null"
                    " order by id desc", (agent["id"],))):
                pc = driver.presence(agent, cand["vendor_session"])
                if pc.holder == "tui":
                    session, pres = cand, pc
                    break
        if pres is None:
            pres = driver.presence(agent, session and session["vendor_session"])
        if pres.human_turn:
            return  # human input in flight: wait for its turn end
        if pres.holder == "tui":
            if not pres.push:
                return  # the human's TUI holds the session and cannot take pushes: queue
            adapter, fresh = driver.push, False
        else:
            adapter = driver.headless
            fresh = session is None  # never rotated automatically (design §4.1 principle 9)
        if action and (fresh or agent["vendor"] != "t3" or session["native_id"] != action["nativeId"]
                       or session["vendor_session"] != action["binding"]["threadId"]
                       or tname != action["xmuseThreadId"] or action["binding"] not in mail.t3_sessions(conn, self.ws)):
            conn.execute("update deliveries set state='failed', updated_at=? where id=?", (db.now(), mine[0]["did"]))
            mail.notice(conn, tname, "T3 action canceled: member session changed")
            return
        with db.tx(conn):
            # Pause is a safety switch and other threads set it (preset.pause, resume/pause admin): decide it in the
            # same transaction that creates the turn, not from the agent list read at the start of this kick.
            if conn.execute("select 1 from agents where id=? and paused=0 and coalesce(paused_until, 0)<=?",
                            (agent["id"], db.now())).fetchone() is None:
                return  # the messages stay queued; resume kicks the engine
            chain = mine[-1]["chain_id"]
            tid = conn.execute("insert into turns(agent_id, session_id, adapter, chain_id, fresh, state, started_at)"
                               " values(?,?,?,?,?,?,?)", (agent["id"], None if fresh else session["id"], adapter.name,
                                                          chain, int(fresh), "running", db.now())).lastrowid
            if claimed:
                conn.execute("update sessions set thread_id=? where id=? and state='current' and thread_id is null",
                             (tname, session["id"]))
            conn.executemany("update deliveries set state='admitted', turn_id=?, read_at=?, updated_at=? where id=?",
                             [(tid, db.now(), db.now(), p["did"]) for p in mine])
            for c in {p["chain_id"] for p in mine}:
                conn.execute("update chains set wakes=wakes+1 where id=?", (c,))
        with self._progress_lock:
            self._turn_meta[tid] = {"member": agent["id"], "thread": tname, "started_at": db.now()}
        # settings.cwd: an agent working in its own git worktree (plan-split-integrate executors, T13)
        cwd = db.workdir(agent, self.ws)
        if self.cfg.get("file_overlap_notice", True):
            try:
                self._overlap_pre[tid] = overlap.snapshot(cwd)  # (entries, head, too_many)
            except Exception:
                log.exception("overlap snapshot failed for turn %s", tid)
        pack = None
        if not action:  # no passive reads, watermark or alignment changes for a native invocation
            with memoryos.cause("turn", tid):  # MemoryOS calls while building the wake pack are for this turn
                pack = wakepack.render(conn, self.cfg, agent, mine, None if fresh else session["id"], str(cwd))
            if pack.passive_read_ids:
                # Commit passive read_at only after the turn succeeds so startup/delivery failures preserve them for retry.
                self._pending_passive[tid] = list(pack.passive_read_ids)
            with db.tx(conn):
                conn.execute("update turns set align_tokens=?, align_mode=?, view_entries=? where id=?",
                             (pack.tokens, pack.mode, pack.view_entries, tid))
                if not fresh:
                    conn.execute("insert or replace into seen values(?,?)", (session["id"], pack.seq))
        spec = TurnSpec(tid, agent, None if fresh else session["vendor_session"], action["text"] if action else pack.text,
                        cwd, self.state / "runs" / f"turn-{tid}.jsonl", tname, action)
        self.adapters[tid] = adapter
        try:
            info = adapter.start(spec)
        except Exception as e:
            self._on_end(TurnEnd(tid, "failed", spec.session, error=f"start failed: {e}"))
            return
        with db.tx(conn):
            sid = None if not fresh else conn.execute(
                "insert into sessions(agent_id, vendor_session, cwd, origin, thread_id, created_at)"
                " values(?,?,?,?,?,?)",
                (agent["id"], info.get("handle"), info.get("cwd", str(cwd)), "hub", tname, db.now())).lastrowid
            conn.execute("update turns set pid=?, handle=?, session_id=coalesce(session_id, ?) where id=?",
                         (info.get("pid"), info.get("handle"), sid, tid))
            if sid and pack:
                conn.execute("insert or replace into seen values(?,?)", (sid, pack.seq))

    def _over(self, conn, chain_id: int, agent_id: str, hop: int) -> str | None:
        """Which chain limit waking `agent_id` at `hop` would pass. Control plane first (serial depth, revisits), then
        the fuses (wakes, tokens). A revisit is a turn the agent ran on the chain; turns that were handed back
        unhandled (quota, requeue) or failed are not counted."""
        c = db.row(conn.execute("select * from chains where id=?", (chain_id,)))
        if c["max_depth"] is not None and hop > c["max_depth"]:
            return "max_chain_depth"
        runs = conn.execute("select count(distinct d.turn_id) from deliveries d join messages m on m.id=d.message_id"
                            " where m.chain_id=? and d.recipient=? and d.state='done'", (chain_id, agent_id)).fetchone()[0]
        if c["max_revisits"] is not None and runs >= c["max_revisits"]:
            return "max_chain_revisits"
        return ("max_chain_wakes" if c["wakes"] >= c["max_wakes"] else
                "max_chain_tokens" if c["tokens"] >= c["max_tokens"] else None)

    def _path(self, conn, chain_id: int) -> str:
        """The agents of a chain's turns, in order: how it unfolded (a loop shows as A->B->A->B). The sender's turn is
        usually still running when its message is capped: admitted counts here."""
        return "->".join(r[0] for r in conn.execute(
            "select t.agent_id from turns t where t.id in (select d.turn_id from deliveries d join messages m on"
            " m.id=d.message_id where m.chain_id=? and d.state in ('done', 'admitted')) order by t.id", (chain_id,)))

    def _cap_chain(self, conn, chain_id: int, thread_id: str, why: str, next_agent: str | None = None) -> bool:
        """Cap the chain (hold its queued deliveries, notify), or renew it under the host policy: True when renewed."""
        path = self._path(conn, chain_id) + (f"->{next_agent}" if next_agent else "")
        c = db.row(conn.execute("select renewals from chains where id=?", (chain_id,)))
        allowed = self.cfg.get("chain_host_renewals", 0)
        if why in ("max_chain_depth", "max_chain_revisits") and c["renewals"] < allowed:
            # host renewal policy: the control-plane limits extend by one more set, a bounded number of times; the
            # wake and token fuses never do. The host sees the notice; the user decides after the last renewal.
            with db.tx(conn):
                conn.execute("update chains set renewals=renewals+1, max_depth=max_depth+?, max_revisits=max_revisits+?"
                             " where id=?", (self.cfg["max_chain_depth"], self.cfg["max_chain_revisits"], chain_id))
            mail.notice(conn, thread_id, f"chain {chain_id} renewed by the host policy ({c['renewals'] + 1}/{allowed})"
                                         f" after {why}; path {path}", chain_id)
            return True
        with db.tx(conn):
            conn.execute("update chains set state='capped', note=? where id=?", (why, chain_id))
            conn.execute("update deliveries set state='held', updated_at=? where state='queued' and message_id in"
                         " (select id from messages where chain_id=?)", (db.now(), chain_id))
        mail.notice(conn, thread_id, f"chain {chain_id} capped ({why}); path {path}; its pending messages are held. "
                                     "Send a new message to continue.", chain_id)
        return False

    def _agent_capped(self, conn, agent: dict) -> bool:
        since = db.now() - 3600
        turns = conn.execute("select count(*) from turns where agent_id=? and started_at>?",
                             (agent["id"], since)).fetchone()[0]
        tokens = conn.execute("select coalesce(sum(input+cache_read+cache_write+output), 0) from usage"
                              " where agent_id=? and created_at>?", (agent["id"], since)).fetchone()[0]
        why = ("agent_hourly_turns" if turns >= self.cfg["agent_hourly_turns"] else
               "agent_hourly_tokens" if tokens >= self.cfg["agent_hourly_tokens"] else None)
        if why:
            with db.tx(conn):
                conn.execute("update agents set paused=1 where id=?", (agent["id"],))
            mail.notice(conn, mail.dm_id(agent["id"], HUMAN), f"{agent['id']} paused ({why}). "
                                                              f"`xmuse resume --agent {agent['id']}` to continue.")
        return bool(why)

    # ---- completion ----------------------------------------------------------------
    def _on_end(self, end: TurnEnd) -> None:
        conn = self.db()
        turn = db.row(conn.execute("select * from turns where id=?", (end.turn_id,)))
        if turn is None or turn["state"] != "running":
            return
        agent = db.row(conn.execute("select * from agents where id=?", (turn["agent_id"],)))
        u = end.usage
        dstate = {"succeeded": "done", "failed": "failed", "interrupted": "canceled"}[end.status]
        passive_ids = self._pending_passive.pop(turn["id"], [])
        with db.tx(conn):
            conn.execute("update turns set state=?, ended_at=?, error=? where id=?",
                         (end.status, db.now(), "; ".join(x for x in (end.error, end.note) if x) or None, turn["id"]))
            if end.status == "succeeded" and not end.retry_at and not end.requeue and passive_ids:
                conn.execute(
                    f"update deliveries set read_at=? where id in ({','.join('?' * len(passive_ids))})"
                    " and read_at is null",
                    (db.now(), *passive_ids),
                )
            if end.retry_at or end.requeue:  # the messages were not handled: put them back
                conn.execute("update chains set wakes=max(wakes-1, 0) where id in (select m.chain_id from deliveries"
                             " d join messages m on m.id=d.message_id where d.turn_id=? and d.state='admitted')",
                             (turn["id"],))
                conn.execute("update deliveries set state='queued', turn_id=null, read_at=null, updated_at=?"
                             " where turn_id=? and state='admitted'", (db.now(), turn["id"]))
                if end.retry_at:
                    conn.execute("update agents set paused_until=? where id=?", (end.retry_at, agent["id"]))
                if end.requeue == "hold":
                    conn.execute("update agents set paused=1 where id=?", (agent["id"],))
                if end.requeue == "fresh" and turn["session_id"]:
                    conn.execute("update sessions set state='retired', retired_at=? where id=?",
                                 (db.now(), turn["session_id"]))
            if end.status != "succeeded":
                conn.execute("update deliveries set state=?, read_at=null, updated_at=?"
                             " where turn_id=? and state='admitted'", (dstate, db.now(), turn["id"]))
            else:
                conn.execute("update deliveries set state=?, updated_at=? where turn_id=? and state='admitted'",
                             (dstate, db.now(), turn["id"]))
            milestone.settle(conn, turn["id"], wake=end.status != "interrupted")
            conn.execute("insert or replace into usage values(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (turn["id"], agent["id"], agent["vendor"], u.model or agent["model"], u.mode, u.input,
                          u.cache_read, u.cache_write, u.output, u.context, u.calls, db.now()))
            if turn["session_id"]:
                srow = conn.execute("select vendor_session, context_tokens, native_id from sessions where id=?",
                                    (turn["session_id"],)).fetchone()
                if srow is not None:
                    vs, prev, native = srow
                    if end.status != "succeeded" and vs is None and not end.session:
                        # A fresh turn failed before establishing any vendor session: retire the empty row so the
                        # next retry stays fresh and includes earlier context.
                        conn.execute("update sessions set state='retired', retired_at=? where id=?",
                                     (db.now(), turn["session_id"]))
                        conn.execute("delete from seen where session_id=?", (turn["session_id"],))
                    else:
                        # Store the last known provider id atomically with its watermark. Missing metadata is not a change.
                        replaced = native is not None and end.native_id is not None and native != end.native_id
                        conn.execute("update sessions set vendor_session=coalesce(?, vendor_session), context_tokens=?,"
                                     " native_id=coalesce(?, native_id), total_tokens=total_tokens+?, wakes=wakes+1 where id=?",
                                     (end.session, u.context, end.native_id, u.total, turn["session_id"]))
                        # the pack may not have been read: re-send the snapshot next time. A context that fell sharply
                        # means the vendor compacted (the signal every vendor shares, and dsh's only one)
                        if replaced or end.status != "succeeded" or 0 < u.context < prev * self.cfg["compact_drop_ratio"]:
                            conn.execute("delete from seen where session_id=?", (turn["session_id"],))
            if turn["chain_id"]:
                conn.execute("update chains set tokens=tokens+? where id=?", (u.total, turn["chain_id"]))
        self.adapters.pop(turn["id"], None)
        with self._progress_lock:
            self.progress_state.pop(turn["id"], None)
            self._turn_meta.pop(turn["id"], None)
            act = self.turn_activity.get(turn["id"])
            if act is not None:
                items = act.get("items") or []
                if items:
                    settled = "completed" if end.status == "succeeded" else end.status
                    act["items"] = [
                        {**it, "status": settled} if it.get("status") == "in_progress" else dict(it)
                        for it in items
                    ]
                    act["status"] = end.status
                    act["ended_at"] = db.now()
                    act["updated_at"] = act["ended_at"]
                    self._prune_turn_activity()
                else:
                    self.turn_activity.pop(turn["id"], None)
        pre = self._overlap_pre.pop(end.turn_id, None)
        if pre is not None and self.cfg.get("file_overlap_notice", True):
            overlap.record_turn_end(self.db(), self.cfg, turn["agent_id"], end.turn_id,
                                    db.workdir(agent, self.ws), pre, turn["started_at"], db.now())
        stall.on_turn_end(conn, self.cfg, turn, end)
        thread = turn["chain_id"] and conn.execute("select thread_id from chains where id=?",
                                                   (turn["chain_id"],)).fetchone()[0]
        if turn["session_id"] and u.context >= self.cfg["session_notice_tokens"] and conn.execute(
                "update sessions set notified=1 where id=? and notified=0", (turn["session_id"],)).rowcount:
            mail.notice(conn, thread or mail.dm_id(agent["id"], HUMAN),
                        f"{agent['id']} session holds about {u.context // 1000}k tokens; one wake now costs about "
                        f"{u.context // 1000}k. A new session would start from the maintained alignment view "
                        "(handover pack ready) if you want one.", turn["chain_id"])
        if end.requeue == "hold":
            mail.notice(conn, mail.dm_id(agent["id"], HUMAN), f"{agent['id']} paused: {end.error}. Its messages are"
                                                              f" requeued; `xmuse resume --agent {agent['id']}` to retry.")
        elif end.requeue:
            pass  # retried in a fresh session right away
        elif end.retry_at:
            until = time.strftime("%H:%M", time.localtime(end.retry_at))
            mail.notice(conn, mail.dm_id(agent["id"], HUMAN), f"{agent['id']} hit its vendor usage limit; its messages"
                                                              f" are requeued and it resumes at {until}.")
        elif thread and end.status == "succeeded" and not end.note and conn.execute(
                "select 1 from messages where turn_id=?", (turn["id"],)).fetchone() is None:
            reply = (end.reply or "").strip()
            if reply:
                limit = self.cfg["body_limit"]
                body = reply if len(reply) <= limit else reply[:limit] + "\n…（正文过长，已截断）"
                to = thread
                if thread.startswith("dm:"):  # back to the same DM: address its other side, not the thread id
                    to = next((x for x in thread[3:].split("+") if x != agent["id"]), HUMAN)
                mid = None
                if to != HUB:  # a DM with the hub (a stall notice) has nobody on the other side to answer
                    try:
                        mid = mail.send(conn, self.cfg, agent["id"], to, body, via="auto_reply")["id"]
                    except ToolError as e:  # e.g. the DM's other side left the room: never kill the engine
                        log.warning("auto-reply of turn %s to %s refused: %s", turn["id"], to, e)
                if mid is None:  # keep the answer in view where it was given
                    mail.notice(conn, thread, f"{agent['id']} answered in text, not with xmuse_send:\n{body}",
                                turn["chain_id"])
                else:
                    with db.tx(conn):
                        conn.execute(
                            "update deliveries set wake=0,"
                            " state=case when state='queued' then 'passive' else state end,"
                            " updated_at=? where message_id=?",
                            (db.now(), mid),
                        )
            else:
                mail.notice(conn, thread, f"turn {turn['id']} of {agent['id']} ended without xmuse_send or xmuse_done;"
                                          " its reply, if any, reached no one", turn["chain_id"])
        elif thread and (end.status == "failed" or end.note):
            mail.notice(conn, thread, f"turn {turn['id']} of {agent['id']} {end.status}"
                                      f"{': ' + end.error if end.status == 'failed' else ''}"
                                      f"{' [' + end.note + ']' if end.note else ''}", turn["chain_id"])
        warn_at = {"chat": self.cfg["chat_warn_tokens"],
                   "code": self.cfg["code_warn_tokens"]}.get(u.mode)
        if end.status == "succeeded" and warn_at and u.total > warn_at:
            log.warning("%s wake over %s tokens: turn %s of %s used %s (input %s + cache_read %s"
                        " + cache_write %s + output %s)",
                        u.mode, warn_at, turn["id"], agent["id"], u.total,
                        u.input, u.cache_read, u.cache_write, u.output)
        self._on_kick()

    def _approval_source(self, conn, agent_id: str, session: str, req: dict,
                         ancestors=()) -> tuple[int | None, str | None, int | None]:
        turn_id = req.get("turn_id")
        if isinstance(turn_id, bool) or not isinstance(turn_id, int):
            turn_id = None
        if turn_id is None and req.get("current_run", True):
            rt = mail.running_turn(conn, agent_id)
            if rt is not None:
                sessions = {s for s in (session, *ancestors) if s}
                rt_vs = rt.get("handle")
                if not rt_vs and rt.get("session_id"):
                    r = conn.execute("select vendor_session from sessions where id=?", (rt["session_id"],)).fetchone()
                    rt_vs = r[0] if r else None
                if not sessions or rt_vs in sessions:
                    turn_id = rt["id"]
        if turn_id is None:
            return None, None, None
        src = conn.execute(
            "select m.id, m.thread_id from deliveries d join messages m on m.id=d.message_id"
            " where d.turn_id=? and d.recipient=? order by m.id desc limit 1",
            (turn_id, agent_id),
        ).fetchone()
        if src is not None:
            return turn_id, src[1], src[0]
        return turn_id, None, None

    def _on_approval(self, agent_id, session: str, req: dict, ancestors=(), human: bool = False) -> None:
        conn = self.db()
        if agent_id is None and human:
            # No running turn owns it and the user is driving the session (or an ancestor) themselves: they answer in
            # their own UI. Even a member's stored session is left alone: recording it could auto-approve the
            # user's own request or show it twice.
            log.info("ignoring permission %s from human-driven session %s", req.get("id"), session)
            return
        if agent_id is None:
            agent_id = (conn.execute("select agent_id from sessions where vendor_session=?", (session,)).fetchone()
                        or [None])[0]
        if agent_id is None and ancestors:
            # A child of a known-but-idle session (no turn running): the nearest registered ancestor owns it.
            found = {r[0]: r[1] for r in conn.execute(
                f"select vendor_session, agent_id from sessions where vendor_session in ({','.join('?' for _ in ancestors)})",
                tuple(ancestors))}
            for anc in ancestors:
                if anc in found:
                    agent_id = found[anc]
                    break
        row = db.row(conn.execute("select * from agents where id=?", (agent_id,))) if agent_id else None
        if row is None:
            # Nobody owns this session (a subsession whose parent is gone, or an unknown one): reject it so the
            # request does not hang until it times out. No approvals row (agent_id is NOT NULL) and no notice:
            # there is nobody who could act on one.
            try:
                self.drivers["opencode"].approve(session, req["id"], "reject", None)
            except Exception:  # noqa: BLE001 - its server is gone; the log line below still records it
                log.exception("rejecting orphan permission %s (session %s) failed", req.get("id"), session)
            log.warning("rejected permission %s from unknown session %s (no owning member)",
                        req.get("id"), session)
            return
        drv = self.drivers.get(row["vendor"])
        auto = auto_decision(req.get("action"), req.get("resources"), self.shell_policy,
                             str(db.workdir(row, self.ws))) \
            if row["vendor"] == "opencode" and drv is not None else None
        turn_id, thread_id, message_id = self._approval_source(conn, agent_id, session, req, ancestors)
        has_group = bool(thread_id) and message_id is not None
        with db.tx(conn):
            had_pending_in_group = (
                has_group and conn.execute(
                    "select 1 from approvals where state='pending' and id not like 'share:%'"
                    " and agent_id=? and thread_id=? and message_id=? and id!=? limit 1",
                    (agent_id, thread_id, message_id, req["id"]),
                ).fetchone() is not None
            )
            cur = conn.execute("insert or ignore into approvals(id, agent_id, vendor_session, action, resources,"
                               " created_at, turn_id, thread_id, message_id) values(?,?,?,?,?,?,?,?,?)",
                               (req["id"], agent_id, session, req.get("action"),
                                json.dumps(req.get("resources")), db.now(), turn_id, thread_id, message_id))
            inserted = cur.rowcount > 0
            if not inserted:
                log.warning("approval %s already registered; keeping the existing row", req["id"])
        if self.shell_policy == "open-experiment" and req.get("action") == "shell" and \
                any(isinstance(c, str) and names_runner(c) for c in req.get("resources") or []):
            log.warning("open-experiment: %s runs a build/test runner (approved, flagged): %s", agent_id,
                        req.get("resources"))
        if auto and hasattr(drv, "approve"):  # not one of the consequential commands (env prefix stripped): no need to bother the human
            try:
                drv.approve(session, req["id"], auto, agent_id)
                with db.tx(conn):
                    conn.execute("update approvals set state='decided', decision=?, decided_at=? where id=?",
                                 (auto, db.now(), req["id"]))
                log.info("auto-%s %s for %s: %s", "approved" if auto == "once" else "rejected", req.get("action"),
                         agent_id, req.get("resources"))
                return
            except Exception:
                log.exception("auto-approve failed; asking the human")
        if not inserted:
            return
        if has_group and had_pending_in_group and not mail._desktop_agents(conn):
            # Same (member, thread, triggering message) group already has pending approvals:
            # Web cards update live. Desktop relays need each request ID and prompt in their inbox.
            return
        via_t3 = " (or approve directly in the T3 client)" if row["vendor"] == "t3" else ""
        mail.notice(conn, mail.dm_id(agent_id or "unknown", HUMAN),
                    f"{agent_id} asks permission: {req.get('action')} {req.get('resources')} — the user decides: "
                    f"`xmuse approve {req['id']} once|always|reject` in their own terminal, or the desktop "
                    f"coordinator asks the user and relays the answer with xmuse_approve{via_t3}")

    def _on_approval_resolved(self, request_id: str, decision: str | None = None) -> None:
        conn = self.db()
        a = db.row(conn.execute("select * from approvals where id=? and state='pending'", (request_id,)))
        if a is None:
            return
        with db.tx(conn):
            conn.execute("update approvals set state='decided', decision=?, decided_at=? where id=? and state='pending'",
                         (decision or "external", db.now(), request_id))
            remaining = []
            if a.get("thread_id") and a.get("message_id") is not None:
                remaining = [r[0] for r in conn.execute(
                    "select id from approvals where state='pending' and id not like 'share:%'"
                    " and agent_id=? and thread_id=? and message_id=? order by created_at, id",
                    (a["agent_id"], a["thread_id"], a["message_id"]),
                ).fetchall()]
        extra = f" (still pending for this task: {', '.join(remaining)})" if remaining else ""
        mail.notice(conn, mail.dm_id(a["agent_id"] or "unknown", HUMAN),
                    f"approval {a['id']} ({a['action']} {a['resources']}): {decision or 'resolved'} in vendor UI{extra}")

    # ---- cancel, sweep, recovery ---------------------------------------------------
    def stop(self, agent: str | None = None, thread: str | None = None) -> dict:
        conn = self.db()
        where, args = "1=1", []
        if agent:
            where, args = "d.recipient=?", [agent]
        if thread:
            where, args = where + " and m.thread_id=?", args + [thread]
        with db.tx(conn):
            n = conn.execute(f"update deliveries set state='canceled', updated_at=? where id in (select d.id from"
                             f" deliveries d join messages m on m.id=d.message_id where d.state in ('queued','held','blocked')"
                             f" and {where})", (db.now(), *args)).rowcount
            if not agent:
                conn.execute("update chains set state='stopped', note='stopped by human' where state != 'stopped'"
                             + (" and thread_id=?" if thread else ""), ([thread] if thread else []))
        running = db.rows(conn.execute(
            "select t.* from turns t left join chains c on c.id=t.chain_id where t.state='running'"
            + (" and t.agent_id=?" if agent else "") + (" and c.thread_id=?" if thread else ""),
            [x for x in (agent, thread) if x]))
        for t in running:
            self.adapters[t["id"]].interrupt(t["id"]) if t["id"] in self.adapters else \
                self._on_end(TurnEnd(t["id"], "interrupted", None, error="no live adapter"))
        return {"canceled_deliveries": n, "interrupted_turns": [t["id"] for t in running]}

    def interrupt_turns(self, turn_ids: list[int]) -> list[int]:
        """Interrupt these turns if still running (a retracted message was in them); returns the ones that were."""
        conn = self.db()
        out = []
        for tid in turn_ids:
            if not conn.execute("select 1 from turns where id=? and state='running'", (tid,)).fetchone():
                continue
            self.adapters[tid].interrupt(tid) if tid in self.adapters else \
                self._on_end(TurnEnd(tid, "interrupted", None, error="no live adapter"))
            out.append(tid)
        return out

    def sweep(self) -> None:
        conn = self.db()
        old = db.rows(conn.execute("select * from turns where state='running' and started_at<?",
                                   (db.now() - self.cfg["turn_timeout"],)))
        for t in old:
            if t["id"] in self.adapters:
                self.adapters[t["id"]].interrupt(t["id"])
        self._on_kick()

    def _recover(self) -> None:
        """Requeue normal wakes. A native action may have run already, so never replay it implicitly."""
        conn = self.db()
        self._recovered_turns: list[tuple[dict, str | None]] = []
        interrupted = []
        with db.tx(conn):
            for t in db.rows(conn.execute("select * from turns where state='running'")):
                vs = None
                if t.get("session_id"):
                    r = conn.execute("select vendor_session from sessions where id=?", (t["session_id"],)).fetchone()
                    vs = r[0] if r else None
                self._recovered_turns.append((t, vs))
                conn.execute("update turns set state='failed', ended_at=?, error='hub restarted' where id=?",
                             (db.now(), t["id"]))
                action = conn.execute(
                    "select m.thread_id from deliveries d join t3_invocations i on i.message_id=d.message_id"
                    " join messages m on m.id=i.message_id where d.turn_id=? and d.state='admitted'", (t["id"],)
                ).fetchone()
                if action:
                    conn.execute("update deliveries set state='failed', updated_at=? where turn_id=? and state='admitted'",
                                 (db.now(), t["id"]))
                    interrupted.append((action[0], t["agent_id"]))
                else:
                    conn.execute("update deliveries set state='queued', turn_id=null where turn_id=? and state='admitted'",
                                 (t["id"],))
                milestone.settle(conn, t["id"], wake=not action)
        for thread, member in interrupted:
            mail.notice(conn, thread, f"Hub 重启，@{member} 的原生动作结果未知。未自动重试，请先核对原线程。")

    def recover_drivers(self) -> None:
        """Called by Hub after drivers are attached: let external-executor drivers (e.g. T3) stop orphaned runs."""
        pending = getattr(self, "_recovered_turns", [])
        if not pending:
            return
        self._recovered_turns = []
        conn = self.db()
        for t, vs in pending:
            row = db.row(conn.execute("select vendor from agents where id=?", (t["agent_id"],)))
            drv = self.drivers.get(row["vendor"]) if row else None
            if drv is not None and hasattr(drv, "recover_turn"):
                try:
                    stopped = drv.recover_turn(t, vs)
                except Exception:  # noqa: BLE001 - best-effort cleanup on startup
                    log.exception("driver recovery for turn %s failed", t["id"])
                    continue
                if stopped:  # the run is gone, and so are the permission requests it was waiting on
                    for a in db.rows(conn.execute("select * from approvals where state='pending' and vendor_session=?",
                                                  (stopped,))):
                        with db.tx(conn):
                            conn.execute("update approvals set state='decided', decision='expired', decided_at=?"
                                         " where id=? and state='pending'", (db.now(), a["id"]))
                        mail.notice(conn, mail.dm_id(a["agent_id"] or "unknown", HUMAN),
                                    f"审批 {a['id']} 已过期（hub 重启时停掉了 {a['agent_id']} 在 T3 里的那次运行，"
                                    f"请求随之取消，请核对原线程）")
