"""Deterministic local dependency contract. No vendor binary or account."""
from types import SimpleNamespace

import pytest

from xmuse import align, db, evidence, mail, milestone, wakepack
from xmuse.config import DEFAULTS
from xmuse.engine import Engine
from xmuse.tools import ToolError, tools_for, validate


def start(conn, agent, room="#x"):
    msg = conn.execute(
        "select d.id,m.chain_id from deliveries d join messages m on m.id=d.message_id"
        " where d.recipient=? and m.thread_id=? and d.state='queued'", (agent, room)).fetchone()
    assert msg
    turn = conn.execute(
        "insert into turns(agent_id,adapter,chain_id,state,started_at) values(?,'fake',?,'running',?)",
        (agent, msg["chain_id"], db.now())).lastrowid
    conn.execute("update deliveries set state='admitted',turn_id=? where id=?", (turn, msg["id"]))
    return turn


def finish(conn, tid):
    conn.execute("update turns set state='succeeded' where id=?", (tid,))
    conn.execute("update deliveries set state='done' where turn_id=? and state='admitted'", (tid,))


@pytest.fixture
def room(tmp_path):
    path = tmp_path / "hub.db"
    conn = db.init(path)
    for member in ("a", "b", "observer"):
        conn.execute("insert into agents(id,vendor,model,family,token_digest,created_at)"
                     " values(?,'t3','fixture','fixture','fixture',?)", (member, db.now()))
    mail.send(conn, DEFAULTS, "human", "#x", "A integrates; B develops parser", mentions=["a", "b"])
    return conn, path


def act(conn, who, action, **fields):
    args = {"action": action, "thread": "#x", **fields}
    return milestone.act(conn, who, validate("xmuse_dependency", args, tools_for({**DEFAULTS, "milestones": True})))


def wait(conn):
    return act(conn, "a", "wait", step="integration", producer="b", key="format")


def publish(conn, version=1, facts="Offsets are in bytes"):
    return act(conn, "b", "publish", key="format", version=version, facts=facts, test="pytest -q test_contract.py")


def publishable(monkeypatch, b):
    calls = [SimpleNamespace(kind="shell", exit=0, failed=False, partial=False, native_exit=True, text="pytest -q test_contract.py")]
    monkeypatch.setattr(evidence, "calls_of", lambda c, t: calls if t["id"] == b else [])


def dependency_delivery(conn):
    return db.row(conn.execute("select d.* from deliveries d join milestone_waits w on w.message_id=d.message_id"))


def test_verified_intermediate_result_wakes_only_consumer_in_same_chain(room, monkeypatch):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    assert wait(conn)["status"] == wait(conn)["status"] == "waiting"
    assert dependency_delivery(conn)["state"] == "blocked"
    assert act(conn, "b", "requests") == {"waiting": [{"consumer": "a", "step": "integration", "key": "format"}]}
    assert act(conn, "b", "requests")["waiting"]
    assert len([m for m in mail.inbox(conn, "b") if "needs your artifact format" in m["body"]]) == 1
    assert not conn.execute("select 1 from deliveries where state='queued' and wake=1").fetchone()
    assert not align.release(conn)  # normal declarations cannot fulfill specialized waits
    assert dependency_delivery(conn)["state"] == "blocked"
    finish(conn, a)
    with pytest.raises(ToolError, match="exit-code"):
        publish(conn)
    assert dependency_delivery(conn)["state"] == "blocked"
    publishable(monkeypatch, b)
    assert publish(conn) == {"status": "published", "version": 1, "released": ["a"]}
    assert publish(conn)["status"] == "duplicate"
    assert conn.execute("select state from turns where id=?", (b,)).fetchone()[0] == "running"
    assert [(r[0], r[1]) for r in conn.execute("select recipient,wake from deliveries where state='queued'")] == [("a", 1)]
    nxt = start(conn, "a")
    assert conn.execute("select count(distinct chain_id) from turns where id in (?,?)", (a, nxt)).fetchone()[0] == 1
    msgs = db.rows(conn.execute("select m.* from messages m join deliveries d on d.message_id=m.id where d.turn_id=?", (nxt,)))
    pack = wakepack.render(conn, {**DEFAULTS, "milestones": True}, db.row(conn.execute("select * from agents where id='a'")), msgs, None, "/tmp")
    assert '"facts": "Offsets are in bytes"' in pack.text
    assert '"step": "integration"' in pack.text
    assert not milestone.context(conn, "observer", msgs)
    assert "Offsets are in bytes" not in str(mail.thread(conn, "observer", "#x")["messages"])
    assert act(conn, "a", "check", step="integration", version=1)["status"] == "current"
    publish(conn, 2, "Offsets are UTF-16 code units")
    check = act(conn, "a", "check", step="integration", version=1)
    assert (check["status"], check["version"]) == ("stale", 2)
    assert not conn.execute("select 1 from deliveries where state='queued' and wake=1").fetchone()
    with pytest.raises(ToolError, match="immutable"):
        publish(conn, 2, "not version 2")


def test_cycle_detected_without_blocking_unrelated_work(room):
    conn, _ = room
    start(conn, "a")
    start(conn, "b")
    wait(conn)
    with pytest.raises(ToolError, match="cycle"):
        act(conn, "b", "wait", step="parser", producer="a", key="integration")
    assert conn.execute("select count(*) from milestone_waits").fetchone()[0] == 1


def test_restart_requeues_same_single_synthetic_delivery(room, monkeypatch, tmp_path):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    publishable(monkeypatch, b)
    publish(conn)
    finish(conn, b)
    start(conn, "a")
    admitted = dependency_delivery(conn)
    conn.close()
    new = db.init(path)
    Engine(tmp_path, dict(DEFAULTS), lambda: new, {}, tmp_path)
    after = dependency_delivery(new)
    assert (after["id"], after["state"], after["turn_id"]) == (admitted["id"], "queued", None)
    assert milestone.context(new, "a", mail.inbox(new, "a", unread_only=False)).count("Offsets are in bytes") == 1
    new.close()


def test_vendor_tool_surface_requires_explicit_opt_in():
    for cfg in (DEFAULTS, {**DEFAULTS, "milestones": True, "info_layer": "off"}):
        assert not any(t["name"] == "xmuse_dependency" for t in tools_for(cfg))


def test_operator_metadata_is_scoped_and_changes_without_chat_messages(room, monkeypatch):
    from xmuse import room as rooms

    conn, path = room
    cfg = {**DEFAULTS, "milestones": True}
    operator = rooms.Principal("operator", None)
    member = rooms.Principal("member", "observer")
    a, b = start(conn, "a"), start(conn, "b")
    assert rooms.view(conn, cfg, path.parent, operator, 1)["dependencies"] == []
    before = rooms.fingerprint(conn)
    act(conn, "a", "need", step="encode", requirement="internal contract", assumption="private note")
    assert rooms.fingerprint(conn) != before
    assert "dependencies" not in rooms.view(conn, cfg, path.parent, member, 1)
    assert "dependencies" not in rooms.view(conn, DEFAULTS, path.parent, operator, 1)
    assert "dependencies" not in rooms.view(conn, {**cfg, "info_layer": "off"}, path.parent, operator, 1)
    act(conn, "b", "claim", consumer="a", step="encode", key="format")
    assert rooms.dependencies(conn)[0]["status"] == "waiting"
    publishable(monkeypatch, b)
    publish(conn)
    assert rooms.dependencies(conn)[0]["status"] == "ready"
    packet = act(conn, "a", "pull", step="encode")
    act(conn, "a", "adopt", step="encode", version=1, digest=packet["digest"])
    finish(conn, a)
    old = rooms.fingerprint(conn)
    publish(conn, 2, "Sensitive updated facts")
    assert rooms.fingerprint(conn) != old
    result, = rooms.view(conn, cfg, path.parent, operator, 1)["dependencies"]
    assert result["status"] == "review" and result["adopted"] == 1 and result["version"] == 2
    assert not {"assumption", "facts", "test", "requirement"} & result.keys()
