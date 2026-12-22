"""Trust, routing and scoped native transport decisions, without live providers."""
from hashlib import sha256
import subprocess
import sys

import pytest

from xmuse import db, mail, milestone
from xmuse.config import DEFAULTS
from xmuse.native_milestone import Binding
from xmuse.tools import ToolError
from test_milestone import act, finish, publish, publishable, room, start


def count_queued(conn):
    return [(r[0], r[1]) for r in conn.execute(
        "select recipient,state from deliveries where wake=1 and state in ('queued','blocked') order by id")]


def need(conn, *, candidate=None):
    return act(conn, "a", "need", step="persist", requirement="Which units should the cursor persist?",
               assumption="Use row count as a reversible assumption.", **({"candidate": candidate} if candidate else {}))


def claim(conn, producer="b"):
    return act(conn, producer, "claim", consumer="a", step="persist", key="format")


def test_open_need_no_wake_scope_first_claim_and_durable_adoption(room, monkeypatch):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    assert need(conn)["status"] == "unclaimed"
    assert need(conn)["status"] == "unclaimed"
    assert count_queued(conn) == []
    assert act(conn, "a", "pull", step="persist")["status"] == "unclaimed"
    assert act(conn, "b", "requests")["unclaimed"] == [
        {"consumer": "a", "step": "persist", "requirement": "Which units should the cursor persist?"}]
    assert claim(conn)["status"] == "claimed"
    assert claim(conn)["status"] == "duplicate"
    assert count_queued(conn) == [("a", "blocked")]
    assert act(conn, "a", "pull", step="persist")["status"] == "waiting"

    publishable(monkeypatch, b)
    assert publish(conn)["released"] == ["a"]
    assert publish(conn)["status"] == "duplicate"
    read = act(conn, "a", "pull", step="persist")
    assert read["status"] == "review" and read["used_version"] is None and "row count" in read["assumption"]
    assert (read["version"], read["facts"]) == (1, "Offsets are in bytes")
    assert count_queued(conn) == [("a", "queued")]  # read is not adoption or suppression
    assert act(conn, "a", "adopt", step="persist", version=1, digest="wrong")["status"] == "stale"
    assert act(conn, "a", "adopt", step="persist", version=1, digest=read["digest"],
               assumption="Byte cursor assumed idempotent.")["status"] == "adopted"
    assert act(conn, "a", "adopt", step="persist", version=1, digest=read["digest"])["status"] == "duplicate"
    assert conn.execute("select state from turns where id=?", (b,)).fetchone()[0] == "running"
    assert count_queued(conn) == []  # once adopted in the existing turn, no needless scheduled second turn

    conn.close()
    conn = db.init(path)
    assert conn.execute("select version,turn_id from milestone_adoptions").fetchone()[:] == (1, a)
    assert publish(conn, 2, "Cursor now represents UTF-16 units.")["released"] == []
    revised = act(conn, "a", "pull", step="persist")
    assert (revised["status"], revised["used_version"], revised["version"]) == ("review", 1, 2)
    assert "Byte cursor" in revised["assumption"]
    with pytest.raises(ToolError, match="unknown step"):
        act(conn, "b", "pull", step="persist")
    assert act(conn, "a", "adopt", step="persist", version=1, digest=read["digest"])["status"] == "stale"
    assert act(conn, "a", "adopt", step="persist", version=2, digest=revised["digest"])["status"] == "adopted"
    assert count_queued(conn) == []
    conn.close()


def test_only_agent_nominated_may_claim_and_no_extra_wake(room):
    conn, _ = room
    start(conn, "a")
    start(conn, "b")
    mail.send(conn, DEFAULTS, "human", "#x", "Work on independent docs", mentions=["observer"])
    start(conn, "observer")
    assert need(conn, candidate="b")["status"] == "unclaimed"
    assert act(conn, "observer", "requests") == {"waiting": []}
    with pytest.raises(ToolError, match="no available need"):
        claim(conn, "observer")
    assert act(conn, "b", "requests")["unclaimed"][0]["step"] == "persist"
    assert len([m for m in mail.inbox(conn, "b") if "invited you" in m["body"]]) == 1
    assert count_queued(conn) == []
    assert claim(conn)["status"] == "claimed"


def test_first_claim_is_sticky_and_stopped_or_cross_room_cannot_claim(room):
    conn, _ = room
    a = start(conn, "a")
    b = start(conn, "b")
    need(conn)
    finish(conn, b)
    mail.send(conn, DEFAULTS, "human", "#other", "unrelated", mentions=["b"])
    elsewhere = start(conn, "b", "#other")
    with pytest.raises(ToolError, match="same room"):
        claim(conn)
    finish(conn, elsewhere)
    mail.send(conn, DEFAULTS, "human", "#x", "resume", mentions=["b", "observer"])
    start(conn, "b")
    start(conn, "observer")
    claim(conn)
    with pytest.raises(ToolError, match="already claimed"):
        claim(conn, "observer")
    act(conn, "a", "need", step="other", requirement="Missing artifact")
    conn.execute("update chains set state='stopped' where id=(select chain_id from turns where id=?)", (a,))
    assert not act(conn, "b", "requests").get("unclaimed")
    with pytest.raises(ToolError, match="chain is no longer open"):
        act(conn, "b", "claim", consumer="a", step="other", key="other")


def test_claim_releases_existing_revision_to_original_consumer_even_if_turn_done(room, monkeypatch):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    need(conn)
    finish(conn, a)
    publishable(monkeypatch, b)
    assert publish(conn)["released"] == []
    assert claim(conn) == {"status": "claimed", "step": "persist", "released": ["a"]}
    a2 = start(conn, "a")
    assert act(conn, "a", "pull", step="persist")["version"] == 1
    assert conn.execute("select count(distinct chain_id) from turns where id in (?,?)",
                        (a, a2)).fetchone()[0] == 1


def test_known_wait_still_works_and_cyclic_claim_does_not_mutate(room):
    conn, _ = room
    start(conn, "a")
    start(conn, "b")
    need(conn)
    act(conn, "b", "wait", producer="a", step="manifest", key="wire")
    with pytest.raises(ToolError, match="cycle"):
        claim(conn)
    assert conn.execute("select producer from milestone_needs").fetchone()[0] is None
    assert count_queued(conn) == [("b", "blocked")]


def test_scoped_native_boundary_rejects_stale_receipt_and_publishes_real_verification(room, tmp_path):
    conn, _ = room
    a, b = start(conn, "a"), start(conn, "b")
    conn.execute("update turns set adapter='native_milestone' where id in (?,?)", (a, b))
    cfg = {**DEFAULTS, "milestones": True}
    fixture = tmp_path / "cursor.txt"
    fixture.write_text("byte-cursor")
    snapshot = lambda: {"cursor.txt": sha256(fixture.read_bytes()).hexdigest()}
    command = "reviewed fixture validator"
    A = Binding(conn, cfg, "a", "#x", a, command, snapshot)
    B = Binding(conn, cfg, "b", "#x", b, command, snapshot)

    def x(who, action, **kw):
        return who.call(dict(action=action, thread="#x", **kw))

    def attempt():
        return x(B, "publish", key="format", version=1, test=command, facts="Cursor counts bytes")

    assert x(A, "need", step="persist", requirement="Cursor units")["status"] == "unclaimed"
    assert x(B, "requests")["unclaimed"][0]["step"] == "persist"
    x(B, "claim", consumer="a", step="persist", key="format")
    with pytest.raises(ToolError, match="current artifacts"):
        attempt()
    # A real low-risk local process exit code, not the text the agent says it saw.
    ok = subprocess.run([sys.executable, "-c",
                         "from pathlib import Path; assert Path('cursor.txt').read_text() == 'byte-cursor'"],
                        cwd=tmp_path, check=False)
    assert ok.returncode == 0
    B.record_result(ok.returncode, complete=True, hashes=snapshot())
    with pytest.raises(ToolError, match="scoped native host"):
        publish(conn, 1, facts="unscoped attempt")
    fixture.write_text("changed after validating")
    with pytest.raises(ToolError, match="current artifacts"):
        attempt()
    fixture.write_text("byte-cursor")
    B.record_result(None, complete=False, hashes={})
    with pytest.raises(ToolError, match="current artifacts"):
        attempt()
    B.record_result(1, complete=True, hashes=snapshot())
    with pytest.raises(ToolError, match="current artifacts"):
        attempt()
    B.record_result(ok.returncode, complete=True, hashes=snapshot())
    assert attempt()["released"] == ["a"]
    pack = x(A, "pull", step="persist")
    assert pack["artifact_hashes"] == snapshot() and pack["turn_id"] == b and pack["test"] == command
    x(A, "adopt", step="persist", version=pack["version"], digest=pack["digest"])
    assert count_queued(conn) == []
    assert attempt()["status"] == "duplicate"
    with pytest.raises(ToolError, match="only serves"):
        A.call(dict(action="requests", thread="#other"))
    finish(conn, a)
    with pytest.raises(ToolError, match="active turn"):
        x(A, "pull", step="persist")
