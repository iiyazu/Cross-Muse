"""Evidence for `xmuse_done` and the reviewer gate (contract XMUSE2-VIEW-API 8.5, package T5).

An agent that finishes may attach evidence: [{kind: test|diff|command, ref, result}]. The hub checks it against the
turn's own log, the one thing the agent cannot edit afterwards:
  test / command  the whole command line (outer whitespace and a known shell wrapper aside) was run in this turn, and
                  the exit code, or the output when the tool reports no code, of its last run agrees with the claimed
                  result. A run whose log shows no result only proves that it ran (RAN_ONLY): unverified, not a lie;
  diff            an edit tool changed the path in this turn. What a shell command wrote leaves no such event: the
                  done is refused before it is recorded, so the agent can check the file with a command instead.
What each vendor's log gives (see parse functions): Claude exit codes of Bash (is_error + "Exit code N"), writes of
Write/Edit/MultiEdit; OpenCode shell exit codes only when the tool metadata or output states one, writes from the
edit tools and from each step's `files`; dsh shell output only (no exit code), writes from its write/edit tools.
No readable log (polled desktop/foreground members, unknown adapter): unverified, "transcript unavailable".

After a finished task the review gate hands the work to a reviewer member before the chain ends (request_review).
"""
import json
import re
import shlex
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import db
from .config import HUB, info_on
from .tools import ToolError
from .transcript import _blocks_text

UNAVAILABLE = "transcript unavailable"
RAN_ONLY = "ran in this turn, but its result cannot be checked"
NO_EDIT = "diff not written in this turn"
CLAUDE_SHELL, CLAUDE_WRITE = {"Bash", "PowerShell"}, {"Write", "Edit", "MultiEdit", "NotebookEdit"}
OC_SHELL, OC_WRITE = {"shell", "bash", "command"}, {"edit", "write", "patch", "apply_patch", "multiedit"}
DSH_SHELL = {"pwsh", "powershell", "bash", "shell", "cmd"}
DSH_WRITE = {"write", "edit", "multiedit", "patch", "apply_patch"}
PATH_KEYS = ("file_path", "filePath", "path", "filepath", "file", "notebook_path")


@dataclass
class Call:
    kind: str                # shell | write
    text: str                # the command line, or the path written
    exit: int | None = None  # None: the log states no exit code
    failed: bool = False     # the tool itself reported an error
    output: str = ""
    partial: bool = False    # the log holds only part of the output, or none of it (T3 withholds or truncates it)
    native_exit: bool = False  # structured provider exitCode; not inferred from program stdout
    artifact_hashes: dict[str, str] | None = None  # independent host verifier only
    ended: bool = True  # False: the log has no result of the call (still running, or denied)


# ---- reading a turn's log -------------------------------------------------------------------------------------

def _objs(lines):
    """JSON objects of a JSONL stream; lines that are not JSON objects are skipped."""
    for line in lines:
        line = line.strip()
        if line.startswith("{"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                yield o


_EXIT = re.compile(r"(?i)\bexit(?:ed)?(?:\s+(?:with|code|status))*\s*[:=]?\s*(-?\d+)")


def _exit_in(text: str) -> int | None:
    m = _EXIT.findall(text or "")
    return int(m[-1]) if m else None


def _path_of(inp) -> str:
    return next((str(inp[k]) for k in PATH_KEYS if isinstance(inp, dict) and isinstance(inp.get(k), str)), "")


def _patch_paths(inp) -> list[str]:
    """Files named by an apply_patch style body ('*** Update File: x')."""
    texts = [v for v in inp.values() if isinstance(v, str)] if isinstance(inp, dict) else [str(inp)]
    return [p.strip() for t in texts for p in re.findall(r"\*\*\* (?:Add|Update) File: (.+)", t)]


def claude(lines, since: float | None = None) -> list[Call] | None:
    """`claude -p --output-format stream-json` run log, or a Claude Code session transcript (same record shapes;
    `since` keeps only records stamped at or after it)."""
    calls, by_id, n = [], {}, 0
    for o in _objs(lines):
        n += 1
        ts = o.get("timestamp")
        if since and isinstance(ts, str) and datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() < since:
            continue
        content = (o.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for c in content:
            if not isinstance(c, dict):
                continue
            if o.get("type") == "assistant" and c.get("type") == "tool_use" and c.get("id") not in by_id:
                inp = c.get("input") or {}
                if c.get("name") in CLAUDE_SHELL:
                    call = Call("shell", str(inp.get("command", "")), ended=False)
                    background = bool(inp.get("run_in_background"))  # its result only says that it was started
                elif c.get("name") in CLAUDE_WRITE:
                    call, background = Call("write", _path_of(inp), ended=False), False
                else:
                    continue
                by_id[c["id"]] = call, background
                calls.append(call)
            elif o.get("type") == "user" and c.get("type") == "tool_result" and c.get("tool_use_id") in by_id:
                (call, background), text = by_id[c["tool_use_id"]], _blocks_text(c.get("content"))
                call.output, call.failed, call.ended = text, bool(c.get("is_error")), True
                m = re.match(r"\s*Exit code (-?\d+)", text)
                call.exit = int(m[1]) if m else (0 if call.kind == "shell" and not call.failed and not background else None)
    return calls if n else None


def opencode(lines) -> list[Call] | None:
    """The run log is the hub's copy of the server's SSE events: session.tool.{input.started,called,success,...}."""
    calls, names, by_id, patched, n = [], {}, {}, {}, 0
    for o in _objs(lines):
        n += 1
        typ, d = o.get("type", ""), o.get("data") or {}
        cid = d.get("id")
        if typ == "session.tool.input.started":
            names[cid] = d.get("name")
        elif typ == "session.tool.called":
            name, inp = names.get(cid) or d.get("name"), d.get("input") or {}
            if name in OC_SHELL:
                by_id[cid] = Call("shell", str(inp.get("command") or inp.get("cmd") or ""), ended=False)
            elif name in OC_WRITE:
                by_id[cid] = Call("write", _path_of(inp), ended=False)
                patched[cid] = _patch_paths(inp)  # written only if the call succeeds
            else:
                continue
            calls.append(by_id[cid])
        elif typ == "session.tool.success" and cid in by_id:
            call, meta = by_id[cid], d.get("metadata") or {}
            call.output, call.ended = _blocks_text(d.get("content")), True
            calls.extend(Call("write", p) for p in patched.get(cid, ()))
            call.exit = next((meta[k] for k in ("exit", "exitCode", "exit_code") if isinstance(meta.get(k), int)),
                             _exit_in(call.output) if call.kind == "shell" else None)
            calls.extend(Call("write", f["file"]) for f in meta.get("files") or [] if isinstance(f, dict)
                         and isinstance(f.get("file"), str))
        elif typ.startswith("session.tool.") and typ.endswith(("error", "failed")) and cid in by_id:
            by_id[cid].failed = by_id[cid].ended = True
            by_id[cid].output = json.dumps(d.get("error") or d.get("message") or "")
        elif typ == "session.step.ended":  # the files this step changed, whatever tool changed them
            calls.extend(Call("write", f) for f in d.get("files") or [] if isinstance(f, str))
    return calls if n else None


def dsh(lines) -> list[Call] | None:
    """`dsh --json` NDJSON run log: tool_call / tool_result pairs by callId; shell results carry no exit code."""
    calls, by_id, patched, n = [], {}, {}, 0
    for o in _objs(lines):
        n += 1
        if o.get("type") == "tool_call":
            inp = o.get("input") or {}
            if o.get("tool") in DSH_SHELL:
                call = Call("shell", str(inp.get("command", "")), ended=False)
            elif o.get("tool") in DSH_WRITE:
                call = Call("write", _path_of(inp), ended=False)
                patched[o.get("callId")] = _patch_paths(inp)  # written only if the call succeeds
            else:
                continue
            by_id[o.get("callId")] = call
            calls.append(call)
        elif o.get("type") == "tool_result" and o.get("callId") in by_id:
            call = by_id[o["callId"]]
            call.output, call.failed, call.ended = str(o.get("result", "")), o.get("status") == "error", True
            calls.extend(Call("write", p, failed=call.failed) for p in patched.get(o["callId"], ()))
            call.exit = _exit_in(call.output) if call.kind == "shell" else None
    return calls if n else None


def t3_bridge(lines) -> list[Call] | None:
    """`xmuse-bridge.ts` JSONL stream: `run_started` / `turn_item` events flushed while the turn runs. T3's thread
    projection withholds command output; the bridge fetches it per item, and says so when it could not
    (`outputOmitted`) or when T3 cut it (`outputTruncated`: T3 keeps the head, so a summary line at the end is lost)."""
    calls, n = [], 0
    for o in _objs(lines):
        n += 1
        if o.get("event") != "turn_item":
            continue
        it = o.get("item") or {}
        typ, st = it.get("type"), it.get("status")
        if typ == "command_execution":
            cmd, out = str(it.get("input") or ""), str(it.get("output") or "")
            raw_exit = it.get("exitCode")
            # T3 also emits its own successful workspace setup as a command_execution.
            setup = "native-item:workspace-preparation%3A" in str(it.get("id", ""))
            native_exit = type(raw_exit) is int and not setup
            code = raw_exit if native_exit else _exit_in(out)  # legacy xmuse_done keeps textual fallback
            failed = st != "completed" or bool(it.get("outputIndicatesFailure"))
            partial = bool(it.get("outputTruncated")) or bool(it.get("outputOmitted"))
            calls.append(Call("shell", cmd, exit=code, failed=failed, output=out, partial=partial,
                              native_exit=native_exit))
        elif typ == "file_change":
            failed = st != "completed"
            changes = [c for c in (it.get("changes") or []) if isinstance(c, dict) and isinstance(c.get("path"), str)]
            if changes:
                calls.extend(Call("write", c["path"], failed=failed) for c in changes)
            elif isinstance(it.get("fileName"), str) and it["fileName"]:
                calls.append(Call("write", it["fileName"], failed=failed))
    return calls if n else None


def _state_dir(conn) -> Path | None:
    f = next((r[2] for r in conn.execute("pragma database_list") if r[1] == "main"), "")
    return Path(f).parent if f else None


def calls_of(conn, turn: dict | None) -> list[Call] | None:
    """What the agent did in `turn`, or None when its log cannot be read."""
    if not turn:
        return None
    try:
        if turn["adapter"] == "claude_channel":  # a live TUI: no run log, the session's own transcript has it
            r = conn.execute("select s.vendor_session from sessions s where s.id=?", (turn["session_id"],)).fetchone()
            f = next(iter((Path.home() / ".claude" / "projects").glob(f"*/{r[0]}.jsonl")), None) if r and r[0] else None
            if f is None:
                return None
            with f.open(encoding="utf-8", errors="replace") as fh:
                return claude(fh, turn["started_at"] - 1)
        if turn["adapter"] == "native_milestone":
            return [Call("shell", r["command"], exit=r["exit_code"], failed=not r["complete"],
                         partial=not r["complete"], native_exit=type(r["exit_code"]) is int,
                         artifact_hashes=json.loads(r["hashes"])) for r in db.rows(conn.execute(
                             "select * from native_milestone_receipts where turn_id=? order by id", (turn["id"],)))]
        parse = {"claude_resume": claude, "opencode": opencode, "dsh": dsh, "t3_bridge": t3_bridge}.get(turn["adapter"])
        state = _state_dir(conn)
        f = state and state / "runs" / f"turn-{turn['id']}.jsonl"
        if parse is None or not f or not f.exists():
            return None
        with f.open(encoding="utf-8", errors="replace") as fh:
            return parse(fh)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


# ---- checking claims ------------------------------------------------------------------------------------------

_SHELL_RUN = re.compile(r"(?:(?:/usr)?/bin/)?(?:ba|z)?sh -l?c (.+)", re.S)


def _cmd(s: str) -> str:
    """The command as typed. Codex reports the launch string (/bin/bash -lc '<command>', in single or double quotes):
    that one wrapper around exactly one argument is taken off. Nothing inside the command is parsed or normalised:
    whitespace within quotes is part of an argument."""
    s = str(s).strip()
    m = _SHELL_RUN.fullmatch(s)
    if not m:
        return s
    if q := re.fullmatch(r'"((?:[^"\\]|\\.)*)"', m[1], re.S):  # shlex keeps the backslash of \$ and \`
        return re.sub(r'\\([$`"\\])', r"\1", q[1]).strip()
    try:
        args = shlex.split(m[1])
    except ValueError:
        return s
    return args[0].strip() if len(args) == 1 else s


def _path(p: str) -> str:
    p = str(p).strip().replace("\\", "/")
    m = re.match(r"/mnt/([A-Za-z])/(.*)", p)  # WSL and Windows spell one file two ways
    p = f"{m[1]}:/{m[2]}" if m else p
    return re.sub(r"^(\./)+", "", p).lower()


def _same_file(a: str, b: str) -> bool:
    a, b = _path(a), _path(b)
    return bool(a and b) and (a == b or a.endswith("/" + b) or b.endswith("/" + a))


_FAIL_OUT = re.compile(r"(?i)\bnot ok\b|\b[1-9]\d*\s+(?:failed|failures?|errors?)\b|^FAILED\b|\bFAIL\b|Traceback \(most"
                       r" recent call last\)|\bAssertionError\b|npm ERR!|Command not found|is not recognized as", re.M)
_FAILN = re.compile(r"(?i)\b[1-9]\d*\s+(?:failed|failures?|errors?)\b")
# zero-count summary lines: node's "ℹ fail 0", "failures: 0", "0 failed" (dev room 10-12: a passing run read as failed)
_ZERO_OUT = re.compile(r"(?i)\b(?:fail(?:ed|ures?)?|errors?)\b\s*[:=]?\s*0\b|\b0\s+(?:failed|failures?|errors?)\b")
_ZERO_FAIL = re.compile(r"(?i)\b(?:0|no|zero|without)\s+(?:failed|failures?|errors?)\b")
_PASS = re.compile(r"(?i)\b(?:pass(?:ed|es|ing)?|ok|success(?:ful(?:ly)?)?|succeeded|green|clean)\b")
_FAILW = re.compile(r"(?i)\b(?:fail(?:ed|s|ing|ure|ures)?|errors?|non-?zero|red|broken)\b")


def _claim(result: str):
    """What the agent claims about a command: an exit code (int), 'pass', 'fail', or None (nothing checkable)."""
    result = result or ""
    m = _EXIT.search(result)
    if m:
        return int(m[1])
    if _FAILN.search(result):
        return "fail"
    result = _ZERO_FAIL.sub("", result)
    if _PASS.search(result):
        return "pass"
    return "fail" if _FAILW.search(result) else None


def _mismatch(c: Call, it: dict) -> str | None:
    """Why one run of the command contradicts the claimed result, or does not show it (RAN_ONLY); None when it backs it."""
    result = it.get("result", "")
    claim, shown = _claim(result), f"{it['ref']!r} claimed {result!r}"
    ran = f"{RAN_ONLY}: {it['ref']!r}"
    if not c.ended:
        return f"{ran}, the log has no result of it"
    if claim is None and result.strip():  # prose the hub cannot compare: only a clean exit speaks for it
        return None if c.exit == 0 and not c.failed else f"{ran}, state its exit code as the result"
    if claim is None:
        claim = "pass"  # evidence backs a claim of success
    if isinstance(claim, int):
        if c.exit is not None and c.exit != claim:
            return f"{shown} but exited {c.exit}"
        claim = "pass" if claim == 0 else "fail"
    if claim == "pass":
        if c.exit not in (0, None):
            return f"{shown} but exited {c.exit}"
        if c.failed:
            return f"{shown} but the tool reported an error"
        if c.exit is None and _FAIL_OUT.search(_ZERO_OUT.sub("", c.output)):
            return f"{shown} but its output shows failures"
        if c.exit is None and c.partial:
            return f"{ran}, its exit code is unknown and its output is missing or truncated"
        if c.exit is None and not _PASS.search(c.output) and not _ZERO_OUT.search(c.output):
            return f"{ran}, the log has no exit code and its output does not say"
    elif c.exit == 0 and not c.failed:
        return f"{shown} but exited 0"
    elif c.exit is None and not c.failed and not _FAIL_OUT.search(_ZERO_OUT.sub("", c.output)):
        return f"{ran}, the log has no exit code and its output does not say"
    return None


def _check_command(calls: list[Call], it: dict) -> str | None:
    """The last run of exactly this command decides: an earlier pass does not outweigh a later failure."""
    ref = _cmd(it["ref"])
    last = next((c for c in reversed(calls) if c.kind == "shell" and ref and _cmd(c.text) == ref), None)
    if last is None:
        return f"{it['kind']} not run in this turn: {it['ref']!r} (ref must be the whole command line as it ran)"
    return _mismatch(last, it)


def _check_one(calls: list[Call], it: dict) -> str | None:
    if it["kind"] == "diff":
        if not any(c.kind == "write" and c.ended and not c.failed and _same_file(c.text, it["ref"]) for c in calls):
            return f"{NO_EDIT}: {it['ref']!r}"
        return None
    return _check_command(calls, it)


def check(conn, turn: dict | None, items: list[dict]) -> tuple[str, list[str]]:
    """(status, problems) for evidence given in `turn`. Read-only."""
    calls = calls_of(conn, turn)
    if calls is None:
        return "unverified", [UNAVAILABLE]
    problems = [p for it in items if (p := _check_one(calls, it))]
    return ("unverified", problems) if problems else ("verified", [])


def contradicted(problems: list | None) -> list:
    """The problems that count against the agent: not a log that is missing or shows no result. Matched at the start:
    the rest of a problem quotes the agent's own words."""
    return [p for p in problems or [] if not str(p).startswith((UNAVAILABLE, RAN_ONLY))]


def require_edits(problems: list[str]) -> None:
    """Let the caller correct missing references before consuming the final receipt."""
    if missing := [p for p in problems if p.startswith(("test not run in this turn:", "command not run in this turn:"))]:
        raise ToolError("invalid_arguments", "Not recorded. Retry xmuse_done with the exact full command "
                        "(including cd, flags and pipelines), or run the check first: " + "; ".join(missing))
    if missing := [p for p in problems if p.startswith(NO_EDIT)]:
        raise ToolError("invalid_arguments", (
            f"not recorded, no edit event in this turn's log (未记录编辑，请核验): {'; '.join(missing)}. If a shell command "
            "wrote the file, run a command now that checks its content, then call xmuse_done again with evidence "
            "kind=command, ref = that whole command line, result = its exit code (e.g. 'exit 0'). If you did not change "
            "it this turn, leave that diff out."))


# ---- storage and view -----------------------------------------------------------------------------------------

def record(conn, message_id: int, items: list[dict], status: str, problems: list[str]) -> None:
    """Inside the caller's transaction, with the done message."""
    conn.execute("insert or replace into evidence(message_id, items, status, problems, checked_at) values(?,?,?,?,?)",
                 (message_id, json.dumps(items, ensure_ascii=False), status, json.dumps(problems, ensure_ascii=False),
                  db.now()))


def status(conn, message_id: int) -> tuple[str, list[str]]:
    """('verified' | 'unverified' | 'none', problems) of a done message; the dispatch package turns a failed
    check into outcome 'blocked'."""
    r = conn.execute("select status, problems from evidence where message_id=?", (message_id,)).fetchone()
    return (r[0], json.loads(r[1])) if r else ("none", [])


def items(conn, message_id: int) -> list[dict]:
    r = conn.execute("select items from evidence where message_id=?", (message_id,)).fetchone()
    return json.loads(r[0]) if r else []


def view_fields(conn, message_id: int) -> dict:
    s, problems = status(conn, message_id)
    return {"evidence_status": s, "evidence_problems": problems}


# ---- reviewer gate --------------------------------------------------------------------------------------------

def reviewer_for(conn, agent_id: str) -> str | None:
    """The member who reviews `agent_id`'s finished work: the reviewer (role) with the smallest id."""
    r = conn.execute("select id from agents where removed=0 and lower(trim(role))='reviewer' and id!=? order by id"
                     " limit 1", (agent_id,)).fetchone()
    return r and r[0]


def _clip(s: str, n: int) -> str:
    s = str(s).strip()
    return s if len(s) <= n else s[:n] + " ..."


def review_body(conn, agent_id: str, message_id: int, summary: str) -> str:
    st, problems = status(conn, message_id)
    ev = items(conn, message_id)
    lines = [f"REVIEW REQUEST from the hub: {agent_id} finished its work (done #{message_id}, next: none). "
             "The work counts as finished only after you have reviewed it.",
             f"Summary: {_clip(summary, 1200)}",
             f"Evidence (hub check: {st}):" if ev else "Evidence: none given."]
    lines += [f"- {e['kind']} {_clip(e['ref'], 300)}" + (f" -> {_clip(e['result'], 200)}" if e.get("result") else "")
              for e in ev[:20]]
    lines += [f"Problems found by the hub: {_clip('; '.join(problems), 800)}"] if problems else []
    lines.append("Check the work yourself (read the changes, rerun what the evidence claims). Then either send "
                 f"{agent_id} what must be fixed (xmuse_send), or call xmuse_done(next=\"none\") to accept it.")
    return "\n".join(lines)


def _already_reviewed(conn, agent_id: str, reviewer: str, message_id: int) -> bool:
    """True only when `reviewer` explicitly accepted this chain (latest non-notice message is a done ending with
    `next: none`) AND every turn of `agent_id` since that acceptance has a readable log with no write/shell calls."""
    row = conn.execute("select chain_id, turn_id from messages where id=?", (message_id,)).fetchone()
    if not row or row[0] is None:
        return False
    chain_id, turn_id = row[0], row[1]
    rev = conn.execute(
        "select id, kind, body, created_at, turn_id from messages where chain_id=? and sender=? and kind!='notice'"
        " and id<? order by id desc limit 1", (chain_id, reviewer, message_id)).fetchone()
    if rev is None or rev[1] != "done" or not str(rev[2] or "").rstrip().endswith("\nnext: none"):
        return False  # reviewer has not explicitly accepted with done(next=none)
    if any(e.get("kind") == "diff" for e in items(conn, message_id)):
        return False  # the agent reports new file changes to review
    rev_turn_id = rev[4]
    if rev_turn_id is not None:
        turns = db.rows(conn.execute(
            "select * from turns where agent_id=? and chain_id=? and (id=? or id>?)"
            " order by id", (agent_id, chain_id, turn_id or -1, rev_turn_id)))
    else:
        turns = db.rows(conn.execute(
            "select * from turns where agent_id=? and chain_id=? and (id=? or started_at>?)"
            " order by id", (agent_id, chain_id, turn_id or -1, rev[3])))
    if turn_id and not any(t["id"] == turn_id for t in turns):
        t = db.row(conn.execute("select * from turns where id=?", (turn_id,)))
        if t:
            turns.append(t)
    if not turns:
        return False  # no turn record to verify against: err toward re-review
    for t in turns:
        calls = calls_of(conn, t)
        if calls is None:
            return False  # unreadable/missing turn log (e.g. foreground member): cannot prove no changes
        if any(c.kind in ("write", "shell") and not c.failed for c in calls):
            return False  # write or shell command ran after reviewer accepted: re-review
    return True


def request_review(conn, cfg: dict, agent_id: str, message_id: int, summary: str, nxt: str) -> str | None:
    """Review gate: when `agent_id` ends a task (next none) and the room has a reviewer who is not the agent, hand the
    work to that reviewer instead of ending the chain. Returns the reviewer's id, or None when the gate stays shut.
    Runs outside any transaction (it sends a message)."""
    if not cfg.get("review_gate", True) or not info_on(cfg) or nxt.strip().lower() != "none":
        return None
    me = conn.execute("select role from agents where id=? and removed=0", (agent_id,)).fetchone()
    if me is None or (me[0] or "").strip().lower() == "reviewer":
        return None  # the reviewer's own done ends the chain
    reviewer = reviewer_for(conn, agent_id)
    if reviewer is None or _already_reviewed(conn, agent_id, reviewer, message_id):
        return None
    from . import mail
    st, problems = status(conn, message_id)
    mail.send(conn, cfg, HUB, reviewer, review_body(conn, agent_id, message_id, summary), "handoff", why={
        "what": f"Review {agent_id}'s finished work (done #{message_id})",
        "why": "room policy review_gate: finished work is reviewed before the task counts as done",
        "tradeoff": "costs one reviewer wake; catches claims nobody checked",
        "open_questions": f"evidence {st}" + (f": {'; '.join(problems)}" if problems else ""),
        "next_action": f"accept with xmuse_done(next=none) or send {agent_id} the defects"},
        idem=f"review:{message_id}", follows=message_id)  # a review loop stays on one chain (revisit cap)
    return reviewer
