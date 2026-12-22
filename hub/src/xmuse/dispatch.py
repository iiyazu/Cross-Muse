"""Host dispatch and outcome labels (contract XMUSE2-VIEW-API §8.4; design XMUSE2-TOPO T0).

The host (room.host) takes what the user mentions it for, hands work out with kind=handoff and checks what comes back;
everyone else does the work. A group message that names nobody is only delivered. A host wake is the expensive thing,
so members' results are labelled and the host is woken by label:
  - needs_alignment, blocked, a question: at once;
  - progress: never (a passive delivery);
  - completed: once per batch. The batch is the host's handoffs still out; it is released when all are back, or
    host_batch_max_s after its first held result, or by the act wake_host; another wake of the host takes along the
    held results of the same thread.
    A handoff sent with notify="now" releases it as soon as that task comes back.

A held result has no delivery to the host at all, only a dispatch_holds row: nothing that wakes, counts or lists
mail sees it (engine admission, a sidebar's for_me and unread, xmuse_inbox, the desktop hook's pending count). Release
writes the ordinary wake delivery, which then runs the usual paths (chain caps included). `settle` decides and runs
inside every send and done, on every engine kick (so also on the periodic sweep) and on wake_host.

Which handoff a result answers: dispatches rows (one per handoff assignee) are opened when the host sends a handoff.
A member's done returns the handoffs it names in `answers`, or the only one its turn was woken with (`answering`).
handoff_returns keeps that for every handoff, the host's or a peer's; stall.py reminds of those without a row.
"""
from . import db, evidence
from .config import DEFAULTS, HUMAN, VIA_CLI
from .tools import DECLARE, ToolError

OUTCOMES = ("completed", "needs_alignment", "blocked", "progress")
NOW = ("needs_alignment", "blocked")

HOST_DUTY = ("You host this room: the user mentions you when something has to get done; a group message that names "
             "nobody is only delivered and wakes no one. Your job: analyse the task and by default hand all of it to "
             "the one best-suited member, who sees it through; split it only into parts that can each be checked on "
             "their own. Hand work out with xmuse_send kind=handoff (add notify=\"now\" when you need that result "
             "before anything else), then check what they return. Do not write code yourself unless the user asks you "
             "to. Results reach you batched: completed ones once "
             "everything you handed out is back (or after a time limit); needs_alignment, blocked and questions at once.")
HOST_LINE = ("[xmuse] You host this room: analyse, hand the task to one member (kind=handoff; split only what can be "
             "checked separately), verify; write code only when the user asks you to.")


def host(conn) -> str | None:
    """The room's host while it is a member; None without a room (e.g. a workspace no sidebar has opened yet)."""
    r = conn.execute("select r.host from room r join agents a on a.id=r.host and a.removed=0").fetchone()
    return r and r[0]


def _max_s(cfg: dict | None) -> float:
    return float((cfg or {}).get("host_batch_max_s", DEFAULTS["host_batch_max_s"]))


# ---- the user's words ---------------------------------------------------------------------------------------------

def user_via(via: str | None) -> bool:
    """Said by the user: from a sidebar (operator token) or the CLI (admin token); not a coordinator's relay."""
    return via == VIA_CLI or bool(via and via.endswith(" sidebar"))


def route(conn, sender: str, via: str | None, kind: str, thread: dict, mentions: list) -> str | None:
    """The user's unaddressed words relayed by a coordinator (not a broadcast): only the host.
    Plain broadcasts (sender == HUMAN straight from a sidebar/CLI) wake the whole group instead
    and never reach here (mail.send). Returns the host."""
    if sender != HUMAN or kind != "message" or mentions or not user_via(via) or thread["kind"] == "dm" \
            or thread.get("private"):
        return None
    h = host(conn)
    return h if h and conn.execute("select 1 from thread_members where thread_id=? and member=?",
                                    (thread["id"], h)).fetchone() else None


# ---- batches --------------------------------------------------------------------------------------------------------

def waiting(conn, h: str) -> list[dict]:
    """The host's batch: handoffs it sent that are not back. A removed member, a canceled delivery or an assignment the
    host closed (resolved, archived, rejected) no longer counts."""
    return db.rows(conn.execute(
        "select d.* from dispatches d join agents a on a.id=d.member and a.removed=0"
        " left join entries e on e.id=d.entry_id"
        " left join deliveries v on v.message_id=d.message_id and v.recipient=d.member"
        " where d.host=? and d.returned_at is null and coalesce(e.status, 'active') not in"
        " ('resolved', 'archived', 'rejected') and coalesce(v.state, '') != 'canceled' order by d.id", (h,)))


def hold(conn, mid: int, h: str) -> None:
    conn.execute("delete from deliveries where message_id=? and recipient=?", (mid, h))
    conn.execute("insert or ignore into dispatch_holds(message_id, host, created_at) values(?,?,?)", (mid, h, db.now()))


def _limits(conn, cfg: dict | None, mid: int) -> None:
    """A done outside a hub turn starts a chain with no wake budget (it never woke anyone); a result for the host does."""
    c = cfg or DEFAULTS
    conn.execute("update chains set max_wakes=?, max_tokens=?, max_depth=?, max_revisits=? where id=(select chain_id"
                 " from messages where id=?) and max_wakes=0 and max_tokens=0 and state='open'",
                 (c["max_chain_wakes"], c["max_chain_tokens"], c["max_chain_depth"], c["max_chain_revisits"], mid))


def _wake(conn, cfg: dict | None, mid: int, h: str) -> None:
    _limits(conn, cfg, mid)
    st = conn.execute("select c.state from messages m join chains c on c.id=m.chain_id where m.id=?", (mid,)).fetchone()[0]
    conn.execute("insert into deliveries(message_id, recipient, wake, state, updated_at) values(?,?,1,?,?)"
                 " on conflict(message_id, recipient) do update set wake=1, state=excluded.state,"
                 " updated_at=excluded.updated_at", (mid, h, "queued" if st == "open" else "held", db.now()))


def release(conn, cfg: dict | None, h: str, why: str, topics: set | None = None) -> int:
    """Held results (of these `topics`, default all) become the host's ordinary wake deliveries (a stopped chain's stay
    out). Caller's transaction."""
    n = 0
    for m in db.rows(conn.execute("select m.*, c.state chain from dispatch_holds d join messages m on"
                                  " m.id=d.message_id join chains c on c.id=m.chain_id where d.host=?"
                                  " and d.released_at is null order by d.message_id", (h,))):
        mid, chain = m["id"], m["chain"]
        if topics is not None and _topic(conn, h, m) not in topics:
            continue
        if chain != "stopped":
            _wake(conn, cfg, mid, h)
            n += 1
        conn.execute("update dispatch_holds set released_at=?, why=? where message_id=? and host=?",
                     (db.now(), why if chain != "stopped" else "stopped", mid, h))
    return n


def _topic(conn, h: str, m: dict) -> str:
    """The thread in which the host takes message `m`: its own. A done made outside a hub turn is filed in the member's
    DM with the user, so it goes where the host's handoff it answers came from."""
    r = m["kind"] == "done" and m["turn_id"] is None and conn.execute(
        "select c.thread_id from handoff_returns r join messages q on q.id=r.message_id join chains c on c.id=q.chain_id"
        " where r.result_id=? and q.sender=? order by q.id limit 1", (m["id"], h)).fetchone()
    return r[0] if r else m["thread_id"]


def batch_thread(conn, host: str, pending: list[dict]) -> dict[int, str]:
    """Pending messages the host answers in another thread than they were posted to (room binding: one turn, one
    session, one thread); the others keep their own. Results of one topic share a turn, topics are never merged."""
    return {p["id"]: t for p in pending if (t := _topic(conn, host, p)) != p["thread_id"]}


def settle(conn, cfg: dict | None, h: str, force: str | None = None, woke: set | None = None) -> int:
    """Release the host's held results when their batch is due. `woke`: the threads the host wakes in now anyway; the
    results of those topics go along (a polled host has one session for everything, so all of them do).
    Caller's transaction."""
    first = conn.execute("select min(created_at) from dispatch_holds where host=? and released_at is null",
                         (h,)).fetchone()[0]
    if first is None:
        return 0
    why = force or ("batch" if not waiting(conn, h) else "timeout" if db.now() >= first + _max_s(cfg) else None)
    if why:
        return release(conn, cfg, h, why)
    if not woke:
        return 0
    a = db.row(conn.execute("select * from agents where id=?", (h,)))
    return release(conn, cfg, h, "with_wake", None if a and db.polled(a) else woke)


def tick(conn, cfg: dict) -> int:
    """Engine kick (every send, turn end and sweep): due batches go out, so a held result is never stuck. A hub-run
    host about to be admitted for something else takes the held results of that thread along."""
    hosts = [r[0] for r in conn.execute("select distinct host from dispatch_holds where released_at is null")]
    if not hosts:
        return 0
    n = 0
    with db.tx(conn):
        for h in hosts:
            a = db.row(conn.execute("select * from agents where id=?", (h,)))
            woke = {_topic(conn, h, m) for m in db.rows(conn.execute(
                "select m.* from deliveries d join messages m on m.id=d.message_id where d.recipient=? and d.wake=1"
                " and d.state='queued' and d.read_at is null and d.acked_at is null", (h,)))} \
                if a and not db.polled(a) else None
            n += settle(conn, cfg, h, woke=woke)
    return n


def wake_host(conn, cfg: dict) -> int:
    """The act wake_host: the user releases the host's held results now."""
    h = host(conn)
    if not h:
        return 0
    with db.tx(conn):
        return settle(conn, cfg, h, force="wake_host")


# ---- hooks in mail.send and mail.done (inside their transactions) -----------------------------------------------

def on_send(conn, cfg: dict, mid: int, sender: str, kind: str, wake: set, eids: list, notify: str | None) -> set:
    """A host handoff opens one dispatch per assignee. A member's plain message to the host while it works on one of
    the host's handoffs is part of its result: held with the batch. Returns the recipients held back."""
    h = host(conn)
    if not h:
        return set()
    if sender == h:
        if kind == "handoff" and eids:
            for eid, member in conn.execute(f"select id, assignee from entries where id in ({','.join('?' * len(eids))})",
                                            eids).fetchall():
                if member and member != h:
                    conn.execute("insert or ignore into dispatches(message_id, entry_id, host, member, notify, created_at)"
                                 " values(?,?,?,?,?,?)", (mid, eid, h, member, notify or "batch", db.now()))
        return set()
    if h not in wake or not conn.execute("select 1 from deliveries where message_id=? and recipient=? and wake=1"
                                         " and state='queued'", (mid, h)).fetchone():
        return set()
    if kind == "message" and any(d["member"] == sender for d in waiting(conn, h)):
        hold(conn, mid, h)
        settle(conn, cfg, h)
        return {h}
    # a question, the user's words, ...: the host wakes, held results of that thread go along
    settle(conn, cfg, h, woke={conn.execute("select thread_id from messages where id=?", (mid,)).fetchone()[0]})
    return set()


def upgrade(outcome: str, declares: list | None, member: str, evidence_status: str | None = None,
            evidence_problems: list | None = None) -> tuple[str, str | None]:
    """The hub's check on a member's label (§8.4). Returns (outcome, reason); reason is None when unchanged.
    evidence_status/_problems come from the evidence check (§8.5); None until it exists."""
    if outcome in ("completed", "needs_alignment") and evidence_status == "unverified" and (
            wrong := evidence.contradicted(evidence_problems)):
        return "blocked", f"evidence not verified: {'; '.join(map(str, wrong))}"
    if outcome == "completed":
        wide = [d for d in declares or [] if d.get("kind") in DECLARE
                and (d.get("supersedes") or d.get("scope") not in (f"member:{member}", f"agent:{member}"))]
        if wide:
            return "needs_alignment", "declares " + ", ".join(dict.fromkeys(
                d["kind"] + (f" superseding {d['supersedes']}" if d.get("supersedes") else "") for d in wide)) + \
                " beyond its own scope"
    return outcome, None


# ---- handing back ---------------------------------------------------------------------------------------------------

def _handoffs(conn, member: str, where: str, *args) -> list[dict]:
    """Handoffs that woke `member` for itself: assigned to it, or carrying no assignment at all (one sent by the hub);
    not a group handoff it merely received. `live`: its assignment is still active. `result_id`: the done that handed it
    back; `closed` also covers those the upgrade counted as handed back (db.init)."""
    ref = "e.kind='assignment' and e.refs='[' || m.id || ']'"
    return db.rows(conn.execute(
        "select m.*, d.id did, r.result_id, r.message_id is not null closed,"
        f" (not exists (select 1 from entries e where {ref})"
        f"  or exists (select 1 from entries e where {ref} and e.assignee=d.recipient and e.status='active')) live"
        " from deliveries d join messages m on m.id=d.message_id"
        " left join handoff_returns r on r.message_id=m.id and r.member=d.recipient"
        " where m.kind='handoff' and m.retracted_at is null and d.recipient=? and d.wake=1"
        f" and (not exists (select 1 from entries e where {ref})"
        f"  or exists (select 1 from entries e where {ref} and e.assignee=d.recipient))"
        f" and ({where}) order by m.id", (member, *args)))


# reached the member: admitted into one of its turns, or read, acked or relayed outside one
_RECEIVED = ("(d.turn_id is not null or (d.state not in ('blocked', 'canceled')"
             " and coalesce(d.read_at, d.acked_at, d.delivered_at) is not null))")


def owed(conn, member: str) -> list[dict]:
    """Handoffs the member took on and has not handed back. Taken on: admitted into a turn (one that went back to the
    queue has no turn_id), or settled without a wake of its own because the member handled it in another turn."""
    return [m for m in _handoffs(conn, member, "r.message_id is null and (d.turn_id is not null or d.state='done')")
            if m["live"]]


def answering(conn, member: str, turn: dict | None, answers: list | None, final: bool) -> list[int]:
    """The handoffs a done hands back: `answers`, checked as a whole, or without it the only one this turn was woken
    with. Raises before anything is recorded. An interim report (not `final`) hands nothing back and may be about any."""
    a = db.row(conn.execute("select * from agents where id=?", (member,)))
    if turn is None or (a and db.polled(a)):  # no hub turn to go by: whatever has reached the member
        open_ = [m for m in _handoffs(conn, member, f"r.result_id is null and {_RECEIVED}") if m["live"] and (
            not m["closed"] or conn.execute("select 1 from dispatches where message_id=? and member=? and returned_at"
                                            " is null", (m["id"], member)).fetchone())]
    else:
        open_ = [m for m in _handoffs(conn, member, "r.result_id is null and d.turn_id=?", turn["id"]) if m["live"]]
    listed = ", ".join(f"#{m['id']} from {m['sender']} ({' '.join(m['body'].split())[:60]})" for m in open_)
    if answers is None:
        if final and len(open_) > 1:
            raise ToolError("invalid_arguments", (
                f"not recorded, you have several open handoffs: {listed}. Call xmuse_done again with answers = the ids "
                f"of all those this result finishes, e.g. answers=[{open_[0]['id']}]; the others stay open."))
        return [m["id"] for m in open_]
    if not isinstance(answers, list) or not answers or any(type(i) is not int or i < 1 for i in answers) \
            or len(set(answers)) != len(answers):
        raise ToolError("invalid_arguments", "not recorded, answers must be a non-empty list of distinct handoff message "
                                             "ids (positive integers), or left out")
    got = {m["id"]: m for m in _handoffs(conn, member, f"{_RECEIVED} and m.id in ({','.join('?' * len(answers))})",
                                         *answers)}
    here = {_topic(conn, member, m) for m in db.rows(conn.execute(
        "select m.* from deliveries d join messages m on m.id=d.message_id where d.turn_id=? and d.recipient=?",
        (turn["id"], member)))} if turn else set()
    here = here or {m["thread_id"] for m in list(got.values())[:1]}
    bad = [f"#{i} is not a handoff you received" if i not in got else
           f"#{i} was already handed back by #{got[i]['result_id']}" if got[i]["result_id"] else
           f"#{i} is no longer open" if got[i]["closed"] or not got[i]["live"] else
           f"#{i} belongs to another thread ({got[i]['thread_id']})"
           for i in answers if i not in got or got[i]["closed"] or not got[i]["live"] or got[i]["thread_id"] not in here]
    if bad:
        raise ToolError("invalid_arguments", (
            f"not recorded, answers: {'; '.join(bad)}. Call xmuse_done again with only handoffs that are open here"
            + (f": {listed}." if listed else ", or without answers.")))
    return answers


def hand_back(conn, member: str, ids: list[int], mid: int) -> None:
    """The done `mid` returns these handoffs, whatever its outcome label. One that was read early and is still queued
    needs no wake any more."""
    now = db.now()
    for i in ids:
        conn.execute("insert or replace into handoff_returns(message_id, member, result_id, returned_at)"
                     " values(?,?,?,?)", (i, member, mid, now))
        conn.execute("update dispatches set returned_at=?, result_id=? where message_id=? and member=? and returned_at"
                     " is null", (now, mid, i, member))
        conn.execute("update deliveries set acked_at=coalesce(acked_at, ?) where message_id=? and recipient=?"
                     " and state in ('queued', 'held')", (now, i, member))


def keep_queued(conn, member: str) -> None:
    """A queued handoff the member read in passing (xmuse_inbox) and did not answer with its done still wakes it:
    engine admission takes read mail as handled once the member has posted in the thread, which the done does."""
    ids = [m["did"] for m in _handoffs(conn, member, "r.message_id is null and d.state='queued' and d.read_at is not"
                                                     " null and d.acked_at is null") if m["live"]]
    conn.executemany("update deliveries set read_at=null where id=?", [(i,) for i in ids])


def on_done(conn, cfg: dict | None, mid: int, member: str, nxt: str, outcome: str | None, declares: list | None,
            evidence_status: str | None = None, evidence_problems: list | None = None,
            answers: list | tuple = ()) -> dict:
    """Label the done, hand back the handoffs it `answers` (progress keeps them open), then route it to the host if it is
    a result for the host (next is the host, or it answers one of the host's handoffs). Returns the fields for
    xmuse_done's reply."""
    given = outcome or "completed"
    if given not in OUTCOMES:
        raise ToolError("invalid_arguments", f"outcome must be one of: {', '.join(OUTCOMES)}; got {outcome!r}")
    final, reason = upgrade(given, declares, member, evidence_status, evidence_problems)
    by = "hub" if reason else "member"
    conn.execute("update messages set outcome=?, outcome_by=?, outcome_reason=? where id=?", (final, by, reason, mid))
    out = {"outcome": final, "outcome_by": "hub", "outcome_reason": reason} if reason else \
        {"outcome": final} if outcome else {}  # a done that left the default alone gets the reply it always got
    h = host(conn)
    hosted = db.rows(conn.execute(
        "select * from dispatches where host=? and member=? and returned_at is null and message_id in"
        f" ({','.join('?' * len(answers))})", (h, member, *answers)))
    if final != "progress":
        hand_back(conn, member, answers, mid)
    if not h or h == member or (nxt != h and not hosted):
        return out  # not a result for the host
    if final == "progress":
        conn.execute("insert or ignore into deliveries(message_id, recipient, wake, state, updated_at)"
                     " values(?,?,0,'passive',?)", (mid, h, db.now()))
    elif final in NOW or any(d["notify"] == "now" for d in hosted):
        _wake(conn, cfg, mid, h)
        settle(conn, cfg, h, woke={_topic(conn, h, db.row(conn.execute("select * from messages where id=?", (mid,))))})
    else:
        _limits(conn, cfg, mid)
        hold(conn, mid, h)
        settle(conn, cfg, h)
    return out


# ---- the sidebar view -----------------------------------------------------------------------------------------------

def host_wait(conn, cfg: dict, h: str | None) -> dict:
    if not h:
        return {"waiting_on": [], "results_held": 0, "wake_at": None}
    w = waiting(conn, h)
    n, first = conn.execute("select count(*), min(created_at) from dispatch_holds where host=? and released_at is null",
                            (h,)).fetchone()
    return {"waiting_on": [{"member": d["member"], "handoff_id": d["message_id"], "since": d["created_at"]} for d in w],
            "results_held": n, "wake_at": first + _max_s(cfg) if n and w else None}


def wakes_hour(conn, agent: dict, since: float) -> int:
    """Hub-run members: turns started. Polled ones (desktop, foreground) have no hub turns: count the distinct seconds
    in which wake deliveries reached them (one burst is one prompt)."""
    if not db.polled(agent):
        return conn.execute("select count(*) from turns where agent_id=? and started_at>?", (agent["id"], since)).fetchone()[0]
    return conn.execute("select count(distinct cast(coalesce(delivered_at, updated_at) as integer)) from deliveries"
                        " where recipient=? and wake=1 and state not in ('canceled', 'blocked', 'held')"
                        " and coalesce(delivered_at, updated_at)>?", (agent["id"], since)).fetchone()[0]


def item(m: dict) -> dict:
    """Timeline fields of a done message."""
    if m["kind"] != "done":
        return {}
    return {"outcome": m.get("outcome"), "outcome_by": m.get("outcome_by"),
            **({"outcome_reason": m["outcome_reason"]} if m.get("outcome_reason") else {})}


def for_me(conn, m: dict, reader: str, base: bool) -> bool:
    """A held result is not for its host yet; a done is for the host only when it was delivered as a wake."""
    if not base:
        return False
    if conn.execute("select 1 from dispatch_holds where message_id=? and host=? and released_at is null",
                    (m["id"], reader)).fetchone():
        return False
    if m["kind"] == "done" and reader == host(conn):
        return bool(conn.execute("select 1 from deliveries where message_id=? and recipient=? and wake=1"
                                 " and state not in ('canceled', 'blocked')", (m["id"], reader)).fetchone())
    return True


def fingerprint(conn) -> tuple:
    return tuple(conn.execute("select (select count(*) from dispatches), (select count(returned_at) from dispatches),"
                              " (select count(*) from dispatch_holds), (select count(released_at) from dispatch_holds)")
                 .fetchone())


def identity(conn, agent_id: str, fresh: bool) -> str:
    """The host's role in its wake pack: in full for a new session, one line after that."""
    if agent_id != host(conn):
        return ""
    return HOST_DUTY if fresh else HOST_LINE
