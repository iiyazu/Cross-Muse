"""The 8 model-facing tools (design §4.3; xmuse_approve is for the desktop coordinator only): schemas and validation.

Schemas live here only; `xmuse init` writes them to <state>/tools.json for the shim.
Validation is ported from v1 room_mcp_server._validate_tool_call/_schema_violation, plus
type checks: errors name the field and the allowed values, because some hosts call MCP
tools through a wrapper and never see the schema (#470).
"""
import copy

DECLARE = ["decision", "assumption", "question"]  # kinds that create an active alignment entry
KINDS = ["message", "handoff", "review_request", *DECLARE]
SCOPE = ("global (or all) | role:<role> | module:<name> (only agents working on that module see it) | thread (default); "
         "kind=handoff: module:<name>[,<name>...] = the modules the assignee owns")
EVIDENCE = ["test", "diff", "command"]  # kinds of xmuse_done evidence (evidence.py checks them)
WHY_FIELDS =["what", "why", "tradeoff", "open_questions", "next_action"]


def _s(desc):
    return {"type": "string", "description": desc}


TOOLS = [
    {"name": "xmuse_whoami", "description": "Who you are in xmuse: id, role, peers, your threads.",
     "inputSchema": {"type": "object", "properties": {}, "required": []}},
    {"name": "xmuse_send",
     "description": "Send a message. to = peer id (DM), 'human', or a group thread like '#task'. In a group, list the peers "
                    "who must act in `mentions`: a plain message wakes only them.",
     "inputSchema": {"type": "object", "required": ["to", "body"], "properties": {
         "to": _s("peer id, 'human', or '#thread'"),
         "body": _s("message text"),
         "kind": {"type": "string", "enum": KINDS, "description": "default message; decision/assumption/question "
                                                                  "also record a shared entry"},
         "mentions": {"type": "array", "items": {"type": "string"}, "description": "peers to wake (groups)"},
          "reply_to": {"type": "integer", "description": "answer this message id: whoever it mentioned, DM'd or "
                       "handed work to is woken (a reply to the user's own message marks it for_me instead)"},
         "members": {"type": "array", "items": {"type": "string"},
                     "description": "Only effective when this message creates a new '#group': makes it a private group "
                                    "of you, the user and these peers (others cannot see or write to it). Ignored if "
                                    "the group already exists."},
         "scope": _s("entry scope: " + SCOPE),
         "supersedes": _s("entry id (E7) this decision/assumption/question replaces"),
         "resolves": {"type": "array", "items": {"type": "string"}, "description": "question/assignment ids resolved"},
         "depends_on": {"type": "array", "items": {"type": "string"}, "description": "entry ids (handoff only)"},
         "notify": {"type": "string", "enum": ["batch", "now"], "description": "handoff from the room's host only: "
                    "now = wake me as soon as this task comes back; default batch (once all handed-out tasks are back)"},
         "on_behalf_of": {"type": "string", "enum": ["human"], "description": "Coordinator (desktop) sessions only. "
                          "Use only when the user explicitly asked for this message to go out in their name; "
                          "quote their words. Default is to send as yourself."},
         "why": {"type": "object", "additionalProperties": False,
                 "description": "Why-First handoff; required when kind=handoff",
                 "properties": {k: {"type": "string"} for k in WHY_FIELDS}},
     }}},
    {"name": "xmuse_inbox", "description": "Your messages, mentions first.",
     "inputSchema": {"type": "object", "required": [], "properties": {
         "unread_only": {"type": "boolean", "description": "default true"}}}},
    {"name": "xmuse_ack", "description": "Mark messages handled, optionally with an outcome (e.g. review verdict).",
     "inputSchema": {"type": "object", "required": ["ids"], "properties": {
         "ids": {"type": "array", "items": {"type": "integer"}},
         "outcome": _s("short result")}}},
    {"name": "xmuse_thread",
     "description": "Read-only lookup of an authorized thread's chat history (including earlier passive or already-read messages); filter with `query` or paginate older messages with `before`.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {
         "id": _s("thread id, e.g. '#task' or 'dm:a+b'"), "query": _s("text to search for"),
         "limit": {"type": "integer", "description": "default 20 (max 200)"},
         "before": {"type": "integer", "description": "return messages with id < before for older history"}}}},
    {"name": "xmuse_leave_thread", "description": "Leave a private group you are in (you cannot leave public groups).",
     "inputSchema": {"type": "object", "required": ["thread"], "properties": {"thread": _s("private group id, e.g. '#x'")}}},
    {"name": "xmuse_context", "description": "Your alignment view: active decisions, assumptions, open questions, "
                                             "work assigned to you.",
     "inputSchema": {"type": "object", "required": [], "properties": {"topic": _s("only this thread (e.g. '#task')")}}},
    {"name": "xmuse_done", "description": "End your turn with the exit check: summary and who moves next.",
     "inputSchema": {"type": "object", "required": ["summary", "next"], "properties": {
         "summary": _s("what you did"),
         "next": _s("peer id or 'human' who must act next, or 'none' if the work is finished"),
         "outcome": {"type": "string", "enum": ["completed", "needs_alignment", "blocked", "progress"],
                     "description": "default completed (done as asked, nothing new to agree on); needs_alignment: a "
                                    "contract, convention or decision must change or an assumption affects others; "
                                    "blocked: you cannot go on, or checks fail; progress: an interim report"},
         "answers": {"type": "array", "items": {"type": "integer"},
                     "description": "ids of the handoff messages this result hands back, e.g. [10] (message ids, not E "
                                    "numbers); the others stay open. Leave it out when this turn brought you one "
                                    "handoff or none; required when it brought several"},
         "stage": {"type": "string", "enum": ["plan", "part", "integrated", "fix"],
                   "description": "only in a plan-split-integrate run: the phase you finish (planner: plan, "
                                  "integrated; executor: part, fix)"},
         "declares": {"type": "array", "description": "decisions/assumptions/questions others will depend on; one decision per cross-module convention (representation, units, errors, ordering, output format)",
                      "items": {"type": "object", "additionalProperties": False, "required": ["kind", "statement"],
                                "properties": {"kind": {"type": "string", "enum": DECLARE}, "statement": _s("one sentence"),
                                               "scope": _s(SCOPE), "supersedes": _s("entry id (E7) replaced")}}},
         "evidence": {"type": "array", "description": "what backs your claim of success; the hub checks it against "
                                                      "this turn's log. diff: a file you changed with an edit tool "
                                                      "this turn. For a file a shell command wrote, run a command that "
                                                      "checks its content and give that command with its exit code. "
                                                      "test/command: only the last run of that exact command counts",
                      "items": {"type": "object", "additionalProperties": False, "required": ["kind", "ref"],
                                "properties": {"kind": {"type": "string", "enum": EVIDENCE},
                                               "ref": _s("the whole command line exactly as you ran it (test, command) or the file path (diff)"),
                                               "result": _s("the result you claim, e.g. 'passed', 'exit 0'")}}}}}},
    {"name": "xmuse_share", "description": "Share a private message the user sent you with a peer or thread. Needs the "
                                           "user's approval unless they already allowed it.",
     "inputSchema": {"type": "object", "required": ["message_id", "to", "why"], "properties": {
         "message_id": {"type": "integer", "description": "id of the user's DM to you"},
         "to": _s("peer id or '#thread'"), "why": _s("why they need it")}}},
    {"name": "xmuse_approve", "description": "Coordinator (desktop) sessions only: relay the user's decision on a "
                                             "held command (the hub's 'asks permission' notice). Only after the user "
                                             "said so in this conversation; quote their words in user_said.",
     "inputSchema": {"type": "object", "required": ["id", "decision", "user_said"], "properties": {
         "id": _s("approval id from the notice, e.g. per_9"),
         "decision": {"type": "string", "enum": ["once", "always", "reject"]},
         "user_said": _s("the user's own words, verbatim")}}},
]
MILESTONE_TOOL = {"name": "xmuse_dependency",
     "description": "Manage intermediate dependencies in this room. need: state what a step lacks without guessing a producer. "
                    "requests: find your assigned or available needs. claim: supply a need as its producer. "
                    "wait: name a known producer. publish: release validated facts before finishing the larger task. "
                    "pull: read only this step's current facts at a safe point. adopt: confirm the exact revision used. "
                    "check: compare a revision before integrating.",
     "inputSchema": {"type": "object", "required": ["action", "thread"], "properties": {
         "action": {"type": "string", "enum": ["wait", "publish", "check", "requests", "need", "claim", "pull", "adopt"]},
         "thread": _s("current room thread"),
         "step": _s("stable key of the consumer's dependent step"),
         "producer": _s("specific teammate for a known wait"),
         "consumer": _s("requester of the need being claimed"),
         "candidate": _s("optional peer asked to claim a new need: told at once if it is working in this thread, else woken"),
         "requirement": _s("what fact or artifact is missing and why (need, max 600 characters)"),
         "key": _s("shared artifact key (wait/claim/publish)"),
         "version": {"type": "integer", "description": "published/used revision"},
         "digest": _s("exact verified pack digest returned by pull or the wake pack (adopt)"),
         "assumption": _s("consumer's local assumption to recheck if this step changes (need/adopt)"),
         "facts": _s("necessary downstream facts, not a transcript (publish, max 1200 characters)"),
         "test": _s("exact successful test command observed in your running turn (publish)")
     }}}
BY_NAME = {t["name"]: t for t in TOOLS}
INFO_FIELDS = ("scope", "supersedes", "resolves", "depends_on", "why", "notify")


def tools_for(cfg: dict) -> list[dict]:
    """The tools agents get. Info layer off (T14, group T-plain): plain messages only, so nothing is offered that
    would be refused or ignored: no entry kinds or their fields, no declares, no xmuse_context."""
    if cfg.get("info_layer", "on") != "off":
        return [*TOOLS, MILESTONE_TOOL] if cfg.get("milestones", False) else TOOLS
    out = []
    for t in copy.deepcopy(TOOLS):
        props = t["inputSchema"]["properties"]
        if t["name"] in ("xmuse_context", "xmuse_dependency"):
            continue
        if t["name"] == "xmuse_send":
            props["kind"] = {"type": "string", "enum": ["message"], "description": "always message"}
            for k in INFO_FIELDS:
                props.pop(k, None)
        if t["name"] == "xmuse_done":
            props.pop("declares", None)
            props.pop("answers", None)
        out.append(t)
    return out


_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def validate(name: str, args, tools: list[dict] | None = None) -> dict:
    by = BY_NAME if tools is None else {t["name"]: t for t in tools}
    tool = by.get(name)
    if tool is None:
        raise ToolError("unknown_tool", f"unknown tool {name}; allowed: {', '.join(by)}")
    if not isinstance(args, dict):
        raise ToolError("invalid_arguments", "arguments must be an object")
    schema = tool["inputSchema"]
    missing = [k for k in schema["required"] if k not in args]
    if missing:
        raise ToolError("invalid_arguments", f"{name} missing required arguments: {', '.join(missing)}")
    unknown = sorted(set(args) - set(schema["properties"]))
    if unknown:
        raise ToolError("invalid_arguments", f"{name} got unknown arguments: {', '.join(unknown)}; "
                                             f"allowed: {', '.join(schema['properties'])}")
    for key, value in args.items():
        violation = _violation(schema["properties"][key], value, key)
        if violation:
            raise ToolError("invalid_arguments", f"{name} argument {violation}")
    return args


def _violation(schema: dict, value, path: str) -> str | None:
    want = schema.get("type")
    py = _TYPES.get(want)
    if py and (not isinstance(value, py) or (py is int and isinstance(value, bool))):
        return f"{path} must be a {want}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path} must be one of: {', '.join(schema['enum'])}"
    props = schema.get("properties")
    if isinstance(value, dict) and props is not None and schema.get("additionalProperties") is False:
        extra = sorted(k for k in value if k not in props)
        if extra:
            return f"{path} got unknown fields: {', '.join(extra)}; allowed: {', '.join(props)}"
        missing = [k for k in schema.get("required", ()) if k not in value]
        if missing:
            return f"{path} is missing: {', '.join(missing)}"
        for k, v in value.items():
            if (v := _violation(props[k], v, f"{path}.{k}")):
                return v
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            if (v := _violation(schema["items"], item, f"{path}[{i}]")):
                return v
    return None
