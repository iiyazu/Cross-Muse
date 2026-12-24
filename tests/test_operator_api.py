"""Standalone operator tokens (POST /v1/operator) for external room viewers such as T3 Web."""
import logging
import sqlite3

from test_room import act, call, kind, open_room, view
from xmuse import auth, db, room as rooms
from xmuse.server import Hub


def _all_keys(obj) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys |= _all_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            keys |= _all_keys(item)
    return keys


def test_operator_endpoint_auth_and_validation(make):
    h = make()
    room = open_room(h, vendor="claude", member_id="lead", session="S-lead")
    mt = room["member_token"]

    # Missing or wrong sidebar key -> 401
    st, out = call(h, "POST", "/v1/operator", {"client": "t3"})
    assert st == 401 and out["error"] == "bad_sidebar_key"
    st, out = call(h, "POST", "/v1/operator", {"client": "t3"}, key="0" * 64)
    assert st == 401 and out["error"] == "bad_sidebar_key"

    # Member token -> 403 member_forbidden (even when sidebar key is also sent)
    st, out = call(h, "POST", "/v1/operator", {"client": "t3"}, token=mt)
    assert st == 403 and out["error"] == "member_forbidden"
    st, out = call(h, "POST", "/v1/operator", {"client": "t3"}, token=mt, key=h.key())
    assert st == 403 and out["error"] == "member_forbidden"

    # Invalid client name -> 400
    for bad in ({}, {"client": ""}, {"client": "t3 web"}, {"client": "../x"}):
        st, out = call(h, "POST", "/v1/operator", bad, key=h.key())
        assert st == 400 and out["error"] == "bad_request", bad


def test_operator_token_view_timeline_say_and_no_secret_keys(make):
    h = make([("peer", "claude", {"desktop": True})])
    room = open_room(h, vendor="claude", member_id="lead", session="S-lead")
    panel_ot = room["operator_token"]
    agents_before = h.q("select id, bound_session from agents order by id")

    # Mint standalone t3 operator token: no new member, no session takeover, no join notice
    st, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert st == 200 and list(issued.keys()) == ["operator_token"]
    t3_ot = issued["operator_token"]
    assert kind(h, t3_ot) == ("operator", "human")
    assert h.q("select id, bound_session from agents order by id") == agents_before

    # Create diverse room content: #room message, human<->peer DM, private group, alignment entry
    st, _ = act(h, panel_ot, act="say", to="#room", text="hello room")
    assert st == 200
    st, _ = act(h, panel_ot, act="say", to="peer", text="private dm to peer")
    assert st == 200
    st, _ = act(h, panel_ot, act="thread_new", id="#secret-group", title="Secret", members=["peer"], private=True)
    assert st == 200
    st, _ = act(h, panel_ot, act="say", to="#secret-group", text="secret group msg")
    assert st == 200
    st, _ = act(h, panel_ot, act="brief", text="project brief")
    assert st == 200

    # View scope matches panel operator token (threads, timeline ids, alignment ids, approvals ids, members)
    st1, panel_view = view(h, panel_ot)
    st2, t3_view = view(h, t3_ot)
    assert st1 == 200 and st2 == 200
    assert t3_view["me"] == {"kind": "operator", "id": "human"}
    assert [t["id"] for t in t3_view["threads"]] == [t["id"] for t in panel_view["threads"]]
    assert [m["id"] for m in t3_view["timeline"]] == [m["id"] for m in panel_view["timeline"]]
    assert [e["id"] for e in t3_view["alignment"]] == [e["id"] for e in panel_view["alignment"]]
    assert [a["id"] for a in t3_view["approvals"]] == [a["id"] for a in panel_view["approvals"]]
    assert [m["id"] for m in t3_view["members"]] == [m["id"] for m in panel_view["members"]]

    # Timeline endpoint scope matches panel operator token and supports before/limit
    st1, panel_tl = call(h, "GET", "/v1/timeline?limit=20", None, panel_ot)
    st2, t3_tl = call(h, "GET", "/v1/timeline?limit=20", None, t3_ot)
    assert st1 == 200 and st2 == 200
    assert [m["id"] for m in t3_tl["items"]] == [m["id"] for m in panel_tl["items"]]
    assert t3_tl["has_more"] == panel_tl["has_more"]
    oldest_id = t3_tl["items"][-1]["id"]
    st3, t3_older = call(h, "GET", f"/v1/timeline?before={oldest_id}&limit=2", None, t3_ot)
    assert st3 == 200 and all(m["id"] < oldest_id for m in t3_older["items"]) and len(t3_older["items"]) <= 2

    # say with standalone operator token records sender="human", via="t3 web"
    st, sent = act(h, t3_ot, act="say", to="#room", text="from t3 web")
    assert st == 200
    assert h.q("select sender, via from messages where id=?", sent["id"]) == [{"sender": "human", "via": "t3 web"}]
    _, v_after = view(h, t3_ot)
    sent_item = next(m for m in v_after["timeline"] if m["id"] == sent["id"])
    assert sent_item["from"] == "human" and sent_item["via"] == "t3 web"

    # DM say works as human
    st, dm_sent = act(h, t3_ot, act="say", to="dm:human+peer", text="dm from t3 web")
    assert st == 200 and dm_sent["thread"] == "dm:human+peer"
    assert h.q("select sender, via from messages where id=?", dm_sent["id"]) == [{"sender": "human", "via": "t3 web"}]

    # Operator token cannot access agent/admin endpoints
    assert h.post("/v1/tools/xmuse_whoami", {"args": {}}, t3_ot)["status"] == 401

    # Recursive key audit: no credential token / digest keys anywhere in view or timeline
    _, final_view = view(h, t3_ot)
    _, final_tl = call(h, "GET", "/v1/timeline?limit=50", None, t3_ot)
    for payload in (final_view, final_tl):
        keys = _all_keys(payload)
        bad_keys = [
            k for k in keys
            if k == "token" or k.endswith("_token") or k.startswith("token_")
            or "digest" in k.lower()
            or "sidebar_key" in k.lower()
        ]
        assert bad_keys == [], f"unexpected credential-like keys: {bad_keys}"


def test_standalone_operator_tokens_revoked_on_hub_restart(make):
    h = make()
    room = open_room(h, vendor="claude", member_id="lead", session="S-lead")
    panel_ot = room["operator_token"]
    st, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert st == 200
    t3_ot = issued["operator_token"]
    assert view(h, t3_ot)[0] == 200

    # Restart hub on the same state directory
    h.stop_hub()
    h.hub = Hub(h.state, claude_bin=str(h.ws / "unused"), oc_base=None, human_check=False)
    h.hub.start()

    # Standalone operator token is revoked; member-bound sidebar operator token stays valid
    assert view(h, t3_ot)[0] == 401
    assert view(h, panel_ot)[0] == 200


def test_old_hub_db_operators_table_upgrades_in_place(tmp_path):
    db_path = tmp_path / "old-hub.db"
    key = b"test-signing-key-32-bytes-000000"
    old_panel_tok = auth.mint(key, "lead", "operator")

    # Build a legacy hub.db whose operators table has member_id NOT NULL and no client column
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        create table agents(
          id text primary key, vendor text not null, model text not null, family text not null,
          role text not null default '', settings text not null default '{}',
          token_digest text not null, paused integer not null default 0,
          paused_until real, created_at real not null, removed integer not null default 0);
        create table operators(
          token_digest text primary key, member_id text not null, created_at real not null);
        """
    )
    conn.execute(
        "insert into agents(id, vendor, model, family, token_digest, created_at) values(?,?,?,?,?,?)",
        ("lead", "claude", "claude-sonnet-4-6", "claude", auth.digest("member-tok"), 1.0),
    )
    conn.execute(
        "insert into operators(token_digest, member_id, created_at) values(?,?,?)",
        (auth.digest(old_panel_tok), "lead", 1.0),
    )
    conn.commit()
    conn.close()

    # Upgrade via db.init
    upgraded = db.init(db_path)
    try:
        cols = {r[1]: r for r in upgraded.execute("pragma table_info(operators)").fetchall()}
        assert "client" in cols
        assert cols["member_id"][3] == 0  # notnull == 0 (nullable)

        # Old panel operator token still resolves
        p_old = rooms.principal(upgraded, key, "unused", f"Bearer {old_panel_tok}")
        assert p_old == rooms.Principal("operator", "lead", None)

        # Standalone operator token can be minted and resolved
        t3_tok = rooms.operator_token(upgraded, key, None, client="t3")
        p_new = rooms.principal(upgraded, key, "unused", f"Bearer {t3_tok}")
        assert p_new == rooms.Principal("operator", None, "t3")
        assert p_new.reader == "human"
    finally:
        upgraded.close()


def test_view_t3_room_uid_is_strictly_read_only(make):
    h = make()
    open_room(h, vendor="claude", member_id="lead", session="S-lead")
    st, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert st == 200
    t3_ot = issued["operator_token"]

    uid_file = h.state / "t3_room_uid"
    assert not uid_file.exists()

    # File absent: view returns None and must NOT create the file.
    st, v1 = view(h, t3_ot)
    assert st == 200
    assert v1["room"]["t3_room_uid"] is None
    assert not uid_file.exists()

    # File present: view returns the trimmed value.
    uid_file.write_text("0294ce65\n", encoding="utf-8")
    st, v2 = view(h, t3_ot)
    assert st == 200
    assert v2["room"]["t3_room_uid"] == "0294ce65"

    # Invalid UTF-8 bytes: read_t3_room_uid degrades to None without failing /v1/view.
    uid_file.write_bytes(b"\xff\xfe\x80\x81")
    st, v3 = view(h, t3_ot)
    assert st == 200
    assert v3["room"]["t3_room_uid"] is None


def test_fingerprint_on_empty_room_table(tmp_path):
    conn = db.init(tmp_path / "empty-hub.db")
    try:
        assert conn.execute("select * from room").fetchall() == []
        fp = rooms.fingerprint(conn)
        assert isinstance(fp, tuple)
        assert () in fp
    finally:
        conn.close()


def test_operator_view_succeeds_on_never_joined_empty_room_table(make):
    h = make()
    assert h.q("select * from room") == []

    # fingerprint() on the live hub DB with an empty room table does not raise
    fp = rooms.fingerprint(h.hub.db())
    assert isinstance(fp, tuple)

    st, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert st == 200
    t3_ot = issued["operator_token"]

    st, v = view(h, t3_ot)
    assert st == 200
    assert v["room"]["id"] == rooms.room_id(h.ws)
    assert len(h.q("select * from room")) == 1

    # Room row was populated before view_version(), so version is already stable
    st2, out2 = call(h, "GET", f"/v1/view?since={v['version']}&wait=0", None, t3_ot)
    assert st2 == 204 and out2 is None


def test_sidebar_bad_request_logs_warning_with_exc_info(make, caplog):
    h = make()
    st, issued = call(h, "POST", "/v1/operator", {"client": "t3"}, key=h.key())
    assert st == 200
    t3_ot = issued["operator_token"]

    with caplog.at_level(logging.WARNING, logger="xmuse.api"):
        st, out = call(h, "GET", "/v1/view?since=abc&wait=0", None, t3_ot)
    assert st == 400 and out["error"] == "bad_request"

    matched = [
        r for r in caplog.records
        if r.name == "xmuse.api" and r.levelno == logging.WARNING and "/v1/view" in r.getMessage()
        and "bad_request" in r.getMessage()
    ]
    assert matched, f"expected xmuse.api warning log, got: {[r.getMessage() for r in caplog.records]}"
    assert matched[-1].exc_info is not None and matched[-1].exc_info[0] is ValueError
