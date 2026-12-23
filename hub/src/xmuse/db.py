"""hub.db: schema, connection and the transaction helper.

Every fact the hub owns lives here (design §4.1 principle 2): roster, sessions,
threads, messages, per-recipient deliveries, turns, leases, causal chains and
per-turn usage. Session contents stay in each vendor's CLI.
"""
import contextlib
import json
import sqlite3
import threading
import time

SCHEMA = """
create table if not exists agents(
  id text primary key, vendor text not null, model text not null, family text not null,
  role text not null default '', settings text not null default '{}',
  token_digest text not null, paused integer not null default 0,
  paused_until real, created_at real not null);
create table if not exists sessions(
  id integer primary key, agent_id text not null, vendor_session text,
  cwd text,                                  -- dsh resumes only in the exact cwd it was created in
  origin text not null,                      -- hub | tui
  state text not null default 'current',     -- current | retired
  thread_id text,                            -- room binding: the thread whose turns resume this session (null = room-less)
  context_tokens integer not null default 0, total_tokens integer not null default 0,
  wakes integer not null default 0, created_at real not null, retired_at real);
create table if not exists threads(
  id text primary key, kind text not null, title text not null default '', owner text,
  created_at real not null);
create table if not exists thread_members(
  thread_id text not null, member text not null, primary key(thread_id, member));
create table if not exists chains(
  id integer primary key, thread_id text not null, origin text not null,
  state text not null default 'open',        -- open | capped | stopped
  wakes integer not null default 0, tokens integer not null default 0,
  max_wakes integer not null, max_tokens integer not null, note text, created_at real not null);
create table if not exists messages(
  id integer primary key, thread_id text not null, sender text not null, kind text not null,
  body text not null, why text, mentions text not null default '[]',
  chain_id integer not null, depth integer not null default 0, turn_id integer,
  idem_key text, created_at real not null, unique(sender, idem_key));
create table if not exists deliveries(
  id integer primary key, message_id integer not null, recipient text not null,
  wake integer not null,
  state text not null,   -- queued | admitted | done | failed | canceled | held | passive | delivered (relay)
                         -- | blocked (handoff whose assignment waits on depends_on; align.release queues it)
  turn_id integer, read_at real, acked_at real, outcome text, updated_at real not null,
  unique(message_id, recipient));
create index if not exists deliveries_open on deliveries(recipient, state);
create table if not exists turns(
  id integer primary key, agent_id text not null, session_id integer, adapter text not null,
  chain_id integer, fresh integer not null default 0,
  state text not null,   -- running | succeeded | failed | interrupted | canceled
  started_at real not null, ended_at real, error text, summary text, pid integer, handle text);
create table if not exists leases(
  pid integer primary key, agent_id text not null, vendor_session text,
  holder text not null,  -- tui | hub
  entrypoint text, channel_url text, channel_nonce text,
  human_turn integer not null default 0, updated_at real not null);
create table if not exists usage(
  turn_id integer primary key, agent_id text not null, vendor text not null, model text,
  mode text not null,    -- chat | code
  input integer not null, cache_read integer not null, cache_write integer not null,
  output integer not null, context integer not null, calls integer not null,
  created_at real not null);
create table if not exists touched(  -- per-turn workdir changes for file-overlap detection (overlap.py)
  turn_id integer not null, agent_id text not null, repo text not null, worktree text not null,
  path text not null, at real not null);
create table if not exists overlap_notified(  -- dedup per member pair x repo-relative path, windowed by at
  a text not null, b text not null, repo text not null, path text not null, at real not null,
  primary key(a, b, repo, path));
create table if not exists entries(          -- alignment library (design §4.5.1); never deleted
  id integer primary key,                    -- shown as E<id>
  kind text not null,                        -- decision|convention|assumption|question|lesson|assignment
  scope text not null,                       -- global | role:<role> | thread:<tid> | agent:<id> | module:<name>
  thread_id text, statement text not null, refs text not null default '[]',  -- refs: source message ids
  author text not null,
  status text not null,                      -- proposed|active|superseded|resolved|archived|rejected
  supersedes integer, assignee text, depends_on text,  -- depends_on: JSON list of entry ids (assignments)
  valid_at real not null, recorded_at real not null, invalid_at real,
  seq integer not null);                     -- alignment version of the last change
create table if not exists entry_events(
  seq integer primary key,                   -- global monotonic alignment version
  entry_id integer not null, op text not null,  -- add|supersede|resolve|archive|confirm|reject|audit
  at real not null);                         -- audit: a version for audit_flags only; the entry itself is unchanged
create table if not exists audits(           -- one row per superseded entry the auditor handled (audit.py)
  entry_id integer primary key, by_id integer, -- by_id: the entry that replaced it
  state text not null,                       -- done|failed|skipped (skipped: before the hub started, or no replacement)
  at real not null, result text,             -- result: JSON {flagged, candidates} from MemoryOS /audit
  tries integer not null default 1);         -- a failed audit is retried once (audit_retry_s)
create table if not exists audit_flags(      -- a message that relied on a superseded entry; shown to its author once
  id integer primary key, entry_id integer not null, by_id integer, message_id integer not null,
  agent_id text not null, quote text not null, seq integer not null);  -- seq: the entry_events 'audit' version
create table if not exists seen(             -- watermark: alignment version this session has been shown
  session_id integer primary key, seq integer not null);
create table if not exists curated(          -- last message of each thread already sent to MemoryOS /curate
  thread_id text primary key, msg_id integer not null);
create table if not exists preset_runs(       -- orchestration presets (T13): one row per run
  id integer primary key, preset text not null, task text not null, planner text not null,
  executors text not null,                   -- JSON list of agent ids
  base text not null, branch text not null,  -- base commit and the main workspace's branch
  phase text not null, phase_at real not null, round integer not null default 0,
  state text not null default 'running',     -- running | finished | failed
  limits text not null, data text not null default '{}', created_at real not null, ended_at real);
create table if not exists preset_events(
  id integer primary key, run_id integer not null, at real not null, phase text, kind text not null,
  detail text not null default '{}');
create table if not exists approvals(
  id text primary key, agent_id text not null, vendor_session text, action text,
  resources text, state text not null default 'pending', decision text,
  created_at real not null, decided_at real,
  turn_id integer, thread_id text, message_id integer);
create table if not exists room(             -- the room this workspace is (D2, contract XMUSE2-VIEW-API v0): one row
  id text primary key, name text not null, dir text not null, host text, created_at real not null);
create table if not exists operators(        -- sidebar / external client operator tokens
  token_digest text primary key, member_id text, client text, created_at real not null);
create table if not exists invites(          -- one-time invitation codes (/v1/act invite -> /v1/join)
  code text primary key, vendor text not null, role text not null default '', description text not null default '',
  name text, created_by text, created_at real not null, expires_at real not null, used_at real, used_by text);
create table if not exists otel_marks(      -- OTel export dedup (otel.py): rows already shipped
  kind text not null, id text not null, primary key(kind, id));
-- Targeted artifacts and waits share the existing message/delivery transaction.
create table if not exists milestones(
  thread_id text not null, producer text not null, key text not null, version integer not null,
  facts text not null, digest text not null, test text not null, turn_id integer not null,
  primary key(thread_id, producer, key, version));
create table if not exists milestone_waits(
  thread_id text not null, consumer text not null, step text not null, producer text not null,
  key text not null, message_id integer unique,
  primary key(thread_id, consumer, step));
create table if not exists native_milestone_receipts(
  id integer primary key, turn_id integer not null, command text not null, exit_code integer,
  complete integer not null, hashes text not null);
create index if not exists native_milestone_receipts_turn on native_milestone_receipts(turn_id,id);
create table if not exists milestone_artifacts(
  thread_id text not null, producer text not null, key text not null, version integer not null, hashes text not null,
  primary key(thread_id,producer,key,version));
-- Unknown producers are recorded without creating a dependency edge or wake.
create table if not exists milestone_needs(
  thread_id text not null, consumer text not null, step text not null, requirement text not null,
  turn_id integer not null, nominee text, producer text, key text, assumption text not null default '',
  primary key(thread_id, consumer, step));
-- Adoption is explicit at a tool boundary; looking at a pack is not adopting it.
create table if not exists milestone_adoptions(
  thread_id text not null, consumer text not null, step text not null, version integer not null,
  digest text not null, assumption text not null, turn_id integer not null,
  primary key(thread_id, consumer, step, version));
-- One short line for a teammate about a dependency (milestone.py). It is said into the teammate's running turn; what
-- that turn leaves open, and what finds no turn running, becomes an ordinary delivery (message_id).
create table if not exists milestone_notes(
  id integer primary key, kind text not null,  -- need | wait | ready | revised
  thread_id text not null, recipient text not null, consumer text not null, step text not null, version integer,
  text text not null, source_turn integer not null, turn_id integer, created_at real not null,
  sent_at real, error text, settled_at real, message_id integer unique);
create index if not exists milestone_notes_turn on milestone_notes(turn_id);
create table if not exists meta(key text primary key, value text not null);  -- view_version
create table if not exists share_marks(      -- user DMs released for sharing (T3, share.py); target '' = to anyone
  message_id integer not null, target text not null default '', created_at real not null,
  primary key(message_id, target));
create table if not exists share_hints(      -- T3: a user DM that may relate to a teammate's question, shown once to its holder
  dm_id integer not null, question_id integer not null, holder text not null, asker text not null,
  shown integer not null default 0, primary key(dm_id, question_id));
create table if not exists human_reads(      -- T8a H6: the user's read cursor per thread (operator act `read` moves it)
  thread_id text primary key, last_read_id integer not null);
create table if not exists evidence(         -- xmuse_done evidence and the hub's check of it (evidence.py)
  message_id integer primary key, items text not null,  -- items: JSON [{kind, ref, result}]
  status text not null,                      -- verified | unverified (no row: none)
  problems text not null default '[]', checked_at real not null);
create table if not exists t3_invocations(
    message_id integer primary key references messages(id) on delete cascade, payload text not null);
create table if not exists dispatches(        -- host handoffs, one per assignee, until a result returns them (dispatch.py)
  id integer primary key, message_id integer not null, entry_id integer, host text not null, member text not null,
  notify text not null default 'batch',      -- batch | now (wake the host as soon as this one is back)
  created_at real not null, returned_at real, result_id integer, unique(message_id, member));
create table if not exists dispatch_holds(    -- results held back from the host (no delivery) until its batch is released
  message_id integer not null, host text not null, created_at real not null, released_at real, why text,
  primary key(message_id, host));
"""


def connect(path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=30000")
    return conn


COLUMNS = [("turns", "view_entries", "integer"),  # entries in the agent's view at wake (experiment curve)
           ("turns", "align_tokens", "integer"),("turns", "align_mode", "text"),  # added after M1: per-turn metrics
           ("sessions", "notified", "integer not null default 0"),               # size notice sent
           ("sessions", "online", "integer not null default 0"),                 # desktop session between SessionStart/End
           ("messages", "via", "text"), ("entries", "via", "text"),  # coordinator that relayed a human decision
           ("entries", "resolves", "text"),  # proposed entries: JSON ids of questions they answer, applied on confirm
           # dsh relay: a polled agent's delivery reported into its desktop session
           ("deliveries", "delivered_at", "real"), ("deliveries", "delivered_session", "text"),
           # the dsh session a foreground agent is bound to (/v1/relay/bind); its tool calls must come from it
           ("agents", "bound_session", "text"),
           # assignments: JSON list of modules the assignee owns (handoff scope module:a,b); module entries reach them
           ("entries", "modules", "text"),
           ("messages", "stage", "text"),  # xmuse_done(stage=...): the plan-split-integrate phase it ends (T13)
           # D2: what a member is responsible for (shown to peers and in the sidebars); removed from the room
           ("agents", "description", "text not null default ''"), ("agents", "removed", "integer not null default 0"),
           ("threads", "private", "integer not null default 0"),  # T2: a private group is for its members only
           ("messages", "shared_from", "text"),  # T3: JSON {member, message_id} of a shared user DM (via "shared")
           # T0 outcome labels on done messages: the label in effect, member | hub (upgraded), why the hub upgraded it
           ("messages", "outcome", "text"), ("messages", "outcome_by", "text"), ("messages", "outcome_reason", "text"),
           # T4 §8.7: duty-routed question (column is route_to: dispatch's routed_to return field keeps its name)
           ("messages", "route_to", "text"), ("messages", "route_reason", "text"),
           # T8a H9: the message this one replies to (a reply wakes whoever it answers)
           ("messages", "reply_to", "integer"),
           # chain control plane: serial depth and per-agent revisit limits (null: none, e.g. chains made before them),
           # and how many times the host-renewal policy has extended them
           ("chains", "max_depth", "integer"), ("chains", "max_revisits", "integer"),
           ("chains", "renewals", "integer not null default 0"),
           # T8c H3: compaction state per session (auto-compact mark, in-flight flag)
           ("sessions", "auto_compacted", "integer not null default 0"),
           ("sessions", "compacting", "integer not null default 0"),
           # room binding: the thread whose turns resume this session (null = pre-binding / room-less)
           ("sessions", "thread_id", "text"),
           # T3 keeps its own thread id in vendor_session. Remember the last provider id across hub restarts.
           ("sessions", "native_id", "text"),
           # when the last hub-run compaction of the session succeeded: the size the view shows is stale until a turn
           ("sessions", "compacted_at", "real"),
           # the user took a message back (panel "撤回"): its body is replaced, this is when
           ("messages", "retracted_at", "real"),
           # E13: a failed audit is retried once
           ("audits", "tries", "integer not null default 1"),
           # entry_events.msg: the message whose send caused this op (otel span events stay stable across replays)
           ("entry_events", "msg", "integer"),
           # standalone operator tokens (POST /v1/operator): client label (e.g. "t3")
           ("operators", "client", "text"),
           # structured source link for inline approval placement in room timelines
           ("approvals", "turn_id", "integer"),
           ("approvals", "thread_id", "text"),
           ("approvals", "message_id", "integer")]


def init(path) -> sqlite3.Connection:
    conn = connect(path)
    conn.executescript(SCHEMA)
    for table, col, decl in COLUMNS:
        if col not in {r[1] for r in conn.execute(f"pragma table_info({table})")}:
            conn.execute(f"alter table {table} add column {col} {decl}")
    # standalone operator tokens have member_id=NULL; older databases defined member_id NOT NULL.
    op_cols = conn.execute("pragma table_info(operators)").fetchall()
    if any(r[1] == "member_id" and r[3] for r in op_cols):
        with tx(conn):
            conn.execute("create table operators_new("
                         "token_digest text primary key, member_id text, client text, created_at real not null)")
            conn.execute("insert into operators_new(token_digest, member_id, client, created_at)"
                         " select token_digest, member_id, client, created_at from operators")
            conn.execute("drop table operators")
            conn.execute("alter table operators_new rename to operators")
    # Handed-back handoffs, whoever sent them (dispatch.hand_back). A new table starts from the older rule, by which any
    # final done closed every earlier handoff: those get a row without a result, so an upgrade reminds nobody of them.
    if conn.execute("select 1 from sqlite_master where type='table' and name='handoff_returns'").fetchone() is None:
        with tx(conn):
            conn.execute("create table handoff_returns("
                         "message_id integer not null, member text not null, result_id integer, returned_at real not null,"
                         " primary key(message_id, member))")
            conn.execute(
                "insert into handoff_returns(message_id, member, result_id, returned_at)"
                " select m.id, d.recipient, x.result_id, coalesce(x.returned_at, ?) from deliveries d"
                " join messages m on m.id=d.message_id and m.kind='handoff'"
                " left join dispatches x on x.message_id=m.id and x.member=d.recipient"
                " where d.wake=1 and (x.returned_at is not null or (x.id is null and (d.state not in ('queued', 'held', 'blocked')"
                " or d.read_at is not null or d.acked_at is not null) and exists (select 1 from messages r"
                " where r.sender=d.recipient and r.kind='done' and coalesce(r.outcome, 'completed') != 'progress'"
                " and r.id>m.id)))", (now(),))
    # room binding: at most one current session per (agent, thread). Room-less (null) rows stay
    # exempt (nulls are distinct): pre-binding hubs keep working untouched.
    if {"agent_id", "thread_id", "state"} <= {r[1] for r in conn.execute("pragma table_info(sessions)")}:
        conn.execute("create unique index if not exists sessions_current_room on sessions(agent_id, thread_id)"
                     " where state='current'")
    return conn


@contextlib.contextmanager
def tx(conn: sqlite3.Connection):
    """One write transaction; BEGIN IMMEDIATE so concurrent writers queue instead of failing."""
    conn.execute("begin immediate")
    try:
        yield conn
    except BaseException:
        conn.execute("rollback")
        raise
    conn.execute("commit")


def now() -> float:
    return time.time()


def row(r) -> dict | None:
    if isinstance(r, sqlite3.Cursor):
        r = r.fetchone()
    return None if r is None else dict(r)


def rows(rs) -> list[dict]:
    return [dict(r) for r in rs]


def settings(agent) -> dict:
    try:
        raw = agent["settings"]
    except (KeyError, IndexError):
        raw = None
    return json.loads(raw or "{}")


def workdir(agent: dict, ws) -> "Path":
    """Where the agent works and where a Claude member's project configs (.mcp.json, .claude/) live: its own
    settings.cwd (a member directory, or a git worktree), else the workspace root."""
    from pathlib import Path
    return Path(settings(agent).get("cwd") or ws)


def polled(agent: dict) -> bool:
    """Lives in a desktop session the hub never runs (Claude coordinator or dsh foreground): only polled."""
    s = settings(agent)
    return bool(s.get("desktop") or s.get("foreground"))


class Pool:
    """One connection per thread (HTTP handlers, engine, adapter watchers). The HTTP API's worker threads come and go
    (and outlive a stopped server): a new connection closes those of threads that have ended, and close() closes all."""

    def __init__(self, path):
        self.path, self.local = path, threading.local()
        self.lock, self.open = threading.Lock(), []  # [(thread, connection)]

    def __call__(self) -> sqlite3.Connection:
        c = getattr(self.local, "c", None)
        if c is None:
            c = self.local.c = connect(self.path)
            with self.lock:
                for t, old in self.open:
                    if not t.is_alive():
                        old.close()
                self.open = [(t, o) for t, o in self.open if t.is_alive()] + [(threading.current_thread(), c)]
        return c

    def close(self) -> None:
        with self.lock:
            for _, c in self.open:
                c.close()
            self.open = []
        self.local = threading.local()
