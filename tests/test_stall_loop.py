"""E30 P1 end to end: two hub-run members hand work to each other and never finish it.

Every fake turn ends without xmuse_done, so each stop notifies the other member, whose own stop notifies back.
Before the fix every notice opened a new causal chain and woke its target, and the loop only ended when
agent_hourly_turns paused both members (E30: 13 roots, about 5000 turns); and a member woken by a notice that
answered in plain text killed the engine thread (the auto-reply went to the notice's own chain, a DM with the hub).
Now each (member, handoff) wakes its assigner once, the next stop on it goes to the user, and the hub goes quiet
on its own."""
import pytest

from xmuse import mail

WHY = {k: k for k in ("what", "why", "tradeoff", "open_questions", "next_action")}


def cross_handoffs(h):
    for sender, to, body in (("a1", "a2", "build part A"), ("a2", "a1", "build part B")):
        out = h.tool(sender, "xmuse_send", to=to, body=body, kind="handoff", why=WHY)
        assert "result" in out, out


@pytest.mark.parametrize("step", [{}, {"result": "none"}], ids=["text-reply", "failed-run"])
def test_mutual_stalls_settle_without_the_hourly_cap(make, step):
    h = make([("a1", "claude"), ("a2", "claude")], agent_hourly_turns=12)
    h.plan_claude(*[step] * 40)  # every run alike: no tool call, no xmuse_done
    cross_handoffs(h)
    h.wait_quiet(timeout=90)
    turns = h.turns()
    assert len(turns) <= 6, [(t["agent_id"], t["state"]) for t in turns]
    assert h.q("select id from agents where paused=1") == []  # settled by itself, not by the cap
    told = h.q("select thread_id from messages where sender='hub' and kind='message'"
               " and body like '%stopped without handing back%'")
    assert len(told) == 2
    again = h.q("select thread_id from messages where sender='hub' and kind='notice' and body like '%stopped again%'")
    assert sorted(r["thread_id"] for r in again) == ["dm:a1+human", "dm:a2+human"]
    assert h.hub.loop.is_alive()
    if not step:  # a notice rides the handoff's chain, so a text answer to it lands where the handoff lives
        assert {r["thread_id"] for r in h.q("select thread_id from messages where via='auto_reply'")} == {"dm:a1+a2"}


def test_a_text_answer_to_the_hub_keeps_the_engine_alive(make):
    """A hub message that heads its own chain sits in a DM with the hub: an auto-reply has nobody to go to."""
    h = make()
    h.plan_claude({})  # replay the chat (it ends in text), call nothing
    with h.conn() as c:
        mail.send(c, h.hub.cfg, "hub", "claude-1", "[hub] please look at this", mentions=["claude-1"])
    h.hub.engine.q.put(("kick",))
    h.wait_quiet(timeout=30)
    [t] = h.turns()
    assert t["state"] == "succeeded"
    [n] = h.q("select body from messages where thread_id='dm:claude-1+hub' and kind='notice'")
    assert n["body"].startswith("claude-1 answered in text, not with xmuse_send:\n")
    assert h.q("select 1 from messages where via='auto_reply'") == []
    assert h.hub.loop.is_alive()


def test_b_queued_during_a_is_taken_later_and_reminded_once(make):
    """A is handed back while B waits; B then gets its own turn, which ends without a done: one notice, for B only."""
    h = make([("boss", "claude", {"desktop": True}), ("a1", "claude")])
    h.plan_claude({"as": "a1", "pause": 1.5, "calls": [["xmuse_done", {"summary": "A done", "next": "none"}]]}, {}, {})

    def give(body):
        return h.tool("boss", "xmuse_send", to="#room", mentions=["a1"], body=body, kind="handoff", why=WHY)["result"]["id"]
    a = give("build A")
    h.wait(lambda: h.q("select 1 from turns where state='running'"), what="A running")
    b = give("build B")
    h.wait(lambda: len(h.turns()) == 2 and not h.q("select 1 from turns where state='running'"), 20, "B's turn")
    h.send("#room", "@a1 anything else?", mentions=["a1"])  # one more turn that says nothing about B
    h.wait(lambda: len(h.turns()) == 3 and not h.q("select 1 from turns where state='running'"), 20, "third turn")
    h.hub.engine.call(lambda: None)
    assert [r["turn_id"] for r in h.q("select turn_id from deliveries where recipient='a1' and message_id in (?, ?)"
                                      " order by message_id", a, b)] == [t["id"] for t in h.turns()[:2]]
    assert [r["message_id"] for r in h.q("select message_id from handoff_returns")] == [a]
    [n] = h.q("select id, body from messages where sender='hub' and kind='message'")
    assert f"handoff #{b}:" in n["body"] and f"#{a}" not in n["body"]
    assert len(h.q("select 1 from deliveries where message_id=? and wake=1", n["id"])) == 1
