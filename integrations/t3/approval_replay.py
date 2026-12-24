"""Loopback-only, inert two-card replay for T3 web acceptance. No provider or command runner.

Run in an isolated directory containing ws/ and registry/ with this directory's
registry as XMUSE_REGISTRY_DIR for a separate test T3. Each recorded decision is
immutable. Restart in the same directory to recover, or use another empty one.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path.cwd()
REG = ROOT / "registry"
PORT = int(os.environ.get("XMUSE_REPLAY_PORT", "48362"))
URL = f"http://127.0.0.1:{PORT}"
ROOM = "dot-replay"
NAME = "仅回放 · Dot 双卡验收"
CASES = {
    "DOT-A101": ("iris", 101, "蓝色样张", "once"),
    "DOT-B102": ("moss", 102, "绿色样张", "reject"),
}
LABEL = {"once": "allow", "reject": "deny"}
RESULT = ROOT / "results.json"
LOCK = threading.Condition()
KEY = secrets.token_urlsafe()
OPERATOR = secrets.token_urlsafe()


def write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def results(events):
    decisions = {e["id"]: e["decision"] for e in events}
    cards = {}
    for key, (member, message, sample, expected) in CASES.items():
        value = decisions.get(key)
        cards[key] = dict(member=member, message_id=message, sample=sample,
                          expected=LABEL[expected], decision=value, state=LABEL.get(value, "pending"))
    return dict(mode="REPLAY_ONLY", room=ROOM, real_provider=False, executable_actions=False,
                version=1 + len(events), cards=cards, events=events,
                passed=all(c["expected"] == c["state"] for c in cards.values()))


def view(data):
    members, timeline, pending = [], [], []
    for key, card in data["cards"].items():
        name, mid, sample = card["member"], card["message_id"], card["sample"]
        members.append(dict(id=name, vendor="mock", model="replay", status="idle", online=True))
        timeline.append({"id": mid, "thread": "#room", "from": name, "kind": "message",
                         "text": f"仅回放 · 消息 #{mid} · {key} · {sample}。只记录选择，不执行命令、不授予权限。"})
        if card["state"] == "pending":
            pending.append(dict(id=key, member=name, kind="shell", risk="simulation",
                                thread="#room", message_id=mid,
                                summary=f"【仅回放】#{mid} · {key} · {sample}",
                                detail=f"REPLAY_ONLY | {name} | {key} | #{mid} | {sample} | 仅写测试状态，无命令、无授权"))
    for n, event in enumerate(data["events"]):
        card = data["cards"][event["id"]]
        timeline.append({"id": 103+n, "thread": "#room", "from": "hub", "kind": "system",
                         "text": f"仅回放 · {event['id']} · {card['member']} · {card['state']} ({event['decision']})"})
    return dict(version=data["version"], room=dict(id=ROOM, name=NAME, dir=str(ROOT / "ws")),
                me=dict(kind="operator", id="human"), members=members,
                threads=[dict(id="#room", kind="topic", title="#room", members=["human", "iris", "moss"], unread=0)],
                timeline=timeline, timeline_cursor=dict(oldest=101, has_more=False),
                alignment=[], approvals=pending)


class Replay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, code, payload=None):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def authorized(self):
        return self.headers.get("Authorization") == "Bearer " + OPERATOR

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/results.json":
            return self.answer(200, json.loads(RESULT.read_text()))
        if not self.authorized():
            return self.answer(401)
        if url.path != "/v1/view":
            return self.answer(404)
        qs = parse_qs(url.query)
        since = qs.get("since", ["0"])[0]
        with LOCK:
            changed = LOCK.wait_for(lambda: str(data["version"]) != since,
                                    timeout=min(25, float(qs.get("wait", ["0"])[0])))
            snapshot = view(data) if changed else None
        return self.answer(200 if changed else 204, snapshot)

    def do_POST(self):
        global data
        if self.path == "/v1/operator" and self.headers.get("x-xmuse-sidebar") == KEY:
            return self.answer(200, {"operator_token": OPERATOR})
        if self.path != "/v1/act" or not self.authorized():
            return self.answer(403)
        try:
            body = json.loads(self.rfile.read(min(4096, int(self.headers["Content-Length"]))))
            if not isinstance(body, dict):
                return self.answer(400)
        except (ValueError, TypeError):
            return self.answer(400)
        if body.get("act") == "read":
            return self.answer(200, {"ok": True})
        key, decision = body.get("id"), body.get("decision")
        if (set(body) != {"id", "decision", "act"} or body["act"] != "approve"
                or not isinstance(key, str) or key not in CASES or decision not in ("once", "reject")):
            return self.answer(403, {"error": "replay_only"})
        with LOCK:
            if data["cards"][key]["state"] != "pending":
                return self.answer(409, {"error": "already_recorded"})
            event = dict(id=key, decision=decision, at_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            updated = results(data["events"] + [event])
            write(RESULT, updated)
            data = updated
            LOCK.notify_all()
        return self.answer(200, {"ok": True})


if __name__ == "__main__":
    os.umask(0o077)
    if REG.resolve() != Path(os.environ["XMUSE_REGISTRY_DIR"]).resolve() or not (ROOT / "ws").is_dir():
        raise SystemExit("use an isolated replay directory")
    if (REG / "hubs.json").exists() and not RESULT.exists():
        raise SystemExit("refusing to replace another registry")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Replay)
    data = results(json.loads(RESULT.read_text())["events"] if RESULT.exists() else [])
    write(RESULT, data)
    (REG / "sidebar.key").write_text(KEY)
    write(REG / "hubs.json", {"hubs": [dict(room_id=ROOM, name=NAME, dir=str(ROOT / "ws"),
                                            pid=os.getpid(), started_at=time.time(), url=URL)]})
    server.serve_forever()
