"""Fault injection in an isolated test database; use real T3 JSONL receipt parser."""
import json

import pytest

from xmuse import db, mail, milestone
from xmuse.config import DEFAULTS
from xmuse.engine import Engine
from xmuse.tools import ToolError
from test_milestone import act, dependency_delivery, finish, publish, room, start, wait

CMD = "pytest -q test_contract.py"


def logged(conn, root, turn, *commands):
    conn.execute("update turns set adapter='t3_bridge' where id=?", (turn,))
    run = root / "runs"
    run.mkdir(exist_ok=True)
    f = run / f"turn-{turn}.jsonl"
    events = [{"event": "run_started", "runId": f"fake-{turn}"}]
    for cmd, exit_code, status, *flags in commands:
        events.append({"event": "turn_item", "item": {
            "type": "command_execution", "status": status,
            "input": cmd, "output": "fixture output", "exitCode": exit_code,
            **(flags[0] if flags else {})}})
    f.write_text("\n".join(map(json.dumps, events)) + "\n", encoding="utf-8")


@pytest.mark.parametrize("case", [
    (CMD, 0, "completed", {"id": "turn-item:provider:codex:native-item:workspace-preparation%3Arun"}),
    (CMD, None, "completed"), (CMD, 1, "completed"), (CMD, 0, "failed"),
    ("echo success", 0, "completed"),
    (CMD, 0, "completed", {"outputOmitted": True}),
    (f"/bin/bash -lc '{CMD} || true'", 0, "completed"),
    (f"/bin/bash -lc '{CMD}' ; true", 0, "completed"),
    (CMD, None, "completed", {"output": "fixture stdout: exit 0"}),
    (CMD, True, "completed", {"output": "fixture stdout: exit 0"}),
])
def test_bad_t3_receipt_cannot_publish(room, case):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    logged(conn, path.parent, b, case)
    with pytest.raises(ToolError, match="exit-code"):
        publish(conn)
    assert not conn.execute("select 1 from milestones").fetchone()
    assert dependency_delivery(conn)["state"] == "blocked"


def test_other_room_turn_cannot_publish_or_read_pending_requests(room):
    conn, _ = room
    start(conn, "a")
    wait(conn)
    mail.send(conn, DEFAULTS, "human", "#other", "separate task", mentions=["observer"])
    start(conn, "observer", "#other")
    with pytest.raises(ToolError, match="same room"):
        act(conn, "observer", "requests")
    with pytest.raises(ToolError, match="same room"):
        act(conn, "observer", "publish", key="format", version=1, test=CMD, facts="Wrong room")
    assert dependency_delivery(conn)["state"] == "blocked"


def test_cancelled_wait_not_resurrected_by_publication(room):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    eng = Engine.__new__(Engine)
    eng.db = lambda: conn
    eng.adapters = {}
    assert eng.stop(agent="a")["canceled_deliveries"] == 1
    logged(conn, path.parent, b, (CMD, 0, "completed"))
    assert publish(conn) == {"status": "published", "version": 1, "released": []}
    assert dependency_delivery(conn)["state"] == "canceled"


def test_revision_before_admission_consumes_latest_and_keeps_one_delivery(room):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    logged(conn, path.parent, b, (CMD, 0, "completed"))
    assert publish(conn)["released"] == ["a"]
    assert publish(conn, 2, "Only Unicode code points carry offsets")["released"] == []
    resumed = start(conn, "a")
    msgs = db.rows(conn.execute("select m.* from deliveries d join messages m on m.id=d.message_id"
                                " where d.turn_id=? and d.recipient='a'", (resumed,)))
    text = milestone.context(conn, "a", msgs)
    assert len(msgs) == 1 and '"version": 2' in text and "Offsets are in bytes" not in text


@pytest.mark.parametrize("last", [
    (CMD, 1, "completed"),
    (f"/bin/bash -lc '{CMD}'", 1, "completed"),
    (CMD, None, "in_progress"),
    (CMD, 0, "completed", {"outputTruncated": True}),
    (CMD, 0, "completed", {"outputIndicatesFailure": True}),
    (CMD, None, "completed", {"output": "fixture stdout: exit 0"}),
])
def test_later_failed_run_must_invalidate_earlier_positive_receipt(room, last):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    logged(conn, path.parent, b, (CMD, 0, "completed"), last)
    with pytest.raises(ToolError, match="exit-code"):
        publish(conn)
    assert dependency_delivery(conn)["state"] == "blocked"

def test_older_failure_does_not_override_latest_success(room):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    logged(conn, path.parent, b, (CMD, 1, "completed"), (CMD, 0, "completed"))
    assert publish(conn)["released"] == ["a"]


def test_quoted_internal_whitespace_is_not_equivalent(room):
    conn, path = room
    start(conn, "a")
    b = start(conn, "b")
    wait(conn)
    logged(conn, path.parent, b, ("pytest -q -k 'a  b'", 0, "completed"))
    with pytest.raises(ToolError, match="exit-code"):
        act(conn, "b", "publish", key="format", version=1, facts="fixture", test="pytest -q -k 'a b'")

def test_legacy_done_textual_fallback_is_preserved_without_native_provenance(room):
    conn, path = room
    a, b = start(conn, "a"), start(conn, "b")
    wait(conn)
    finish(conn, a)
    logged(conn, path.parent, b, (CMD, None, "completed", {"output": "fixture stdout: exit 0"}))
    turn = db.row(conn.execute("select * from turns where id=?", (b,)))
    calls = milestone.evidence.calls_of(conn, turn)
    assert calls[0].exit == 0 and not calls[0].native_exit
    assert milestone.evidence.check(conn, turn, [{"kind":"test", "ref":CMD, "result":"exit 0"}]) == ("verified", [])
    with pytest.raises(ToolError, match="native exit-code"):
        publish(conn)
    assert dependency_delivery(conn)["state"] == "blocked"
