"""No silent stops (T7): a turn that ends with handoffs unreturned notifies the assigner.

Members here are desktop (never run by the hub): handoffs and dones go through the tools, and stall.on_turn_end
is called directly with a fabricated turn row. The engine hook itself is one call in _on_end (covered by the
wake-cost test's neighbors running the full suite)."""
import time

from xmuse import db, stall
from xmuse.adapters.base import TurnEnd

WHY = {k: k for k in ("what", "why", "tradeoff", "open_questions", "next_action")}
KEY_CMD = "cat ~/.local/state/xmuse/sidebar.key"


def team(make, **cfg):
    h = make([("coord", "claude", {"desktop": True}), ("e1", "claude", {"desktop": True}),
              ("e2", "claude", {"desktop": True})], **cfg)
    with h.conn() as c:
        c.execute("insert into room(id, name, dir, host, created_at) values('r-t', 'dev', ?, 'coord', ?)",
                  (str(h.ws), time.time()))
    return h


def hand_off(h, who="coord", to="e1", body="do the thing"):
    out = h.tool(who, "xmuse_send", to=to, body=body, kind="handoff", why=WHY)
    assert "result" in out, out
    return out["result"]["id"]


def take(h, agent, turn_id=7):
    """What engine admission records: the queued mail went into this turn."""
    with h.conn() as c:
        c.execute("update deliveries set state='done', turn_id=?, read_at=1 where recipient=? and wake=1"
                  " and state='queued'", (turn_id, agent))


def end_turn(h, agent, status, turn_id=7, error=None, session=None, cfg=None, reply=None):
    take(h, agent, turn_id)
    turn = {"id": turn_id, "agent_id": agent, "error": error, "started_at": 0.0}
    stall.on_turn_end(h.conn(), h.hub.cfg if cfg is None else cfg, turn,
                      TurnEnd(turn_id, status, session, error=error, reply=reply))
    return turn


def hub_notes(h, like="%stopped without handing back%"):
    return h.q("select thread_id, body from messages where sender='hub' and body like ?", like)


def test_succeeded_without_done_notifies(make):
    h = team(make)
    mid = hand_off(h)
    end_turn(h, "e1", "succeeded")
    [n] = hub_notes(h)
    assert f"handoff #{mid}: ended its turn without xmuse_done" in n["body"]
    assert "Decide: resend, reassign, or ask the user." in n["body"]
    rows = h.q("select m.body from deliveries d join messages m on m.id=d.message_id"
               " where d.recipient='coord' and d.wake=1 and m.sender='hub'")
    assert len(rows) == 1 and f"handoff #{mid}" in rows[0]["body"]


def test_progress_done_reports_progress(make):
    h = team(make)
    mid = hand_off(h)
    d = h.tool("e1", "xmuse_done", summary="partly", next="coord", outcome="progress")
    assert "result" in d, d
    with h.conn() as c:
        c.execute("update messages set turn_id=7 where sender='e1' and kind='done'")
    end_turn(h, "e1", "succeeded")
    [n] = hub_notes(h)
    assert f"handoff #{mid}: ended its turn after a progress report" in n["body"]


def test_failed_names_the_error(make):
    h = team(make)
    mid = hand_off(h)
    end_turn(h, "e1", "failed", error="boom")
    [n] = hub_notes(h)
    assert f"handoff #{mid}: turn failed: boom" in n["body"]


def test_interrupted_with_rejected_command(make):
    h = team(make)
    mid = hand_off(h)
    with h.conn() as c:
        c.execute("insert into approvals(id, agent_id, vendor_session, action, resources, state, decision,"
                  " created_at, decided_at) values('per_1', 'e1', 'sess1', 'shell', ?, 'decided', 'reject', 1, 2)",
                  (f'["{KEY_CMD}"]',))
    end_turn(h, "e1", "interrupted", error="no live adapter", session="sess1")
    [n] = hub_notes(h)
    assert f"handoff #{mid}: turn interrupted: no live adapter" in n["body"]
    assert "; command `cat " in n["body"] and "was auto-rejected by the shell policy" in n["body"]


def test_done_returned_stays_quiet(make):
    h = team(make)
    for outcome in ("completed", "blocked", "needs_alignment"):
        hand_off(h)
        take(h, "e1")
        d = h.tool("e1", "xmuse_done", summary="did it", next="coord", outcome=outcome)
        assert "result" in d, d
    end_turn(h, "e1", "succeeded")
    assert hub_notes(h) == []


def test_no_handoff_no_notice(make):
    h = team(make)
    end_turn(h, "e1", "succeeded")
    assert hub_notes(h) == []


def test_switch_off_stays_quiet(make):
    h = team(make)
    mid = hand_off(h)
    end_turn(h, "e1", "succeeded", cfg={**h.hub.cfg, "stall_notice": False})
    assert hub_notes(h) == []
    assert h.q("select * from messages where sender='hub'") == []


def test_info_layer_off_stays_quiet(make):
    h = team(make)
    mid = hand_off(h)
    end_turn(h, "e1", "succeeded", cfg={**h.hub.cfg, "info_layer": "off"})
    assert hub_notes(h) == []


def test_hub_sent_handoff_notifies_the_host(make):
    h = team(make)
    with h.conn() as c:
        ch = c.execute("insert into chains(thread_id, origin, max_wakes, max_tokens, created_at)"
                       " values('#g', 'hub', 5, 1000000, 0)").lastrowid
        mid = c.execute("insert into messages(thread_id, sender, kind, body, mentions, chain_id, created_at)"
                        " values('#g', 'hub', 'handoff', 'review this', '[]', ?, 0)", (ch,)).lastrowid
        c.execute("insert into deliveries(message_id, recipient, wake, state, updated_at) values(?,'e1',1,'queued',0)",
                  (mid,))
    end_turn(h, "e1", "succeeded")
    [n] = hub_notes(h)
    assert f"handoff #{mid}" in n["body"]
    rows = h.q("select m.body from deliveries d join messages m on m.id=d.message_id"
               " where d.recipient='coord' and d.wake=1 and m.sender='hub'")
    assert len(rows) == 1 and f"handoff #{mid}" in rows[0]["body"]


def test_human_sent_handoff_is_a_notice(make):
    h = team(make)
    out = h.send("e1", "please do this", kind="handoff", why=WHY)
    end_turn(h, "e1", "succeeded")
    [n] = hub_notes(h)
    assert n["thread_id"] == "dm:e1+human" and f"handoff #{out['id']}" in n["body"]


def test_one_notice_per_assigner(make):
    h = team(make)
    a = hand_off(h, body="first")
    b = hand_off(h, body="second")
    c = hand_off(h, who="e2", body="third")
    end_turn(h, "e1", "succeeded")
    notes = hub_notes(h)
    assert len(notes) == 2
    coord_note = [n for n in notes if f"#{a}" in n["body"]][0]
    assert f"#{a}" in coord_note["body"] and f"#{b}" in coord_note["body"] and f"#{c}" not in coord_note["body"]
    assert any(f"#{c}" in n["body"] for n in notes)


# --- E30 P1: a notice must not feed itself ---------------------------------------------------------------------

def told(h):
    """Notices that wake an assigner (hub messages), as opposed to the user's notices."""
    return h.q("select thread_id, body, chain_id, depth from messages where sender='hub' and kind='message'"
               " and body like '%stopped without handing back%' order by id")


def test_a_group_handoff_is_owed_only_by_its_assignee(make):
    h = team(make)
    out = h.tool("coord", "xmuse_send", to="#work", members=["e1", "e2"], body="e1 builds the parser",
                 kind="handoff", why=WHY, mentions=["e1"])
    assert "result" in out, out
    mid = out["result"]["id"]
    assert {r["recipient"]: r["wake"] for r in h.q(
        "select recipient, wake from deliveries where message_id=?", mid)} == {"e1": 1, "e2": 0}
    end_turn(h, "e2", "succeeded")  # e2 only saw it: before the fix this notified coord too
    assert hub_notes(h) == []
    end_turn(h, "e1", "succeeded", turn_id=8)
    [n] = hub_notes(h)
    assert f"handoff #{mid}" in n["body"]


def test_the_assigner_is_told_once_then_the_user(make):
    h = team(make)
    mid = hand_off(h)
    for t in (7, 8, 9):
        end_turn(h, "e1", "succeeded", turn_id=t)
    [n] = told(h)
    assert f"handoff #{mid}" in n["body"]
    woke = h.q("select 1 from deliveries d join messages m on m.id=d.message_id"
               " where d.recipient='coord' and d.wake=1 and m.sender='hub'")
    assert len(woke) == 1
    [u] = hub_notes(h, like="%stopped again%")
    assert u["thread_id"] == "dm:e1+human" and f"handoff #{mid} after coord was told" in u["body"]


def test_the_notice_stays_on_the_handoffs_chain(make):
    h = team(make)
    mid = hand_off(h)
    end_turn(h, "e1", "succeeded")
    [src] = h.q("select chain_id, depth from messages where id=?", mid)
    [n] = told(h)
    assert (n["chain_id"], n["depth"]) == (src["chain_id"], src["depth"])
    assert h.q("select count(*) n from chains")[0]["n"] == 1  # no chain of its own


def test_a_new_handoff_is_news(make):
    h = team(make)
    a = hand_off(h, body="first")
    end_turn(h, "e1", "succeeded")
    b = hand_off(h, body="second")
    end_turn(h, "e1", "succeeded", turn_id=8)
    notes = told(h)
    assert len(notes) == 2 and f"handoff #{a}, #{b}:" in notes[1]["body"]
    assert hub_notes(h, like="%stopped again%") == []


def test_a_held_handoff_is_not_owed_yet(make):
    h = team(make)
    mid = hand_off(h)
    with h.conn() as c:
        c.execute("update deliveries set state='held' where message_id=?", (mid,))
    end_turn(h, "e1", "succeeded")
    assert hub_notes(h) == []


# --- A3: the notice carries the member's last reply -------------------------------------------------------------

def test_the_notice_carries_the_last_reply(make):
    h = team(make)
    hand_off(h)
    end_turn(h, "e1", "succeeded", reply="  I ran the tests; two still fail.  ")
    [n] = hub_notes(h)
    assert n["body"].endswith("Decide: resend, reassign, or ask the user.\nIts last reply:\nI ran the tests; two still fail.")


def test_a_long_reply_is_cut(make):
    h = team(make)
    hand_off(h)
    end_turn(h, "e1", "failed", error="boom", reply="x" * (stall.REPLY_LIMIT + 50))
    [n] = hub_notes(h)
    assert n["body"].endswith("x" * stall.REPLY_LIMIT + " …(truncated)")


def test_no_reply_adds_nothing(make):
    h = team(make)
    hand_off(h)
    end_turn(h, "e1", "succeeded", reply="   ")
    [n] = hub_notes(h)
    assert n["body"].endswith("Decide: resend, reassign, or ask the user.")


# --- each handoff on its own: only the done that answers it settles it -----------------------------------------

def finish(h, agent="e1", **kw):
    out = h.tool(agent, "xmuse_done", **{"summary": "did it", "next": "none", **kw})
    assert "result" in out, out
    return out["result"]


def test_a_later_done_does_not_settle_another_handoff(make):
    h = team(make)
    a = hand_off(h, body="A")
    take(h, "e1")
    b = hand_off(h, body="B")  # queued while e1 works on A
    assert finish(h)["answers"] == [a]
    turn = {"id": 7, "agent_id": "e1", "error": None, "started_at": 0.0}
    stall.on_turn_end(h.conn(), h.hub.cfg, turn, TurnEnd(7, "succeeded", None))
    assert hub_notes(h) == []  # B has not reached e1 yet
    for t in (8, 9, 10):
        end_turn(h, "e1", "succeeded", turn_id=t)
    [n] = told(h)
    assert f"handoff #{b}:" in n["body"] and f"#{a}" not in n["body"]
    assert len(hub_notes(h, like="%stopped again%")) == 1


def test_a_peers_handoff_is_reminded_like_the_hosts(make):
    h = team(make)
    a, b = hand_off(h, body="from the host"), hand_off(h, who="e2", body="from a peer")
    take(h, "e1")
    finish(h, answers=[a])
    end_turn(h, "e1", "succeeded")
    [n] = told(h)
    assert n["body"].startswith(f"[hub] e1 stopped without handing back handoff #{b}:")
    assert h.q("select recipient from deliveries d join messages m on m.id=d.message_id where m.sender='hub'"
               " and d.wake=1") == [{"recipient": "e2"}]


def test_returning_the_newest_does_not_repeat_the_notice_for_the_older(make):
    h = team(make)
    a, b = hand_off(h, body="A"), hand_off(h, body="B")
    end_turn(h, "e1", "succeeded")
    finish(h, answers=[b])
    end_turn(h, "e1", "succeeded", turn_id=8)
    assert len(told(h)) == 1  # coord knew about both; what is left is the user's call
    [u] = hub_notes(h, like="%stopped again%")
    assert f"handoff #{a} after" in u["body"]


def test_the_user_is_told_once_about_a_handoff_of_theirs(make):
    h = team(make)
    h.send("e1", "please do this", kind="handoff", why=WHY)
    for t in (7, 8, 9):
        end_turn(h, "e1", "succeeded", turn_id=t)
    assert len(hub_notes(h)) == 1


def test_only_a_handoff_a_turn_took_on_is_owed(make):
    h = team(make)
    turn = {"id": 7, "agent_id": "e1", "error": None, "started_at": 0.0}
    for state, turn_id in (("queued", None), ("canceled", None), ("held", None), ("blocked", None)):
        mid = hand_off(h, body=f"left {state}")
        with h.conn() as c:
            c.execute("update deliveries set state=?, turn_id=? where message_id=?", (state, turn_id, mid))
    stall.on_turn_end(h.conn(), h.hub.cfg, turn, TurnEnd(7, "failed", None, error="start failed"))
    assert hub_notes(h) == []


def test_an_upgrade_reminds_nobody_of_old_handoffs(make):
    h = team(make)
    old = hand_off(h, who="e2", body="old")
    outstanding = hand_off(h, body="host still waiting")
    take(h, "e1")
    with h.conn() as c:  # a done of the older rule: it named no handoff and settled all before it
        c.execute("insert into messages(thread_id, sender, kind, body, chain_id, created_at)"
                  " values('dm:e1+human', 'e1', 'done', 'x', 1, 1)")
    open_ = hand_off(h, body="after that done")
    take(h, "e1", turn_id=8)
    late = hand_off(h, body="still queued")
    with h.conn() as c:
        c.execute("insert into messages(thread_id, sender, kind, body, chain_id, created_at, outcome)"
                  " values('dm:e1+human', 'e1', 'done', 'x', 1, 1, 'progress')")
        c.execute("drop table handoff_returns")
    before = h.q("select count(*) n from messages")
    db.init(h.state / "hub.db").close()
    db.init(h.state / "hub.db").close()  # only the first start seeds the table
    assert h.q("select message_id, member, result_id from handoff_returns") == [
        {"message_id": old, "member": "e1", "result_id": None}]
    assert h.q("select count(*) n from messages") == before
    assert "no longer open" in h.tool("e1", "xmuse_done", summary="old", next="none",
                                      answers=[old])["error"]["message"]
    turn = {"id": 8, "agent_id": "e1", "error": None, "started_at": 0.0}
    stall.on_turn_end(h.conn(), h.hub.cfg, turn, TurnEnd(8, "succeeded", None))
    [n] = told(h)
    assert f"#{outstanding}" in n["body"] and f"#{open_}" in n["body"] and f"#{late}" not in n["body"]
