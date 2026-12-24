"""Dependency notes: what one member finds out reaches another inside its running turn, else as an ordinary wake."""
import json

import pytest

from xmuse import db, mail, milestone, wakepack
from xmuse.adapters import t3
from xmuse.config import DEFAULTS
from test_milestone import act, dependency_delivery, finish, publish, publishable, room, start, wait  # noqa: F401
from test_open_milestone import claim, need
from test_t3_engine import calls, plan, t3_make


def notes(conn, *, open_only=False):
    return [(n["recipient"], n["kind"], n["version"], n["turn_id"]) for n in db.rows(conn.execute(
        "select * from milestone_notes" + (" where settled_at is null" if open_only else "") + " order by id"))]


def woken(conn, who):
    """The notes that wait to wake `who`."""
    return [r[0] for r in conn.execute(
        "select n.kind from milestone_notes n join deliveries d on d.message_id=n.message_id"
        " where d.recipient=? and d.state='queued' and d.wake=1 order by n.id", (who,))]


def end(conn, tid, **kw):
    finish(conn, tid)
    milestone.settle(conn, tid, **kw)


def pack_of(conn, who):
    msgs = db.rows(conn.execute("select m.* from messages m join deliveries d on d.message_id=m.id"
                                " where d.recipient=? and d.state='queued' and d.wake=1", (who,)))
    return wakepack.render(conn, {**DEFAULTS, "milestones": True},
                           db.row(conn.execute("select * from agents where id=?", (who,))), msgs, None, "/tmp").text


# ---- a need or a wait ------------------------------------------------------------
def test_a_need_is_said_into_the_candidates_running_turn(room):
    conn, _ = room
    start(conn, "a")
    b = start(conn, "b")
    need(conn, candidate="b")
    [note] = milestone.unsaid(conn)
    assert (note["recipient"], note["kind"], note["turn_id"]) == ("b", "need", b)
    for part in ("a asks you", "step persist in #x", "Which units should the cursor persist?",
                 "xmuse_dependency requests"):
        assert part in note["text"]
    assert woken(conn, "b") == []
    claim(conn)
    assert milestone.unsaid(conn) == [] and notes(conn, open_only=True) == []
    end(conn, b)
    assert woken(conn, "b") == []  # it acted on the note: nothing left to wake it for


def test_a_long_requirement_is_one_short_line(room):
    conn, _ = room
    start(conn, "a")
    start(conn, "b")
    act(conn, "a", "need", step="persist", requirement="first line\n/second " + "x" * 400, candidate="b")
    [note] = milestone.unsaid(conn)
    assert "\n" not in note["text"] and len(note["text"]) < 360 and "first line /second" in note["text"]


def test_a_need_without_a_candidate_tells_nobody(room):
    conn, _ = room
    start(conn, "a")
    start(conn, "b")
    need(conn)
    assert notes(conn) == []


def test_a_need_wakes_a_candidate_that_is_not_running(room):
    conn, _ = room
    a = start(conn, "a")
    finish(conn, start(conn, "b"))
    need(conn, candidate="b")
    assert milestone.unsaid(conn) == [] and woken(conn, "b") == ["need"]
    # the room sees that something waits for b, only b's wake pack says what
    assert "cursor persist" not in str(mail.thread(conn, "observer", "#x")["messages"])
    assert "Which units should the cursor persist?" in pack_of(conn, "b")
    b2 = start(conn, "b")
    assert conn.execute("select count(distinct chain_id) from turns where id in (?,?)", (a, b2)).fetchone()[0] == 1
    assert claim(conn)["status"] == "claimed"  # woken in the room, so it can act there


def test_a_candidate_running_elsewhere_is_woken_in_the_room_afterwards(room):
    conn, _ = room
    start(conn, "a")
    finish(conn, start(conn, "b"))
    mail.send(conn, DEFAULTS, "human", "#other", "unrelated", mentions=["b"])
    start(conn, "b", "#other")
    need(conn, candidate="b")
    assert milestone.unsaid(conn) == [] and woken(conn, "b") == ["need"]


def test_an_ignored_need_wakes_the_candidate_when_its_turn_ends(room):
    conn, _ = room
    start(conn, "a")
    b = start(conn, "b")
    need(conn, candidate="b")
    end(conn, b)
    assert woken(conn, "b") == ["need"]
    end(conn, b)
    assert woken(conn, "b") == ["need"]  # once
    start(conn, "b")
    claim(conn)
    assert notes(conn, open_only=True) == []


def test_a_stopped_turn_leaves_the_need_unread_but_does_not_wake(room):
    conn, _ = room
    start(conn, "a")
    b = start(conn, "b")
    need(conn, candidate="b")
    end(conn, b, wake=False)
    assert woken(conn, "b") == []
    assert conn.execute("select d.state,d.read_at from deliveries d join milestone_notes n on n.message_id=d.message_id"
                        ).fetchone()[:] == ("passive", None)


def test_a_stopped_chain_drops_its_need(room):
    conn, _ = room
    a = start(conn, "a")
    b = start(conn, "b")
    need(conn, candidate="b")
    conn.execute("update chains set state='stopped' where id=(select chain_id from turns where id=?)", (a,))
    end(conn, b)
    assert woken(conn, "b") == []


def test_a_wait_tells_the_named_producer_and_ends_with_its_publish(room, monkeypatch):
    conn, _ = room
    start(conn, "a")
    b = start(conn, "b")
    wait(conn)
    wait(conn)
    [note] = milestone.unsaid(conn)
    assert (note["recipient"], note["kind"]) == ("b", "wait") and "your artifact format" in note["text"]
    publishable(monkeypatch, b)
    publish(conn)
    assert [n[:3] for n in notes(conn, open_only=True)] == [("a", "ready", 1)]
    end(conn, b)
    assert woken(conn, "b") == []


# ---- a publish -------------------------------------------------------------------
def test_a_publish_is_said_into_the_consumers_running_turn_and_its_wake_stays(room, monkeypatch):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    publishable(monkeypatch, b)
    assert publish(conn) == {"status": "published", "version": 1, "released": ["a"]}
    [note] = [n for n in milestone.unsaid(conn) if n["recipient"] == "a"]
    assert (note["kind"], note["turn_id"]) == ("ready", a)
    assert "format v1" in note["text"] and "pull" in note["text"] and "Offsets" not in note["text"]
    end(conn, a)  # it never read the note: the step's own delivery wakes it, and only that one
    assert dependency_delivery(conn)["state"] == "queued"
    assert woken(conn, "a") == []


def test_a_consumer_that_pulls_and_adopts_in_its_turn_is_not_woken_again(room, monkeypatch):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    publishable(monkeypatch, b)
    publish(conn)
    read = act(conn, "a", "pull", step="integration")
    assert notes(conn, open_only=True) == []
    act(conn, "a", "adopt", step="integration", version=1, digest=read["digest"])
    end(conn, a)
    assert dependency_delivery(conn)["state"] == "done" and woken(conn, "a") == []


def test_a_claim_of_a_published_artifact_reaches_the_running_consumer(room, monkeypatch):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    need(conn)
    publishable(monkeypatch, b)
    publish(conn)
    claim(conn)
    assert notes(conn, open_only=True) == [("a", "ready", 1, a)]


# ---- a revision after the step went ahead ------------------------------------------
@pytest.fixture
def adopted(room, monkeypatch):
    """a works on v1 of b's artifact in its running turn."""
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    publishable(monkeypatch, b)
    publish(conn)
    read = act(conn, "a", "pull", step="integration")
    act(conn, "a", "adopt", step="integration", version=1, digest=read["digest"])
    return conn, a, b


def test_a_revision_is_said_to_the_consumer_that_works_on_the_old_one(adopted):
    conn, a, _ = adopted
    assert publish(conn, 2, "Offsets are UTF-16 units") == {
        "status": "published", "version": 2, "released": [], "revised": ["a"]}
    assert publish(conn, 2, "Offsets are UTF-16 units")["status"] == "duplicate"
    [note] = [n for n in milestone.unsaid(conn) if n["recipient"] == "a"]
    assert (note["kind"], note["version"], note["turn_id"]) == ("revised", 2, a)
    assert "format v2" in note["text"] and "older version" in note["text"] and "UTF-16" not in note["text"]
    assert act(conn, "a", "pull", step="integration")["version"] == 2
    end(conn, a)
    assert woken(conn, "a") == []


def test_a_revision_the_turn_did_not_read_wakes_the_consumer(adopted):
    conn, a, _ = adopted
    publish(conn, 2, "Offsets are UTF-16 units")
    end(conn, a)
    assert woken(conn, "a") == ["revised"]
    assert "format v2" in pack_of(conn, "a")
    start(conn, "a")
    assert act(conn, "a", "check", step="integration", version=1)["status"] == "stale"
    assert notes(conn, open_only=True) == []


def test_a_revision_wakes_a_consumer_that_had_finished_and_only_for_the_newest(adopted):
    conn, a, _ = adopted
    end(conn, a)
    publish(conn, 2, "Offsets are UTF-16 units")
    assert woken(conn, "a") == ["revised"]
    publish(conn, 3, "Offsets are code points")
    assert woken(conn, "a") == ["revised"]
    text = pack_of(conn, "a")
    assert "format v3" in text and "format v2" not in text


def test_a_revision_before_the_step_started_adds_no_second_wake(room, monkeypatch):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    end(conn, a)
    publishable(monkeypatch, b)
    publish(conn)
    assert "revised" not in publish(conn, 2, "Offsets are UTF-16 units")
    assert woken(conn, "a") == [] and dependency_delivery(conn)["state"] == "queued"
    assert "UTF-16" in pack_of(conn, "a")  # its wake carries the newest facts


# ---- the engine and the T3 bridge ----------------------------------------------------
def together(make, tmp_path, *, bridge_notes=True, **cfg):
    """a and b both run in #x on T3; b's bridge call lasts long enough to be spoken to."""
    h = t3_make(make, tmp_path, agents=(("a", "t3"), ("b", "t3")), milestones=True, **cfg)
    if not bridge_notes:  # a bridge from before notes: the same script without the module beside it
        old = tmp_path / "old-bridge"
        old.mkdir()
        (old / "bridge.py").write_text((t3_bridge()).read_text())
        h.hub.cfg["t3"]["bridge"] = str(old / "bridge.py")
    return h


def t3_bridge():
    from test_t3_engine import FAKE
    return FAKE


def said(h):
    return [c for c in calls(h) if c.get("action") == "note"]


def ask(h, sleep=1.5, **b_step):
    """b works; then a wakes and names b as the candidate of a need."""
    plan(h, {"sleep": sleep, **b_step},
         {"state": str(h.state), "as": "a", "calls": [["xmuse_dependency", {
             "action": "need", "thread": "#x", "step": "persist", "requirement": "Which unit?", "candidate": "b"}]]})
    h.send("#x", "write the parser", mentions=["b"])
    h.wait(lambda: len(calls(h)) == 1, what="b's turn")
    h.send("#x", "write the cursor", mentions=["a"])


def test_the_hub_says_the_need_into_the_running_t3_turn(make, tmp_path):
    h = together(make, tmp_path)
    ask(h)
    h.wait(lambda: said(h), what="the note")
    [note] = said(h)
    uid = t3.room_uid(h.state)
    b_turn = h.q("select * from turns where agent_id='b'")[0]
    assert b_turn["state"] == "running"
    assert (note["turnMessageId"], note["messageId"], note["commandId"]) == (
        f"xmuse-{uid}-turn-{b_turn['id']}", f"xmuse-{uid}-note-1", f"xmuse:{uid}:note:1")
    assert note["threadId"] == calls(h)[0]["threadIdForNew"]
    assert note["text"].startswith("[xmuse] a asks you") and "Which unit?" in note["text"]
    assert "Your current task goes on." in note["text"]
    h.wait_quiet()
    # b's (fake) turn did not act on it, so b was woken for it once, in the room
    assert [t["state"] for t in h.turns() if t["agent_id"] == "b"] == ["succeeded", "succeeded"]
    assert "Which unit?" in calls(h)[-1]["text"] and len(said(h)) == 1


@pytest.mark.parametrize("how", ["refused", "old bridge", "switched off"])
def test_a_note_that_cannot_be_said_is_delivered_after_the_turn(make, tmp_path, how):
    h = together(make, tmp_path, bridge_notes=how != "old bridge",
                 **({"interject": False} if how == "switched off" else {}))
    if how == "refused":
        (h.home / "fake-t3").mkdir(parents=True, exist_ok=True)
        (h.home / "fake-t3" / "note-result.json").write_text(json.dumps({"ok": False, "error": "the turn is over"}))
    ask(h)
    h.wait(lambda: h.q("select 1 from milestone_notes"), what="the note row")
    h.wait_quiet()
    [row] = h.q("select * from milestone_notes")
    assert (row["error"], len(said(h))) == {
        "refused": ("the turn is over", 1), "old bridge": ("this T3 bridge cannot say notes", 0),
        "switched off": (None, 0)}[how]
    assert [t["state"] for t in h.turns() if t["agent_id"] == "b"] == ["succeeded", "succeeded"]
    assert "Which unit?" in calls(h)[-1]["text"]


def test_a_member_stopped_by_hand_is_not_woken_by_its_note(make, tmp_path):
    h = together(make, tmp_path)
    ask(h, sleep=20)
    h.wait(lambda: said(h), what="the note")
    h.wait(lambda: not h.q("select 1 from turns where agent_id='a' and state='running'"), what="a's turn")
    b_turn = h.q("select id from turns where agent_id='b'")[0]["id"]
    h.hub.engine.call(lambda: h.hub.engine.interrupt_turns([b_turn]))
    h.wait_quiet()
    assert [t["state"] for t in h.turns() if t["agent_id"] == "b"] == ["interrupted"]
