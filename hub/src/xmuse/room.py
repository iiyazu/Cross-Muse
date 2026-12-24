"""Rooms, invitations, sidebar tokens and the sidebar view (D2).

A room is this workspace: one hub, one state directory, one `room` row (created by the first sidebar's
POST /v1/rooms, or synthesized for a workspace set up with `xmuse init`). Three kinds of callers:
  - member: an agent's own token (tokens/<id>); may only `say` and `ack`. Once a sidebar bound the member to a
    session, every member request must carry that session id (x-xmuse-session).
  - operator: a token handed to a sidebar plugin (rooms/join); the user acting from that member's sidebar. It may
    approve and manage; what it says is recorded as the user's, `via "<vendor> sidebar"`.
  - admin: the CLI's tokens/_admin (`via "cli"`).
The view is one snapshot for every reader; `version` changes whenever anything a sidebar shows changes (a
fingerprint of the tables, checked after each request and while long polls wait).
"""
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import align, auth, config, db, dispatch, evidence, mail, share
from . import threads as groups
from .adapters import t3
from .auth import digest
from .config import HUMAN, VIA_CLI
from .tools import ToolError

VENDORS = ("claude", "opencode", "dsh", "agy", "t3")
TIMELINE_N = 50
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L: read aloud and typed by hand
MEMBER_ACTS = {"say", "ack"}
ACTS = {"invoke", "say", "ack", "approve", "invite", "remove", "pause", "resume", "transfer_host", "align", "share_mark",
        "member_add", "member_edit", "wake_host", "promote", "read", "brief", "compact", "stop", "retract", "models",
        "permission"}
ACTS |= groups.ACTS  # T2 private groups


class ApiError(Exception):
    """A contract error: HTTP status plus {"error": code, "message": ...}."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass
class Principal:
    kind: str                  # member | operator | admin
    member: str | None         # the member it belongs to (None: admin or standalone operator)
    client: str | None = None  # standalone operator client name, e.g. "t3" (None: member-bound or admin/member)

    @property
    def reader(self) -> str:
        return self.member or HUMAN


def principal(conn, key: bytes, admin_digest: str, header: str | None) -> Principal | None:
    """Who a bearer token speaks for: a JWT this hub signed (auth.claims) whose digest is still current in hub.db,
    with a kind and subject that match the row it is found in."""
    token = auth.bearer(header)
    c = token and auth.claims(key, token)
    if not c:
        return None
    d = digest(token)
    if c["kind"] == "admin":
        return Principal("admin", None) if secrets.compare_digest(d, admin_digest) else None
    if c["kind"] == "member":
        r = conn.execute("select id from agents where token_digest=? and removed=0", (d,)).fetchone()
        return Principal("member", r[0]) if r and r[0] == c["sub"] else None
    r = conn.execute("select o.member_id, o.client, a.removed from operators o"
                     " left join agents a on a.id=o.member_id"
                     " where o.token_digest=?", (d,)).fetchone()
    if not r:
        return None
    if r[0] is None:
        return Principal("operator", None, r[1]) if c["sub"] == HUMAN else None
    return Principal("operator", r[0], r[1]) if r[2] == 0 and r[0] == c["sub"] else None


# ---- room row and version ---------------------------------------------------------------------------------

def room_row(conn, ws: Path) -> dict:
    """The room; a workspace set up with `xmuse init` gets one on first use (host: its desktop coordinator)."""
    r = db.row(conn.execute("select * from room"))
    if r:
        return r
    host = next((a["id"] for a in db.rows(conn.execute("select id, settings from agents where removed=0 order by id"))
                 if db.settings(a).get("desktop")), None)
    with db.tx(conn):
        conn.execute("insert or ignore into room(id, name, dir, host, created_at) values(?,?,?,?,?)",
                     (room_id(ws), ws.name, str(ws), host, db.now()))
    return db.row(conn.execute("select * from room"))


def room_id(ws: Path) -> str:
    return "r-" + hashlib.sha1(str(ws).encode()).hexdigest()[:4]


def fingerprint(conn) -> tuple:
    """Everything a sidebar shows, cheaply: changes in any of these change the view."""
    one = lambda sql: tuple(r) if (r := conn.execute(sql).fetchone()) is not None else ()  # noqa: E731
    return (one("select max(id) from messages"),
            # Append-only dependency records can change without sending a chat message.
            one("select (select max(rowid) from milestone_needs), (select max(rowid) from milestone_waits),"
                " (select max(rowid) from milestones), (select max(rowid) from milestone_adoptions)"),
            one("select count(*), max(updated_at), total(read_at), total(acked_at) from deliveries"),
            # bound or not (it makes a member online), never which session: sessions that take a member over from each
            # other would otherwise change the view on every take, and every sidebar would redraw without pause
            one("select group_concat(id || ':' || paused || ':' || removed || ':' || (bound_session is not null)"
                " || ':' || role || ':' || description || ':' || model, '|') from agents"),
            one("select max(id), group_concat(agent_id) from turns where state='running'"),
            one("select count(*), max(id) from turns"),
            one("select group_concat(agent_id || ':' || online, '|') from sessions where state='current'"),
            one("select group_concat(s.id || ':' || s.vendor_session || ':' || s.native_id, '|') from sessions s"
                " join agents a on a.id=s.agent_id where a.vendor='t3' and s.state='current'"),
            one("select count(*), max(updated_at) from leases"),
            one("select coalesce(max(seq), 0) from entry_events"),
            one("select group_concat(id || ':' || state, '|') from approvals"),
            one("select name, host from room"),
            one("select count(*), max(used_at) from invites"),
            one("select max(id), max(phase_at), group_concat(state) from preset_runs"),
            one("select max(id) from preset_events"), dispatch.fingerprint(conn),
            one("select total(last_read_id) from human_reads"),  # T8a H6: the user's read cursors (unread badges)
            one("select coalesce(max(cast(value as integer)), 0) from meta where key='progress_tick'"))


def stored_version(conn) -> int:
    r = conn.execute("select value from meta where key='view_version'").fetchone()
    return int(r[0]) if r else 0


def save_version(conn, v: int) -> None:
    with db.tx(conn):
        conn.execute("insert or replace into meta values('view_version', ?)", (str(v),))


# ---- members ----------------------------------------------------------------------------------------------

def _online(conn, a: dict) -> bool:
    if not db.polled(a):
        return True  # the hub runs it
    if a["bound_session"]:
        return True
    if conn.execute("select 1 from sessions where agent_id=? and state='current' and online=1", (a["id"],)).fetchone():
        return True
    return bool(conn.execute("select 1 from leases where agent_id=?", (a["id"],)).fetchone())


def _unread(conn, member: str, thread: str | None = None) -> int:
    # hub notices reach only desktop members (the coordinator relays them): left out, so unread means the same
    # for every vendor's sidebar
    sql = ("select count(*) from deliveries d join messages m on m.id=d.message_id where d.recipient=?"
           " and d.read_at is null and d.acked_at is null and d.state not in ('blocked','canceled') and m.kind != 'notice'")
    args = [member]
    if thread:
        sql, args = sql + " and m.thread_id=?", args + [thread]
    return conn.execute(sql, args).fetchone()[0]


def _human_unread(conn, thread: str) -> int:
    """T8a H6: the user's unread in a thread: past its read cursor, not its own words, no notices."""
    cur = conn.execute("select last_read_id from human_reads where thread_id=?", (thread,)).fetchone()
    return conn.execute("select count(*) from messages where thread_id=? and id>? and sender!=? and kind != 'notice'",
                        (thread, cur[0] if cur else 0, HUMAN)).fetchone()[0]


def mentions_me(conn) -> int:
    """T8a H6: unread messages that @ the user or answer one of the user's messages."""
    cursors = dict(conn.execute("select thread_id, last_read_id from human_reads").fetchall())
    user_msgs = {r[0] for r in conn.execute("select id from messages where sender=?", (HUMAN,))}
    n = 0
    for m in db.rows(conn.execute("select id, thread_id, mentions, reply_to from messages"
                                  " where kind != 'notice' and sender != ?", (HUMAN,))):
        if m["id"] <= cursors.get(m["thread_id"], 0):
            continue
        if HUMAN in json.loads(m["mentions"] or "[]") or m["reply_to"] in user_msgs:
            n += 1
    return n


def _status(conn, a: dict, online: bool) -> str:
    if a["paused"]:
        return "paused"
    if conn.execute("select 1 from turns where agent_id=? and state='running'", (a["id"],)).fetchone():
        return "running"
    if conn.execute("select 1 from deliveries where recipient=? and state='queued' and wake=1", (a["id"],)).fetchone():
        return "queued"
    return "idle" if online else "offline"


def _context(conn, agent_id: str) -> dict:
    """The latest turn's context size; compacting (a hub-run compaction in flight); compacted (one succeeded after
    that turn, so the size is stale and shows as 0 until the next turn measures the compacted session)."""
    last = conn.execute("select u.context, t.started_at from usage u join turns t on t.id=u.turn_id"
                        " where t.agent_id=? order by t.id desc limit 1", (agent_id,)).fetchone()
    s = conn.execute("select coalesce(compacting, 0), compacted_at from sessions where agent_id=? and state='current'"
                     " order by id desc limit 1", (agent_id,)).fetchone()
    compacted = bool(s and s[1] and (last is None or s[1] > last[1]))
    return {"context_tokens": 0 if compacted or last is None else last[0],
            "compacting": bool(s and s[0]), "compacted": compacted}


def _permission(cfg: dict, a: dict) -> dict:
    """A T3 member's permission level, whether it is its own or the room's, and what the room's is."""
    if a["vendor"] != "t3":
        return {}
    mode, source = t3.runtime_mode(cfg, a)
    return {"permission": {"mode": mode, "source": source, "room": t3.runtime_mode(cfg, {"settings": None})[0]}}


def members(conn, cfg: dict) -> list[dict]:
    since, out = db.now() - 3600, []
    prog = cfg.get("_progress") or {}
    for a in db.rows(conn.execute("select * from agents where removed=0 order by created_at, id")):
        online = _online(conn, a)
        tokens = conn.execute("select coalesce(sum(input+cache_read+cache_write+output), 0) from usage"
                              " where agent_id=? and created_at>?", (a["id"], since)).fetchone()[0]
        running = conn.execute("select id, started_at from turns where agent_id=? and state='running'"
                               " order by id desc limit 1", (a["id"],)).fetchone()
        pe = running and prog.get(running[0])
        out.append({"id": a["id"], "vendor": a["vendor"], "model": a["model"], "role": a["role"],
                    "description": a["description"], "status": _status(conn, a, online), "online": online,
                    "paused": bool(a["paused"]), **_permission(cfg, a), "unread": _unread(conn, a["id"]), "tokens_hour": tokens,
                    "tokens_hour_cap": int(cfg.get("agent_hourly_tokens") or 0),
                    "wakes_hour": dispatch.wakes_hour(conn, a, since),
                    # T8a H5: deliveries asking for a wake that it has not taken yet
                    "queued": conn.execute("select count(*) from deliveries where recipient=? and wake=1"
                                           " and state in ('queued','held')", (a["id"],)).fetchone()[0],
                    # T8b H4: live progress of the running turn, null when idle
                    "progress": {"turn": running[0], "started_at": running[1], "tools": pe.get("tools", 0),
                                 "last_tool": pe.get("last_tool"), "text": pe.get("text", ""),
                                 "updated_at": pe.get("updated_at", 0.0),
                                 **({"thread": pe["thread"]} if pe.get("thread") else {}),
                                 **({"phase": pe["phase"]} if pe.get("phase") else {}),
                                 **({"items": list(pe["items"])} if pe.get("items") else {})} if pe else None,
                    # T8c H3: the latest turn's context size, and whether a compaction is running
                    **_context(conn, a["id"])})
    return out


# ---- timeline -----------------------------------------------------------------------------------------------

def _via(v: str | None, roster: set) -> str | None:
    """Contract values: null, "cli", "<provider> sidebar", "<client> web", "coordinator" (a desktop coordinator relayed it)."""
    if v is None or v == VIA_CLI or v.endswith(" sidebar") or v.endswith(" web"):
        return v
    return "coordinator" if v in roster else v


def _item(conn, m: dict, reader: str, mem: dict, roster: set) -> dict:
    mentions = json.loads(m["mentions"] or "[]")
    to = [x for x in mem.get(m["thread_id"], []) if x != m["sender"]]
    for_me = m["sender"] != reader and (
        reader in mentions or (m["thread_id"].startswith("dm:") and reader in to) or bool(conn.execute(
            "select 1 from deliveries where message_id=? and recipient=? and wake=1", (m["id"], reader)).fetchone()))
    for_me = dispatch.for_me(conn, m, reader, for_me)  # a result held for the host's batch is not for it yet
    if not for_me and reader == HUMAN and m.get("reply_to"):
        # T8a H9: a reply to the user's own message is marked for the human reader (it wakes nobody).
        om = conn.execute("select sender from messages where id=?", (m["reply_to"],)).fetchone()
        for_me = bool(om and om[0] == HUMAN)
    item = {"id": m["id"], "thread": m["thread_id"], "from": m["sender"], "via": _via(m["via"], roster), "to": to,
            "mentions": mentions, "kind": "system" if m["kind"] == "notice" else m["kind"], "text": m["body"],
            "at": m["created_at"], "for_me": for_me, **dispatch.item(m),
            **({"reply_to": m["reply_to"]} if m.get("reply_to") else {}),
            **({"retracted": True} if m.get("retracted_at") else {}),
            **({"shared_from": json.loads(m["shared_from"])} if m.get("shared_from") else {}),
            **({"routed_to": json.loads(m["route_to"])} if m.get("route_to") else {}),
            **({"route_reason": m["route_reason"]} if m.get("route_reason") else {})}
    if m["kind"] == "done":
        item.update(evidence.view_fields(conn, m["id"]))
    return item


def _thread_members(conn) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for tid, m in conn.execute("select thread_id, member from thread_members order by member"):
        out.setdefault(tid, []).append(m)
    return out


def timeline(conn, reader: str, before: int | None = None, limit: int = TIMELINE_N, restrict: bool = False) -> dict:
    """`restrict` (a member token): only the threads the reader is in, plus #room and public groups (T2)."""
    limit = max(1, min(int(limit), 200))
    where, args = [], []
    if before is not None:
        where, args = ["id<?"], [int(before)]
    if restrict:
        cond, a = groups.visible_sql("thread_id", reader)
        where, args = where + [cond], args + a
    sql = "select * from messages" + (" where " + " and ".join(where) if where else "")
    rs = db.rows(conn.execute(sql + " order by id desc limit ?", (*args, limit + 1)))
    more, rs = len(rs) > limit, list(reversed(rs[:limit]))
    mem, roster = _thread_members(conn), {r[0] for r in conn.execute("select id from agents")}
    return {"items": [_item(conn, m, reader, mem, roster) for m in rs], "has_more": more}


def threads(conn, reader: str, restrict: bool = False) -> list[dict]:
    mem, out = _thread_members(conn), []
    cond, args = groups.visible_sql("t.id", reader) if restrict else ("1", [])
    for t in db.rows(conn.execute("select t.*, (select max(created_at) from messages m where m.thread_id=t.id) last_at"
                                  f" from threads t where {cond} order by last_at desc", args)):
        ms = mem.get(t["id"], [])
        title = " ↔ ".join(t["id"][3:].split("+")) if t["kind"] == "dm" else t["id"]
        title = t["title"] if t["private"] and t["title"] else title
        out.append({"id": t["id"], "kind": "dm" if t["kind"] == "dm" else "topic", "title": title, "members": ms,
                    "private": bool(t["private"]), "last_at": t["last_at"],
                    # T8a H6: the user's own cursor; members keep delivery-based unread.
                    "unread": _human_unread(conn, t["id"]) if reader == HUMAN else _unread(conn, reader, t["id"])})
    return out


# ---- alignment, approvals, run ------------------------------------------------------------------------------

def alignment(conn, hidden: list | None = None) -> list[dict]:
    """`hidden`: entry scopes a member token may not see (thread entries of private groups it is not in)."""
    rs = db.rows(conn.execute("select * from entries where status in ('active','proposed') order by id desc limit 200"))
    rs = [e for e in rs if e["scope"] not in (hidden or ())]
    return [{"id": f"E{e['id']}", "kind": e["kind"], "scope": e["scope"], "author": e["author"],
             "text": e["statement"], "supersedes": f"E{e['supersedes']}" if e["supersedes"] else None,
             "status": e["status"], "at": e["recorded_at"],
             **({"assignee": e["assignee"]} if e["assignee"] else {}), **({"via": e["via"]} if e.get("via") else {})}
            for e in reversed(rs)]


def approvals(conn, hidden: list | None = None) -> list[dict]:
    out = []
    for a in db.rows(conn.execute("select * from approvals where state='pending' and id not like 'share:%'"
                                  " order by created_at, id")):
        res = a["resources"] or ""
        try:  # resources: the JSON list OpenCode asked about (commands, paths)
            summary = " ; ".join(map(str, json.loads(res))) if res.startswith("[") else res
        except ValueError:
            summary = res
        item = {"id": a["id"], "kind": "shell", "member": a["agent_id"],
                "summary": f"{a['action'] or 'shell'}: {summary}"[:200], "detail": res, "risk": "normal",
                "at": a["created_at"]}
        if isinstance(a.get("thread_id"), str) and a["thread_id"].strip():
            item["thread"] = a["thread_id"]
        mid = a.get("message_id")
        if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
            item["message_id"] = mid
        out.append(item)
    for e in db.rows(conn.execute("select * from entries where status='proposed' order by id")):
        if e["scope"] in (hidden or ()):
            continue
        item = {"id": f"E{e['id']}", "kind": "alignment", "member": e["author"],
                "summary": f"{e['kind']}: {e['statement']}"[:200], "detail": e["statement"], "risk": "normal",
                "at": e["recorded_at"]}
        try:
            refs = [r for r in json.loads(e["refs"] or "[]")
                    if isinstance(r, int) and not isinstance(r, bool) and r > 0]
        except ValueError:
            refs = []
        if refs:
            src = conn.execute("select id, thread_id from messages where id=?", (max(refs),)).fetchone()
            if src is not None:
                item["message_id"] = src[0]
                item["thread"] = src[1]
        elif e.get("thread_id"):
            item["thread"] = e["thread_id"]
        out.append(item)
    for a in db.rows(conn.execute("select * from agents where paused=1 and removed=0 order by id")):
        out.append({"id": f"resume:{a['id']}", "kind": "resume", "member": a["id"],
                    "summary": f"{a['id']} is paused; approve to resume it", "detail": "", "risk": "normal",
                    "at": a["paused_until"] or a["created_at"]})
    return out + share.approvals(conn)


def run_view(conn) -> dict | None:
    r = db.row(conn.execute("select * from preset_runs where state='running' order by id desc limit 1"))
    if r is None:
        return None
    lim, ex = json.loads(r["limits"]), json.loads(r["executors"])
    st = {m["id"]: m for m in db.rows(conn.execute("select * from agents"))}
    ev = db.rows(conn.execute("select at, phase, kind, detail from preset_events where run_id=? order by id desc limit 20",
                              (r["id"],)))
    return {"id": r["id"], "preset": r["preset"], "phase": r["phase"],
            "deadline_at": r["phase_at"] + lim[r["phase"]] if isinstance(lim.get(r["phase"]), (int, float)) else None,
            "executors": [{"id": a, "state": "paused" if st.get(a, {}).get("paused") else (
                "running" if conn.execute("select 1 from turns where agent_id=? and state='running'", (a,)).fetchone()
                else "idle")} for a in ex],
            "events": [{"at": e["at"], "kind": e["kind"], "text": f"{e['phase'] or ''} {e['detail']}".strip()}
                       for e in reversed(ev)]}


def read_t3_room_uid(state: Path | None) -> str | None:
    """Read-only lookup of `<state>/t3_room_uid`; returns None without creating the file if absent."""
    if state is None:
        return None
    try:
        val = (Path(state) / "t3_room_uid").read_text(encoding="utf-8").strip()
        return val or None
    except (OSError, UnicodeDecodeError):
        return None


def dependencies(conn) -> list[dict]:
    """Operator metadata only. Keep facts, assumptions, requirements and commands out of the sidebar."""
    return db.rows(conn.execute("""
        select w.thread_id thread, w.consumer, w.step, w.producer, w.key, m.version, m.digest,
               a.version adopted, d.state delivery,
               case when d.state='canceled' or c.state='stopped' then 'canceled'
                    when m.version is null then 'waiting'
                    when a.version is null then 'ready'
                    when a.version=m.version and a.digest=m.digest then 'adopted'
                    else 'review' end status
        from milestone_waits w
        left join deliveries d on d.message_id=w.message_id and d.recipient=w.consumer
        left join messages msg on msg.id=w.message_id
        left join chains c on c.id=msg.chain_id
        left join milestones m on m.rowid=(
            select rowid from milestones where thread_id=w.thread_id and producer=w.producer and key=w.key
            order by version desc limit 1)
        left join milestone_adoptions a on a.rowid=(
            select rowid from milestone_adoptions where thread_id=w.thread_id and consumer=w.consumer and step=w.step
            order by version desc limit 1)
        union all
        select n.thread_id, n.consumer, n.step, null, null, null, null, null, null,
               case when c.state='stopped' then 'canceled' else 'unclaimed' end
        from milestone_needs n join turns t on t.id=n.turn_id join chains c on c.id=t.chain_id
        where n.producer is null
        order by thread, consumer, step
    """))


def turn_progress(conn, cfg: dict, reader: str, restrict: bool = False) -> list[dict]:
    """Memory-only public execution progress per turn for this room, scoped by thread visibility."""
    act = cfg.get("_turn_activity")
    if not isinstance(act, dict) or not act:
        return []
    known_threads = {r[0] for r in conn.execute("select id from threads")}
    out = []
    for entry in sorted(list(act.values()), key=lambda x: x.get("turn", 0)):
        tid = entry.get("thread")
        if not tid or tid not in known_threads:
            continue
        if restrict and not groups.can_see(conn, reader, tid):
            continue
        items = list(entry.get("items") or [])
        if entry.get("status") != "running" and not items:
            continue
        out.append({
            "turn": entry["turn"],
            "member": entry["member"],
            "thread": tid,
            "status": entry.get("status") or "running",
            "phase": entry.get("phase"),
            "tools": int(entry.get("tools") or 0),
            "last_tool": entry.get("last_tool"),
            "items": items,
            "started_at": entry.get("started_at"),
            "ended_at": entry.get("ended_at"),
            "updated_at": entry.get("updated_at"),
        })
    return out


def view(conn, cfg: dict, ws: Path, p: Principal, version: int, state: Path | None = None) -> dict:
    room = room_row(conn, ws)
    restrict = p.kind == "member"  # a member token sees its own threads, not everyone's (T2)
    tl = timeline(conn, p.reader, restrict=restrict)
    hidden = groups.hidden_scopes(conn, p.reader) if restrict else []
    pending = approvals(conn, hidden)
    if restrict:  # share requests quote the user's DMs and only the operator can decide them: not for member tokens
        pending = [x for x in pending if x["kind"] != "share"]
    tp = turn_progress(conn, cfg, p.reader, restrict)
    return {"version": version,
            "room": {"id": room["id"], "name": room["name"], "dir": room["dir"], "host": room["host"],
                     "t3_room_uid": read_t3_room_uid(state),
                     "info_layer": "on" if config.info_on(cfg) else "off", "created_at": room["created_at"]},
            **({"t3Sessions": mail.t3_sessions(conn, ws)} if not restrict and p.client == "t3" else {}),
            **({"turn_progress": tp} if tp else {}),
            "me": {"kind": p.kind, "id": p.reader},
            "members": members(conn, cfg), "threads": threads(conn, p.reader, restrict), "timeline": tl["items"],
            "timeline_cursor": {"oldest": tl["items"][0]["id"] if tl["items"] else None, "has_more": tl["has_more"]},
            **({"dependencies": dependencies(conn)}
               if not restrict and config.info_on(cfg) and cfg.get("milestones") else {}),
            "alignment": alignment(conn, hidden), "approvals": pending, "run": run_view(conn),
            "host_wait": dispatch.host_wait(conn, cfg, room["host"]), "mentions_me": mentions_me(conn)}


# ---- tokens, invitations ------------------------------------------------------------------------------------

def operator_token(conn, key: bytes, member: str | None, client: str | None = None) -> str:
    sub = member if member is not None else HUMAN
    tok = auth.mint(key, sub, "operator")
    with db.tx(conn):
        conn.execute("insert into operators(token_digest, member_id, client, created_at) values(?,?,?,?)",
                     (digest(tok), member, client, db.now()))
    return tok


def valid_client(s) -> bool:
    return isinstance(s, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", s))


def new_code(conn) -> str:
    for _ in range(20):
        raw = "".join(secrets.choice(ALPHABET) for _ in range(6))
        code = f"{raw[:4]}-{raw[4:]}"
        if not conn.execute("select 1 from invites where code=?", (code,)).fetchone():
            return code
    raise ApiError(500, "no_code", "could not draw a fresh invitation code")


def free_id(conn, base: str) -> str:
    taken = {r[0] for r in conn.execute("select id from agents")}
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def valid_id(s) -> bool:
    return isinstance(s, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,39}", s)) \
        and s not in (HUMAN, config.HUB)


def same_dir(given: str, ws: Path) -> bool:
    """A sidebar names the room directory as its own host sees it: the workspace path, or its Windows form."""
    from .adapters.base import to_win
    norm = lambda s: str(PureWindowsPath(s)).rstrip("\\").lower() if re.match(r"[A-Za-z]:|\\\\", s) else \
        str(s).rstrip("/")  # noqa: E731
    return norm(given) in {norm(str(ws)), norm(to_win(ws))}


def notice(conn, text: str) -> None:
    """A room event everyone sees in the timeline (#room), never wakes anyone."""
    with db.tx(conn):
        if conn.execute("select 1 from threads where id='#room'").fetchone() is None:
            conn.execute("insert into threads(id, kind, title, created_at) values('#room', 'group', 'room', ?)",
                         (db.now(),))
        for m in [HUMAN, *mail.agents(conn)]:
            conn.execute("insert or ignore into thread_members values('#room', ?)", (m,))
    mail.notice(conn, "#room", text)


def now() -> float:
    return time.time()
