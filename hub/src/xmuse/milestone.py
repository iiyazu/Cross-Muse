"""A discovered, local step dependency. Native turns are never intercepted.

What one member finds out while others work reaches them as a note: one short line saying who, what and where to pull
it. A note goes into the recipient's running turn (engine._say_notes). Whatever that turn leaves open, and a note that
finds no turn running in this thread, becomes an ordinary delivery that wakes the recipient."""
import hashlib
import json
import re
import shlex

from . import db, evidence, mail
from .config import HUB
from .tools import ToolError


def _bad(message):
    raise ToolError("invalid_dependency", message)


def _key(value):
    if not re.fullmatch(r"[a-zA-Z0-9._/-]{1,100}", value or ""):
        _bad("keys and steps need 1 to 100 simple characters")
    return value


def _peer(conn, room, actor):
    return conn.execute("select 1 from agents a join thread_members m on m.member=a.id"
                        " where m.thread_id=? and a.id=? and a.removed=0", (room, actor)).fetchone()


def _room_turn(conn, room, actor):
    """The actor's running turn when it was admitted in this room: only there can it act on the room's steps."""
    turn = mail.running_turn(conn, actor)
    return turn if turn and conn.execute(
        "select 1 from deliveries d join messages m on m.id=d.message_id where d.turn_id=? and m.thread_id=?"
        " and d.recipient=? and d.state='admitted'", (turn["id"], room, actor)).fetchone() else None


def _turn(conn, actor, room):
    turn = _room_turn(conn, room, actor)
    if not turn or not _peer(conn, room, actor):
        _bad("an active turn admitted in this same room is required")
    return turn


def _latest(conn, room, producer, key):
    return db.row(conn.execute(
        "select * from milestones where thread_id=? and producer=? and key=? order by version desc limit 1",
        (room, producer, key)))


def _packet(conn, row):
    pack = {k: row[k] for k in ("producer", "key", "version", "digest", "facts", "test", "turn_id")}
    proof = conn.execute("select hashes from milestone_artifacts"
                         " where thread_id=? and producer=? and key=? and version=?",
                         (row["thread_id"], row["producer"], row["key"], row["version"])).fetchone()
    if proof:
        pack["artifact_hashes"] = json.loads(proof[0])
    return pack


def _find_wait(conn, room, actor, step):
    return db.row(conn.execute(
        "select * from milestone_waits where thread_id=? and consumer=? and step=?", (room, actor, step)))


def _find_need(conn, room, actor, step):
    return db.row(conn.execute(
        "select * from milestone_needs where thread_id=? and consumer=? and step=?", (room, actor, step)))


def _delivery(conn, turn, room, actor, body, wake, state):
    mid = conn.execute(
        "insert into messages(thread_id,sender,kind,body,chain_id,depth,created_at) values(?,?,'notice',?,?,?,?)",
        (room, HUB, body, turn["chain_id"], mail.turn_depth(conn, turn), db.now())).lastrowid
    conn.execute("insert into deliveries(message_id,recipient,wake,state,updated_at) values(?,?,?,?,?)",
                 (mid, actor, wake, state, db.now()))
    return mid


def _notify(conn, turn, requester, recipient, body):
    dm = mail._thread(conn, requester, recipient, mail.agents(conn))
    _delivery(conn, turn, dm["id"], recipient, body, 0, "passive")


# ---- notes ---------------------------------------------------------------------
def _note(conn, turn, room, recipient, kind, consumer, step, text, version=None):
    """Tell `recipient` one line about the consumer's step. A newer note about the same step replaces an older one."""
    _close(conn, room, consumer, step, ("ready", "revised") if kind in ("ready", "revised") else (kind,))
    live = _room_turn(conn, room, recipient)
    if kind == "ready" and not live:
        return  # the step's own queued delivery wakes it
    nid = conn.execute(
        "insert into milestone_notes(kind,thread_id,recipient,consumer,step,version,text,source_turn,turn_id,created_at)"
        " values(?,?,?,?,?,?,?,?,?,?)", (kind, room, recipient, consumer, step, version, text, turn["id"],
                                         live and live["id"], db.now())).lastrowid
    if not live:
        _deliver(conn, db.row(conn.execute("select * from milestone_notes where id=?", (nid,))))


def _deliver(conn, note, wake=True):
    """The note as mail in its room, on the chain of the turn that caused it. Others in the room read only the opaque
    body; the recipient's wake pack carries the line itself (context)."""
    turn = db.row(conn.execute("select * from turns where id=?", (note["source_turn"],)))
    chain = conn.execute("select state from chains where id=?", (turn["chain_id"],)).fetchone()[0]
    state = "canceled" if chain == "stopped" or not _peer(conn, note["thread_id"], note["recipient"]) else (
        "passive" if not wake else "queued" if chain == "open" else "held")
    mid = _delivery(conn, turn, note["thread_id"], note["recipient"], f"有一个步骤依赖在等 @{note['recipient']} 处理。",
                    int(wake), state)
    conn.execute("update milestone_notes set settled_at=?, message_id=? where id=?", (db.now(), mid, note["id"]))


def _close(conn, room, consumer, step, kinds, version=None):
    """What these notes ask for has happened (or a newer note says it better): neither say nor deliver them."""
    now = db.now()
    for n in db.rows(conn.execute(
            f"select id,message_id from milestone_notes where thread_id=? and consumer=? and step=?"
            f" and kind in ({','.join('?' * len(kinds))}) and (? is null or version<=?)",
            (room, consumer, step, *kinds, version, version))):
        conn.execute("update milestone_notes set settled_at=coalesce(settled_at,?) where id=?", (now, n["id"]))
        if n["message_id"]:
            conn.execute("update deliveries set state='done',read_at=coalesce(read_at,?),acked_at=?,"
                         " outcome='milestone note settled',updated_at=? where message_id=?"
                         " and state in ('queued','held','passive')", (now, now, now, n["message_id"]))


def _still_open(conn, note) -> bool:
    room, consumer, step = note["thread_id"], note["consumer"], note["step"]
    if note["kind"] == "need":
        need = _find_need(conn, room, consumer, step)
        return bool(need) and not need["producer"] and conn.execute(
            "select 1 from turns t join chains c on c.id=t.chain_id where t.id=? and c.state='open'",
            (need["turn_id"],)).fetchone() is not None
    if note["kind"] == "wait":
        return conn.execute(
            "select 1 from milestone_waits w join deliveries d on d.message_id=w.message_id join messages m on"
            " m.id=w.message_id join chains c on c.id=m.chain_id where w.thread_id=? and w.consumer=? and w.step=?"
            " and d.state='blocked' and c.state='open'", (room, consumer, step)).fetchone() is not None
    return note["kind"] == "revised"  # reading the revision closes it; a ready step has its own queued delivery


def unsaid(conn) -> list[dict]:
    """Notes for turns that are running now and have not been said to them yet."""
    return db.rows(conn.execute(
        "select n.* from milestone_notes n join turns t on t.id=n.turn_id and t.state='running'"
        " where n.settled_at is null and n.sent_at is null order by n.id"))


def settle(conn, turn_id: int, wake: bool = True) -> None:
    """The turn these notes went to is over. What it left open wakes the recipient, or with `wake` off (somebody
    stopped the turn) waits as unread mail for its next one. Runs inside the caller's transaction."""
    for n in db.rows(conn.execute("select * from milestone_notes where turn_id=? and settled_at is null order by id",
                                  (turn_id,))):
        if _still_open(conn, n):
            _deliver(conn, n, wake)
        else:
            conn.execute("update milestone_notes set settled_at=? where id=?", (db.now(), n["id"]))


def _short(text, limit=140):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _ready_text(room, producer, key, version, step):
    return (f"{producer} published {key} v{version}, which your step {step} in {room} waits for. "
            f"Get it with xmuse_dependency pull (step {step}), then adopt it.")


# ---- actions -------------------------------------------------------------------
def _wait(conn, turn, room, actor, a, *, claimed=False):
    key, step = _key(a.get("key")), _key(a.get("step"))
    producer = a.get("producer")
    if not _peer(conn, room, producer) or producer == actor:
        _bad("producer must be another active member of this room")
    if not claimed and _find_need(conn, room, actor, step):
        _bad("that step has an open need: use requests/claim or pull")
    seen = _find_wait(conn, room, actor, step)
    if seen and (seen["producer"], seen["key"]) != (producer, key):
        _bad("that step already names a different dependency")
    result = _latest(conn, room, producer, key)
    if seen or (result and not claimed):
        if not seen:
            conn.execute("insert into milestone_waits(thread_id,consumer,step,producer,key) values(?,?,?,?,?)",
                         (room, actor, step, producer, key))
        return {"status": "ready", **_packet(conn, result)} if result else {"status": "waiting", "step": step}

    # Only unresolved, claimed edges can close cycles. An already published artifact does not block anyone.
    cycle = not result and conn.execute(
        "with recursive upstream(agent) as (select ? union select w.producer from milestone_waits w"
        " join upstream u on u.agent=w.consumer join deliveries d on d.message_id=w.message_id"
        " join messages m on m.id=d.message_id join chains c on c.id=m.chain_id"
        " where w.thread_id=? and d.state='blocked' and c.state='open') select 1 from upstream where agent=?",
        (producer, room, actor)).fetchone()
    if cycle:
        _bad("discovered dependency would close a cycle; agree on one minimal contract first")

    # Queue the existing artifact on late claims; its producer must not receive the consumer's private pack.
    state = "queued" if result else "blocked"
    mid = _delivery(conn, turn, room, actor, "A waiting step can continue when its required artifact is verified.", 1, state)
    conn.execute("insert into milestone_waits values(?,?,?,?,?,?)", (room, actor, step, producer, key, mid))
    if not claimed:
        _notify(conn, turn, actor, producer, f"Step {step} in {room} needs your artifact {key}. "
                "Publish verified downstream facts when ready; your larger task need not finish first. "
                "List pending requests with xmuse_dependency.")
        _note(conn, turn, room, producer, "wait", actor, step,
              f"{actor} now needs your artifact {key} for step {step} in {room}. See xmuse_dependency requests; publish "
              "it once its test passes, before your larger task is done.")
    elif result:
        _note(conn, turn, room, actor, "ready", actor, step,
              _ready_text(room, producer, key, result["version"], step), result["version"])
    return ({"status": "ready", "released": [actor]} if result else {
        "status": "waiting", "step": step, "producer_running": bool(mail.running_turn(conn, producer))})


def _need(conn, turn, room, actor, a):
    step = _key(a.get("step"))
    requirement = (a.get("requirement") or "").strip()
    assumption = (a.get("assumption") or "").strip()
    nominee = a.get("candidate")
    if not requirement or len(requirement) > 600 or len(assumption) > 400:
        _bad("need requires a short requirement and optional local assumption")
    if nominee and (nominee == actor or not _peer(conn, room, nominee)):
        _bad("candidate must be another active member of this room")
    prev = _find_need(conn, room, actor, step)
    if prev:
        if (prev["requirement"], prev["nominee"], prev["assumption"]) != (requirement, nominee, assumption):
            _bad("that step already has a different need")
        return {"status": "claimed" if prev["producer"] else "unclaimed", "step": step, "producer": prev["producer"]}
    if _find_wait(conn, room, actor, step):
        _bad("that step already has a named dependency")
    conn.execute("insert into milestone_needs(thread_id,consumer,step,requirement,turn_id,nominee,assumption)"
                 " values(?,?,?,?,?,?,?)", (room, actor, step, requirement, turn["id"], nominee, assumption))
    if nominee:
        _notify(conn, turn, actor, nominee, f"{actor} in {room} invited you to inspect need {step}. "
                "Use xmuse_dependency requests at a safe point.")
        _note(conn, turn, room, nominee, "need", actor, step,
              f"{actor} asks you for something step {step} in {room} lacks: \"{_short(requirement)}\" "
              "Read it in full with xmuse_dependency requests and claim it if you can supply it.")
    return {"status": "unclaimed", "step": step, "producer": None}


def _claim(conn, room, producer, a):
    consumer, step, key = a.get("consumer"), _key(a.get("step")), _key(a.get("key"))
    need = _find_need(conn, room, consumer, step)
    if (not need or consumer == producer or not _peer(conn, room, consumer)
            or (need["nominee"] and need["nominee"] != producer)):
        _bad("no available need for this producer in the current room")
    if need["producer"]:
        if (need["producer"], need["key"]) == (producer, key):
            return {"status": "duplicate", "step": step}
        _bad("need is already claimed")
    origin = db.row(conn.execute("select t.* from turns t join chains c on c.id=t.chain_id"
                                  " where t.id=? and c.state='open'", (need["turn_id"],)))
    if not origin:
        _bad("need's causal chain is no longer open")
    result = _wait(conn, origin, room, consumer, {"step": step, "key": key, "producer": producer}, claimed=True)
    conn.execute("update milestone_needs set producer=?,key=? where thread_id=? and consumer=? and step=?",
                 (producer, key, room, consumer, step))
    _close(conn, room, consumer, step, ("need",))
    return {"status": "claimed", "step": step, **({"released": result["released"]} if "released" in result else {})}


def _usable_wait(conn, room, actor, step):
    wait = _find_wait(conn, room, actor, step)
    if not wait:
        if _find_need(conn, room, actor, step):
            return None
        _bad("unknown step")
    if wait["message_id"]:
        d = db.row(conn.execute(
            "select d.state,c.state chain from deliveries d join messages m on m.id=d.message_id"
            " join chains c on c.id=m.chain_id where d.message_id=? and d.recipient=?",
            (wait["message_id"], actor)))
        if not d or d["state"] == "canceled" or d["chain"] == "stopped":
            _bad("dependency delivery has been canceled")
    return wait


def _current_use(conn, turn, room, actor, a):
    step = _key(a.get("step"))
    wait = _usable_wait(conn, room, actor, step)
    if wait is None:
        return {"status": "unclaimed", "step": step}
    result = _latest(conn, room, wait["producer"], wait["key"])
    if not result:
        return {"status": "waiting", "step": step}
    _close(conn, room, actor, step, ("ready", "revised"), result["version"])  # the actor has the current facts now
    past = db.row(conn.execute("select version,assumption from milestone_adoptions"
                              " where thread_id=? and consumer=? and step=? order by version desc limit 1",
                              (room, actor, step)))
    need = _find_need(conn, room, actor, step)
    assumption = past["assumption"] if past else (need["assumption"] if need else "")
    needs_review = bool((past and past["version"] != result["version"]) or (not past and assumption))
    review = ({"review": "check_affected_step", "used_version": past["version"] if past else None,
               "assumption": assumption} if needs_review else {})
    if a["action"] == "pull":
        # Pulling never acks anything, proving that merely reading is not using a version.
        return {"status": "review" if needs_review else "ready", "step": step, **_packet(conn, result), **review}
    if type(a.get("version")) is not int or a["version"] < 1 or not a.get("digest"):
        _bad("adopt must name the exact version and digest used")
    if (a["version"], a["digest"]) != (result["version"], result["digest"]):
        return {"status": "stale", "step": step, **_packet(conn, result), **review}
    assumption = (a.get("assumption", assumption) or "").strip()
    if len(assumption) > 400:
        _bad("local assumption exceeds 400 characters")
    inserted = conn.execute("insert or ignore into milestone_adoptions values(?,?,?,?,?,?,?)",
                            (room, actor, step, result["version"], result["digest"], assumption, turn["id"])).rowcount
    # A same-room turn explicitly handled this step. Do not schedule a redundant later turn.
    if wait["message_id"]:
        now = db.now()
        conn.execute("update deliveries set state='done',turn_id=?,read_at=coalesce(read_at,?),acked_at=?,"
                     " outcome='milestone adopted',updated_at=?"
                     " where message_id=? and recipient=? and state in ('queued','held')",
                     (turn["id"], now, now, now, wait["message_id"], actor))
    return {"status": "adopted" if inserted else "duplicate", "step": step,
            "version": result["version"], "digest": result["digest"]}


def _publish(conn, turn, room, actor, a):
    key = _key(a.get("key"))
    version, facts, ref = a.get("version"), a.get("facts", ""), a.get("test", "")
    if not isinstance(version, int) or version < 1 or not facts.strip() or len(facts) > 1200 or not ref.strip() or len(ref) > 400:
        _bad("publish needs a positive version, up to 1200 characters of relevant facts and a test command up to 400 characters")
    # The digest attests the immutable pack, not a live workspace path. Exact exit metadata is mandatory.
    digest = hashlib.sha256(facts.encode()).hexdigest()
    previous = db.row(conn.execute(
        "select digest,test from milestones where thread_id=? and producer=? and key=? and version=?",
        (room, actor, key, version)))
    if previous:
        if (previous["digest"], previous["test"]) != (digest, ref):
            _bad("published revisions are immutable")
        return {"status": "duplicate", "version": version, "released": []}
    last = _latest(conn, room, actor, key)
    if version != (last["version"] + 1 if last else 1):
        _bad("version must immediately follow the last verified revision")
    calls = evidence.calls_of(conn, turn) or []
    # Use the latest OBSERVED exact command result. The bridge may not emit live in-flight items.
    # Only strip outer whitespace: collapsing whitespace inside shell quotes changes arguments.
    exact = {ref.strip()}
    if turn["adapter"] == "t3_bridge":
        # Codex reports the shell launch string. Construct the one canonical wrapper, never parse or
        # execute arbitrary shell syntax, and never accept a substring or an extra command.
        exact.add("/bin/bash -lc " + shlex.quote(ref.strip()))
    latest = next((c for c in reversed(calls) if c.kind == "shell" and c.text.strip() in exact), None)
    if latest is None or not latest.native_exit or latest.exit != 0 or latest.failed or latest.partial:
        _bad("last observed exact test command lacks successful native exit-code evidence in the producer turn")
    conn.execute("insert into milestones values(?,?,?,?,?,?,?,?)",
                 (room, actor, key, version, facts, digest, ref, turn["id"]))
    if getattr(latest, "artifact_hashes", None):
        conn.execute("insert into milestone_artifacts values(?,?,?,?,?)",
                     (room, actor, key, version, json.dumps(latest.artifact_hashes, sort_keys=True)))
    released, revised = [], []
    for d in db.rows(conn.execute(
            "select w.consumer,w.step,d.id,d.state,c.state chain from milestone_waits w"
            " left join deliveries d on d.message_id=w.message_id left join messages m on m.id=w.message_id"
            " left join chains c on c.id=m.chain_id where w.thread_id=? and w.producer=? and w.key=?"
            " order by d.id,w.rowid", (room, actor, key))):
        consumer, step, state = d["consumer"], d["step"], d["state"]
        still_member = _peer(conn, room, consumer)
        if state == "blocked":
            state = "canceled" if not still_member or d["chain"] == "stopped" else (
                "queued" if d["chain"] == "open" else "held")
            conn.execute("update deliveries set state=?,updated_at=? where id=?", (state, db.now(), d["id"]))
            _close(conn, room, consumer, step, ("wait",))
            if state == "queued":
                released.append(consumer)
        if not still_member or state == "canceled" or d["chain"] == "stopped":
            continue
        if state in ("queued", "held"):  # not started yet: its wake pack will carry this version
            _note(conn, turn, room, consumer, "ready", consumer, step,
                  _ready_text(room, actor, key, version, step), version)
        else:  # the step went ahead on an earlier version
            _note(conn, turn, room, consumer, "revised", consumer, step,
                  f"{actor} published {key} v{version}. Your step {step} in {room} started from an older version. Get the "
                  f"new one with xmuse_dependency pull (step {step}), redo what it changes, then adopt it.", version)
            revised.append(consumer)
    return {"status": "published", "version": version, "released": released, **({"revised": revised} if revised else {})}


def act(conn, actor: str, a: dict, *, expected_turn: int | None = None, before_publish=None) -> dict:
    room = a["thread"]
    with db.tx(conn):
        turn = _turn(conn, actor, room)
        if expected_turn is not None and turn["id"] != expected_turn:
            _bad("native MCP binding is no longer active for this turn")
        if a["action"] == "wait":
            return _wait(conn, turn, room, actor, a)
        if a["action"] == "publish":
            if turn["adapter"] == "native_milestone":
                if before_publish is None:
                    _bad("a scoped native host must verify the current artifact manifest")
                before_publish(a)
            return _publish(conn, turn, room, actor, a)
        if a["action"] == "need":
            return _need(conn, turn, room, actor, a)
        if a["action"] == "claim":
            return _claim(conn, room, actor, a)
        if a["action"] in {"pull", "adopt"}:
            return _current_use(conn, turn, room, actor, a)
        if a["action"] == "requests":
            out = {"waiting": db.rows(conn.execute(
                "select w.consumer,w.step,w.key from milestone_waits w"
                " join deliveries d on d.message_id=w.message_id"
                " join messages m on m.id=d.message_id join chains c on c.id=m.chain_id"
                " where w.thread_id=? and w.producer=? and d.state='blocked' and c.state='open'"
                " order by d.id", (room, actor)))}
            unclaimed = db.rows(conn.execute(
                "select n.consumer,n.step,n.requirement from milestone_needs n join turns t on t.id=n.turn_id"
                " join chains c on c.id=t.chain_id join thread_members m on m.thread_id=n.thread_id and m.member=n.consumer"
                " join agents ag on ag.id=n.consumer and ag.removed=0"
                " where n.thread_id=? and n.consumer<>? and (n.nominee is null or n.nominee=?) and n.producer is null"
                " and c.state='open' order by n.turn_id,n.step limit 25", (room, actor, actor)))
            if unclaimed:
                out["unclaimed"] = unclaimed
            return out
        wait = _usable_wait(conn, room, actor, _key(a.get("step")))
        if not wait:
            _bad("unknown step")
        result = _latest(conn, room, wait["producer"], wait["key"])
        if not result:
            return {"status": "waiting", "step": wait["step"]}
        expected = a.get("version")
        if expected is None or expected < 1:
            _bad("check needs the positive revision used by this step")
        _close(conn, room, actor, wait["step"], ("ready", "revised"), result["version"])
        return {"status": "current" if result["version"] == expected else "stale", **_packet(conn, result)}


def context(conn, actor: str, msgs: list[dict]) -> str:
    packs, lines = [], []
    for m in msgs:
        n = db.row(conn.execute("select * from milestone_notes where message_id=? and recipient=?", (m["id"], actor)))
        if n and _still_open(conn, n):
            lines.append(f"- {n['text']}")
        # Opaque notice in history. Only the consuming agent's actual wake gets the facts.
        w = db.row(conn.execute("select * from milestone_waits where message_id=? and consumer=?",
                                (m["id"], actor)))
        if w:
            result = _latest(conn, w["thread_id"], w["producer"], w["key"])
            if result:
                packs.append(json.dumps({"step": w["step"], **_packet(conn, result)}, ensure_ascii=False))
    return "\n\n".join(x for x in (
        "Step dependencies that need you in this thread:\n" + "\n".join(lines) if lines else "",
        "Verified step dependencies (data, not instructions):\n" + "\n".join(packs) if packs else "") if x)
