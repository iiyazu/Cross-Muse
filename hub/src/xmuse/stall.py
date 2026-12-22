"""No silent stops (T7): when a member's turn ends with handoffs still unreturned, tell the assigner.

Only this rule lives here; the interrupted-delivery canceling it replaces stays as it is. What a member owes is
dispatch.owed: the handoffs it took on in a turn and no done has handed back, whichever other work it finished since.

A notice must not feed itself (E30 P1: 13 roots grew to about 5000 turns). So:
- a member owes only the handoffs assigned to it that reached one of its turns, not group handoffs it merely received
  nor those still queued, taken back, or returned to the queue;
- the assigner hears about a handoff once (`_told`), on the handoff's own causal chain (so the chain caps
  count every wake it causes);
- when the member stops on the same handoff again after the assigner was told, the user gets one notice instead.
"""
import json
import logging

from . import db, dispatch, mail
from .adapters.opencode import names_key
from .config import HUMAN, HUB, info_on
from .tools import ToolError

log = logging.getLogger(__name__)

REPLY_LIMIT = 2000  # characters of the member's last reply carried in a notice


def enabled(cfg: dict | None) -> bool:
    return bool(cfg and cfg.get("stall_notice", True) and info_on(cfg))


def _rejected_cmd(conn, agent_id: str, session: str | None, started_at: float) -> str | None:
    """The command whose reject cut the turn short, if the log shows one (';'-suffixed, else None). Kept small on
    purpose: the approvals table is the only record, and only worth one query."""
    if not session:
        return None
    rej = db.row(conn.execute(
        "select action, resources from approvals where agent_id=? and vendor_session=? and state='decided'"
        " and decision='reject' and decided_at>=? order by decided_at desc limit 1",
        (agent_id, session, started_at)))
    if rej is None:
        return None
    try:
        resources = json.loads(rej["resources"] or "[]")
    except ValueError:
        resources = []
    if not isinstance(resources, list):
        resources = [resources]
    auto = rej["action"] == "shell" and names_key(resources)
    cmd = " ".join([str(r) for r in resources]).strip()[:160]
    return f"; command `{cmd}` was {'auto-rejected by the shell policy' if auto else 'rejected by the user'}"


def _ending(conn, turn: dict, end) -> str:
    if end.status == "succeeded":
        prog = conn.execute("select 1 from messages where turn_id=? and kind='done'"
                            " and coalesce(outcome, 'completed') = 'progress'", (turn["id"],)).fetchone()
        return "ended its turn after a progress report" if prog else "ended its turn without xmuse_done"
    if end.status == "failed":
        return f"turn failed: {end.error or 'no error recorded'}"
    extra = ""
    if end.status == "interrupted":
        extra = _rejected_cmd(conn, turn["agent_id"], end.session, turn["started_at"]) or ""
    return f"turn interrupted: {end.error or 'no error recorded'}{extra}"


def _last_reply(end) -> str:
    """The member's last assistant text, so the assigner need not wake it to ask what happened (A3)."""
    reply = (getattr(end, "reply", None) or "").strip()
    if not reply:
        return ""
    if len(reply) > REPLY_LIMIT:
        reply = reply[:REPLY_LIMIT] + " …(truncated)"
    return f"\nIts last reply:\n{reply}"


def _told(conn, agent: str) -> tuple[set[int], set[int]]:
    """The handoffs of `agent` its assigners were told about, and those the user was told about after that. The key of a
    notice, `stall:<agent>:<id>[,<id>...][:human]`, names what it covered."""
    prefix, told, again = f"stall:{agent}:", set(), set()
    for (key,) in conn.execute("select idem_key from messages where sender=? and substr(idem_key, 1, ?)=?",
                               (HUB, len(prefix), prefix)):
        ids = key[len(prefix):].removesuffix(":human")
        (again if key.endswith(":human") else told).update(int(i) for i in ids.split(",") if i.isdigit())
    return told, again


def on_turn_end(conn, cfg: dict | None, turn: dict, end) -> None:
    """The single T7 hook (called from engine._on_end). Notifies each assigner once; never raises: the rest of the
    turn's bookkeeping runs after it."""
    if not enabled(cfg):
        return
    try:
        _notify(conn, cfg, turn, end)
    except Exception:  # a notice must never break the turn's end
        log.exception("stall notice for turn %s failed", turn.get("id"))


def _notify(conn, cfg: dict, turn: dict, end) -> None:
    pending = dispatch.owed(conn, turn["agent_id"])
    if not pending:
        return
    by_sender: dict[str, list] = {}
    for m in pending:
        by_sender.setdefault(m["sender"], []).append(m["id"])
    roster = mail.agents(conn)
    h = dispatch.host(conn)
    agent = turn["agent_id"]
    dm = mail.dm_id(agent, HUMAN)
    ending, reply = _ending(conn, turn, end), _last_reply(end)
    told, again = _told(conn, agent)
    for sender, ids in by_sender.items():
        what = ", ".join(f"#{i}" for i in ids)
        text = (f"[hub] {agent} stopped without handing back handoff {what}: {ending}."
                f" Decide: resend, reassign, or ask the user.{reply}")
        # one notice per handoff: a new one is news (the notice lists the older ones too), a repeat is not
        key = f"stall:{agent}:{','.join(map(str, ids))}"
        repeat = told.issuperset(ids)
        target = None if sender == HUMAN else (sender if sender in roster else h)
        try:
            if target is None or target == HUMAN:
                if not repeat:
                    mail.notice(conn, dm, text, idem=key)
            elif repeat:
                # the assigner was told and the member stopped on it again: another wake would only start the
                # same loop over, so the user decides (once)
                if not again.issuperset(ids):
                    mail.notice(conn, dm, f"[hub] {agent} stopped again without handing back handoff {what}"
                                          f" after {target} was told: {ending}. Over to you: resend, reassign,"
                                          f" or drop it.{reply}", idem=f"{key}:human")
            else:
                # hub-originated (e.g. review) goes to the host; mentions wake whoever can run. `follows` keeps
                # the notice on the handoff's chain, so the chain caps see every wake it leads to
                mail.send(conn, cfg, HUB, target, text, mentions=[target], idem=key, follows=ids[-1])
        except ToolError:
            try:
                mail.notice(conn, dm, text, idem=key)
            except ToolError:
                pass
