"""The xmuse snapshot a t3 member gets when T3 opens a new native session inside the same T3 thread (F2b).

T3 hands such a session an old history it picks itself, while the hub still believes the member knows its room: the next
wake is only a delta. POST /v1/snapshot (server.py) renders what a continuing member would otherwise have lost: the tools
hint, who it is and who else is here, the project brief, the alignment view, the audit flags, work in progress and the
latest messages of its own threads. It is the parts of a new session's wake pack (wakepack.py) that a continuing session
skips, without this turn's task or new messages: those arrive with the turn's own wake.

Pure reading: no watermark moves, no hint is marked shown, no delivery changes. The text is a function of the room state.
Size: `budget_chars` counts what the caller counts, the length of the text as a JSON string in UTF-8 bytes (a CJK
character is three), so a text that fits here fits there. Whole parts, and whole lines inside a part, are dropped by
priority; no sentence is cut.
"""
import json
import re
from types import SimpleNamespace

from . import align, config, db, wakepack

HEAD = ("[xmuse] Your session in T3 was just replaced by a new one, so what you knew before is gone. Below is your "
        "current xmuse context, taken now; where it differs from any older history T3 shows you, this is right. "
        "This turn's own messages arrive separately.")
# Last parts go first. A part is one entry here, or one thread's block for "recent".
DROP_ORDER = ("recent", "wip", "audits", "alignment-shrunk", "brief", "alignment", "tools", "identity")
SEP = len(json.dumps("\n\n")) - 2  # what the blank line between two parts costs as JSON
JWT = re.compile(r"eyJ[A-Za-z0-9_.-]{8,}")  # a token (JWT) or the start of one; cut or whole, it never rides along


def cost(text: str) -> int:
    """The text as a JSON string in UTF-8 bytes, without the quotes."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "replace")) - 2


def _recent(conn, cfg: dict, agent_id: str) -> list[tuple[str, int, str]]:
    """(thread, message id, line) of the latest messages in each thread the member belongs to, oldest first inside a
    thread. Only the member's own threads: another member's private chat is never among them. Messages of the
    turn that is running now are left out: its wake carries them."""
    inflight = {r[0] for r in conn.execute(
        "select d.message_id from deliveries d where d.recipient=? and d.state='admitted'", (agent_id,))}
    out = []
    for (tid,) in conn.execute("select thread_id from thread_members where member=? order by 1", (agent_id,)).fetchall():
        rs = db.rows(conn.execute("select * from messages where thread_id=? order by id desc limit ?",
                                  (tid, cfg["recent_n"] + len(inflight))))
        rs = [r for r in rs if r["id"] not in inflight][:cfg["recent_n"]]
        out += [(tid, r["id"], f"- #{r['id']} {r['sender']} [{r['kind']}]: {wakepack._short(JWT.sub('[redacted]', r['body']))}")
                for r in reversed(rs)]
    return out


def _recent_text(lines: list[tuple[str, int, str]]) -> str:
    blocks = []
    for tid in dict.fromkeys(t for t, _, _ in lines):
        mine = [ln for t, _, ln in lines if t == tid]
        blocks.append(f"Latest in {tid} ({len(mine)} messages, oldest first):\n" + "\n".join(mine))
    return "\n\n".join(blocks)


def render(conn, cfg: dict, agent: dict, workspace: str, budget_chars: int) -> dict:
    """{"text", "parts": [{"name", "kept", "chars"[, "dropped"]}], "truncated"}."""
    x = SimpleNamespace(conn=conn, cfg=cfg, agent=agent, msgs=[], ws=workspace, fresh=True,
                        roster={a["id"]: a for a in db.rows(conn.execute("select * from agents where removed=0"))},
                        seq=align.current_seq(conn), seen=None, mode="none", tokens=0)
    hint = wakepack.tools_hint(agent, True, cfg)
    if hint == wakepack.tools_hint(agent, False, cfg):
        hint = None  # said with every wake already
    text = {"tools": ("[xmuse] " + hint) if hint else "", "identity": wakepack.identity(x), "brief": wakepack.brief(x),
            "wip": wakepack.wip(x), "audits": wakepack.audits(x)}
    align_tokens = cfg["align_snapshot_tokens"]

    def aligned(tokens: int) -> str:
        return wakepack.alignment(SimpleNamespace(**{**x.__dict__, "cfg": {**cfg, "align_snapshot_tokens": tokens}}))

    text["alignment"] = aligned(align_tokens)
    recent = _recent(conn, cfg, agent["id"])
    full_recent = len(recent)
    shrunk, dropped, cut = False, set(), False

    def parts() -> list[tuple[str, str]]:
        order = ("tools", "identity", "brief", "alignment", "audits", "wip")
        return [("intro", HEAD)] + [(k, text[k]) for k in order if k not in dropped and text[k]] + \
            ([("recent", _recent_text(recent))] if recent else [])

    def total() -> int:
        return sum(cost(t) for _, t in parts()) + SEP * (len(parts()) - 1)

    def drop(step: str) -> bool:
        """One step of cutting; False when this step had nothing to cut."""
        nonlocal shrunk, recent, align_tokens, cut
        if step == "recent":
            if not recent:
                return False
            oldest = min(recent, key=lambda r: r[1])
            recent = [r for r in recent if r is not oldest]
            cut = True
            return True
        if step == "alignment-shrunk":
            if not text["alignment"] or "alignment" in dropped or align_tokens <= 64:
                return False
            align_tokens = max(64, align_tokens * 2 // 3)
            text["alignment"], shrunk, cut = aligned(align_tokens), True, True
            return True
        if step in dropped or not text.get(step):
            return False
        dropped.add(step)
        cut = True
        return True

    for step in DROP_ORDER:
        while total() > budget_chars and drop(step):
            pass
        if total() <= budget_chars:
            break
    if total() > budget_chars or len(parts()) == 1:  # nothing but the head fits: no snapshot is better than an empty one
        recent, dropped, cut = [], set(text), True
        body = ""
    else:
        body = "\n\n".join(t for _, t in parts())
    body = JWT.sub("[redacted]", body)
    kept_recent = len(recent)
    report = [{"name": "intro", "kept": bool(body), "chars": cost(HEAD) if body else 0}]
    for k in ("tools", "identity", "brief", "alignment", "audits", "wip"):
        kept = bool(body) and k not in dropped and bool(text[k])
        entry = {"name": k, "kept": kept, "chars": cost(text[k]) if kept else 0}
        if k == "alignment" and kept and shrunk:
            entry["shrunk"] = True
        report.append(entry)
    report.append({"name": "recent", "kept": bool(body) and kept_recent > 0,
                   "chars": cost(_recent_text(recent)) if body and recent else 0,
                   **({"dropped": full_recent - kept_recent} if full_recent != kept_recent else {})})
    return {"text": body, "parts": report, "truncated": cut}
