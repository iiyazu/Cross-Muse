"""POST /v1/snapshot (F2b): the xmuse context a t3 member gets when T3 opens a new native session in the same thread.

Fake bridge as in test_t3_mcp; the snapshot itself needs no turn."""
import json

from test_t3_mcp import plan, t3_make
import xmuse
from xmuse import align, snapshot

HEAD = snapshot.HEAD


def declare(h, body, agent="c2", **kw):
    r = h.tool(agent, "xmuse_send", to="#g", body=body, kind=kw.pop("kind", "decision"), **kw)
    assert "result" in r, r
    return r["result"]


def room(make, tmp_path, **cfg):
    """c1 (claude on T3) and c2, a group thread #g with both, some history in it."""
    h = t3_make(make, tmp_path, agents=(("c1", "t3"), ("c2", "t3")), **cfg)
    plan(h, *[{} for _ in range(8)])
    return h


def snap(h, agent="c1", budget=100_000, **kw):
    r = h.post("/v1/snapshot", {"budget_chars": budget}, h.token(agent), **kw)
    assert "result" in r, r
    return r["result"]


def talk(h, n=3):
    for i in range(n):
        h.send("#g", f"history line {i}")
    h.wait_quiet()


def test_a_snapshot_has_the_head_the_tools_hint_the_identity_and_the_alignment_but_not_the_turns_news(make, tmp_path):
    h = room(make, tmp_path)
    declare(h, "ids are int", scope="global")
    declare(h, "tokens are tuples")
    talk(h)
    r = snap(h)
    t = r["text"]
    assert t.startswith(HEAD) and not r["truncated"]
    assert "mcp__t3-code__xmuse_send" in t  # the tools hint a new session reads, claude on T3's MCP
    assert "You are c1 (" in t and "Peers: c2 (" in t
    assert "[alignment: current shared decisions" in t and "E1 [decision] ids are int" in t and "tokens are tuples" in t
    assert "Latest in #g" in t and "history line 2" in t
    assert "New for you" not in t and "<xmuse " not in t  # the turn's own messages come with the turn's wake
    assert [p["name"] for p in r["parts"]] == ["intro", "tools", "identity", "brief", "alignment", "audits", "wip",
                                               "recent"]
    assert all(p["kept"] for p in r["parts"] if p["name"] in ("intro", "tools", "identity", "alignment", "recent"))


def test_it_only_reads_nothing_moves(make, tmp_path):
    h = room(make, tmp_path)
    declare(h, "rule one", scope="global")
    talk(h)
    before = (h.q("select * from seen"), h.q("select id, state, read_at, turn_id from deliveries"),
              h.q("select count(*) n from messages")[0]["n"], align.current_seq(h.conn()))
    first = snap(h)
    assert first == snap(h)  # equal state renders byte-identical
    after = (h.q("select * from seen"), h.q("select id, state, read_at, turn_id from deliveries"),
             h.q("select count(*) n from messages")[0]["n"], align.current_seq(h.conn()))
    assert before == after


def test_it_needs_a_member_token_of_a_t3_member_and_a_whole_budget(make, tmp_path):
    h = room(make, tmp_path)
    h.add_raw("d1", "dsh")
    assert h.post("/v1/snapshot", {"budget_chars": 1000}, "nonsense")["status"] == 401
    assert h.post("/v1/snapshot", {"budget_chars": 1000}, h.token("human"))["error"]["code"] == "not_found"
    assert h.post("/v1/snapshot", {"budget_chars": 1000}, h.token("d1"))["error"]["code"] == "invalid_arguments"
    for bad in (None, -1, "5", 1.5, True):
        r = h.post("/v1/snapshot", {"budget_chars": bad}, h.token("c1"))
        assert r["error"]["code"] == "invalid_arguments", bad
    assert h.post("/v1/snapshot", {}, h.token("c1"))["error"]["code"] == "invalid_arguments"
    assert "result" in h.post("/v1/snapshot", {"budget_chars": 0}, h.token("c1"))


def test_a_small_budget_drops_whole_parts_by_priority_and_never_a_half_line(make, tmp_path):
    h = room(make, tmp_path)
    for i in range(12):
        declare(h, f"decision number {i} " + "x" * 120)
    for i in range(10):
        h.send("#g", f"chatter {i} " + "y" * 150)
    h.wait_quiet()
    full = snap(h)
    top = snapshot.cost(full["text"])
    sizes = []
    for budget in (top + 50, top - 100, 3000, 1500, 900, 600, 350):
        r = snap(h, budget=budget)
        assert snapshot.cost(r["text"]) <= budget, budget
        sizes.append(snapshot.cost(r["text"]))
        if r["text"]:
            assert r["text"].startswith(HEAD)
            for line in r["text"].splitlines():  # whole lines only: each message line is one of the full text's
                assert not line.startswith("- #") or line in full["text"].splitlines()
        if budget >= top:
            assert not r["truncated"]
        else:
            assert r["truncated"]
    assert sizes == sorted(sizes, reverse=True)  # a smaller budget never gives a longer text
    mid = snap(h, budget=top - 100)
    assert next(p for p in mid["parts"] if p["name"] == "recent").get("dropped", 0) >= 1  # older messages go first
    assert next(p for p in mid["parts"] if p["name"] == "alignment")["kept"]
    ids = [int(line.split()[1][1:]) for line in mid["text"].splitlines() if line.startswith("- #")]
    assert ids == sorted(ids) and max(ids) == max(int(line.split()[1][1:]) for line in full["text"].splitlines()
                                                    if line.startswith("- #"))  # the newest stay
    head_only = snap(h, budget=snapshot.cost(HEAD) + 20)  # the head and no part of the room: nothing, not an empty promise
    assert head_only["text"] == "" and head_only["truncated"] and not any(p["kept"] for p in head_only["parts"])
    tiny = snap(h, budget=40)
    assert tiny == {"text": "", "parts": tiny["parts"], "truncated": True}
    assert not any(p["kept"] for p in tiny["parts"])
    low = snap(h, budget=900)
    assert "[alignment" in low["text"] or "Older entries" in low["text"] or not next(
        p for p in low["parts"] if p["name"] == "alignment")["kept"]
    assert low["text"].count(HEAD) == 1


def test_a_cjk_budget_counts_bytes_as_the_caller_does(make, tmp_path):
    h = room(make, tmp_path)
    for i in range(20):
        h.send("#g", f"第{i}条：" + "说明" * 60)
    h.wait_quiet()
    for budget in (6000, 2500, 1200):
        r = snap(h, budget=budget)
        assert snapshot.cost(r["text"]) <= budget
        assert len(json.dumps(r["text"], ensure_ascii=False).encode()) - 2 <= budget


def test_with_alignment_off_it_is_the_recent_messages_as_in_m1(make, tmp_path):
    h = room(make, tmp_path, alignment="off")
    talk(h)
    r = snap(h)
    assert "[alignment" not in r["text"] and "history line 1" in r["text"] and "You are c1" in r["text"]
    assert [p["kept"] for p in r["parts"] if p["name"] in ("alignment", "audits")] == [False, False]


def test_no_token_goes_out_in_the_text(make, tmp_path):
    h = room(make, tmp_path)
    own, other = h.token("c1"), h.token("c2")
    h.send("#g", f"oops a pasted token {own} and {other} and then eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJjMSJ9.abcdEFGH_-12")
    talk(h)
    r = snap(h)
    for secret in (own, other, h.token("human")):
        assert secret not in r["text"]
    assert "eyJhbGci" not in r["text"] and "[redacted]" in r["text"]
    assert "not-a-real-token" not in r["text"]  # the T3 token file's content never reaches the hub's text either


def test_another_members_private_chat_is_not_in_it_and_the_members_own_is(make, tmp_path):
    h = room(make, tmp_path)
    h.send("c2", "the user's private note for c2 only")
    h.send("c1", "a private note for c1 from the user")
    h.wait_quiet()
    declare(h, "shared rule")
    r1, r2 = snap(h, "c1"), snap(h, "c2")
    assert "private note for c2 only" not in r1["text"] and "private note for c2 only" in r2["text"]
    assert "private note for c1" in r1["text"] and "private note for c1" not in r2["text"]


def test_messages_of_the_running_turn_are_left_out_because_its_wake_has_them(make, tmp_path):
    h = room(make, tmp_path)
    h.send("#g", "older talk")
    h.wait_quiet()
    h.send("#g", "this turn's news")
    h.wait_quiet()
    mid = h.q("select m.id from messages m where body=?", "this turn's news")[0]["id"]
    assert "this turn's news" in snap(h)["text"]
    with xmuse.db.tx(h.conn()) as c:  # as if c1's turn were admitted with it right now
        c.execute("update deliveries set state='admitted' where recipient='c1' and message_id=?", (mid,))
    t = snap(h)["text"]
    assert "this turn's news" not in t and "older talk" in t
