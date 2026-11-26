// xmuse <-> T3 bridge (form 1b): one hub turn = one call. Reads a JSON request on stdin, streams JSONL event lines
// while the run executes (`run_started`, `turn_item`), and prints one final result JSON line (`ok`, ...).
// It drives T3 over the WS RPC its own clients use, with ids derived from the hub's turn, so a retried turn
// lands on the same thread and the same run instead of starting another.
//
// request: {port, tokenFile, workspace, threadId|null, threadIdForNew, instanceId, model, runtimeMode, title,
//           commandId, messageId, text, timeoutSec, warmup|null}
//           warmup: a new thread opens with this message and `text` is queued right behind it, so the task is the
//           ACP process's second prompt (Antigravity gets a plugin's MCP tools only from the second; probe 2026-11-26)
//       |  {action: "stop", port, tokenFile, threadId}
//       |  {action: "approve", port, tokenFile, threadId, requestId, decision, commandId}
// events:  {event: "run_started", threadId, runId}
//          {event: "turn_item", item: {id, type, status, ...}}  (settled command_execution / file_change items)
//          {event: "approval_request", threadId, requestId, kind, prompt, reason}
//          {event: "approval_resolved", threadId, requestId, status, decision}
// result:  {ok: true, threadId, runId, status, reply, nativeId, tokenUsage, contextUsage, turnTokenUsage, compacted,
//           commands, fileChanges, runError}
//       |  {ok: false, threadId, sent, stopped, error}: `sent` once the launch or dispatch went out (a run may exist
//          although this call failed), `stopped` when this call force-stopped the thread afterwards. A failure that
//          is sent and not stopped leaves the stop to the hub, over a fresh connection.
//
// Effect 4 (T3's): catching a typed failure is `Effect.catch`; there is no `Effect.catchAll`.
import * as NodeFS from "node:fs";
import * as Effect from "effect/Effect";
import * as Option from "effect/Option";
import * as Stream from "effect/Stream";
import { client, connect, sanitizeError } from "./xmuse-1b-rpc.ts";

const req = JSON.parse(NodeFS.readFileSync(0, "utf8"));
const TERMINAL: Record<string, string> = {
  completed: "succeeded",
  interrupted: "interrupted",
  cancelled: "interrupted",
  failed: "failed",
  rolled_back: "failed",
};
const SETTLED = new Set(["completed", "failed", "interrupted", "cancelled"]);
// T3 cuts on-demand detail to its head plus this marker (apps/server/src/orchestration-v2/WireProjection.ts).
const TRUNCATION_MARKER = "\n… output truncated for transport";
const emit = (obj: unknown) => {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
};
// Module-level so the outer catch (a connect failure, or a defect) still reports what went out.
const progress: { threadId: string | null; sent: boolean } = { threadId: req.threadId ?? null, sent: false };

const forceStop = (c: any, threadId: string) =>
  c["orchestration.forceStopThread"]({ threadId }).pipe(
    Effect.as(true),
    Effect.catch(() => Effect.succeed(false)),
  );

const findProject = (c: any, workspace: string) =>
  c["orchestration.subscribeShell"]({}).pipe(
    Stream.filter((item: any) => item.kind === "snapshot"),
    Stream.runHead,
    Effect.map(Option.getOrNull),
    Effect.flatMap((snap: any) => {
      const p = (snap?.snapshot?.projects ?? snap?.projects ?? []).find((x: any) => x.workspaceRoot === workspace);
      return p ? Effect.succeed(p.id) : Effect.fail(new Error(`no T3 project at ${workspace}: run t3 project add`));
    }),
  );

const work = (c: any) =>
  Effect.gen(function* () {
    let threadId: string = req.threadId;
    if (!threadId) {
      const projectId = yield* findProject(c, req.workspace);
      progress.sent = true;
      const launched: any = yield* c["orchestration.launchThread"]({
        commandId: `${req.commandId}:launch`,
        // a retry with the same commandId is recovered from T3's launch receipt (no second thread or run)
        threadId: req.threadIdForNew,
        projectId,
        title: req.title,
        modelSelection: { instanceId: req.instanceId, model: req.model },
        runtimeMode: req.runtimeMode ?? "full-access",
        interactionMode: "default",
        workspaceStrategy: { type: "root" },
        initialMessage: req.warmup
          ? { messageId: `${req.messageId}-warmup`, text: req.warmup, attachments: [] }
          : { messageId: req.messageId, text: req.text, attachments: [] },
      });
      threadId = launched.threadId;
      progress.threadId = threadId;
      if (req.warmup) {
        yield* c["orchestration.dispatchCommand"]({
          type: "message.dispatch",
          commandId: req.commandId,
          threadId,
          messageId: req.messageId,
          text: req.text,
          attachments: [],
          createdBy: "agent",
          creationSource: "server",
          dispatchMode: { type: "queue_after_active" },
        });
      }
    } else {
      if (req.runtimeMode) {
        const cur: any = yield* c["orchestration.getThreadProjection"]({ threadId });
        if (cur?.thread?.runtimeMode && cur.thread.runtimeMode !== req.runtimeMode) {
          yield* c["orchestration.dispatchCommand"]({
            type: "thread.runtime-mode.set",
            commandId: `${req.commandId}:mode`,
            threadId,
            runtimeMode: req.runtimeMode,
          });
        }
      }
      progress.sent = true;
      yield* c["orchestration.dispatchCommand"]({
        type: "message.dispatch",
        commandId: req.commandId,
        threadId,
        messageId: req.messageId,
        text: req.text,
        attachments: [],
        createdBy: "agent",
        creationSource: "server",
        dispatchMode: { type: "queue_after_active" },
      });
    }

    const deadline = Date.now() + (req.timeoutSec ?? 1800) * 1000;
    let started = false;
    const emitted = new Set<string>();
    const seenApprovals = new Map<string, string>();
    while (true) {
      const p: any = yield* c["orchestration.getThreadProjection"]({ threadId });
      const allItems = p.turnItems ?? [];
      const approvalItems = new Map<string, any>();
      for (const item of allItems) {
        if (item.type === "approval_request" && item.requestId) {
          approvalItems.set(item.requestId, item);
        }
      }
      // Scan pending runtimeRequests across the whole thread (even before `run` starts, e.g. when a queued message
      // sits behind a previous run waiting for approval after a hub restart).
      for (const r of p.runtimeRequests ?? []) {
        if (!r?.id) continue;
        const prev = seenApprovals.get(r.id);
        if (r.status === "pending" && prev !== "pending") {
          seenApprovals.set(r.id, "pending");
          const ai = approvalItems.get(r.id);
          const nativeId = ai?.nativeItemRef?.nativeId ?? r?.nativeRequestRef?.nativeId;
          const peer = nativeId
            ? allItems.find(
                (i: any) =>
                  i.type !== "approval_request" &&
                  i.nativeItemRef?.nativeId === nativeId &&
                  (i.input || i.fileName),
              )
            : null;
          const detail = peer?.input || peer?.fileName || "";
          const prompt = detail && (!ai?.prompt || ai.prompt === "Ran command")
            ? detail
            : detail && ai?.prompt && !ai.prompt.includes(detail)
              ? `${ai.prompt}: ${detail}`
              : (ai?.prompt ?? "");
          emit({
            event: "approval_request",
            threadId,
            requestId: r.id,
            kind: ai?.requestKind ?? r.kind ?? "approval",
            prompt,
            reason: ai?.reason ?? "",
          });
        } else if (prev === "pending" && r.status !== "pending") {
          seenApprovals.set(r.id, r.status);
          emit({
            event: "approval_resolved",
            threadId,
            requestId: r.id,
            status: r.status,
            decision: r.decision ?? null,
          });
        }
      }
      const run = (p.runs ?? []).find((r: any) => r.userMessageId === req.messageId);
      if (run) {
        if (!started) {
          started = true;
          emit({ event: "run_started", threadId, runId: run.id });
        }
        const items = allItems.filter((i: any) => i.runId === run.id);
        for (const item of items) {
          if (
            (item.type === "command_execution" || item.type === "file_change") &&
            SETTLED.has(item.status) &&
            !emitted.has(item.id)
          ) {
            emitted.add(item.id);
            if (item.type === "command_execution") {
              // The thread projection never carries command output (WireProjection drops it and sets
              // outputOmitted); the per-item read returns it, cut to its head when it is very long.
              let fullOutput = item.output;
              let fullExit = typeof item.exitCode === "number" ? item.exitCode : null;
              let outputOmitted = Boolean(item.outputOmitted);
              if (outputOmitted || (!fullOutput && fullExit === null)) {
                const fetched: any = yield* c["orchestration.getTurnItem"]({
                  threadId,
                  itemId: item.id,
                }).pipe(
                  Effect.map((r: any) => r?.item ?? null),
                  Effect.catch(() => Effect.succeed(null)),
                );
                if (fetched) {
                  if (fetched.output !== undefined && fetched.output !== null) {
                    fullOutput = fetched.output;
                    outputOmitted = false;
                  }
                  if (typeof fetched.exitCode === "number") {
                    fullExit = fetched.exitCode;
                  }
                }
              }
              const text = String(fullOutput ?? "");
              emit({
                event: "turn_item",
                item: {
                  id: item.id,
                  type: item.type,
                  status: item.status,
                  input: item.input ?? "",
                  output: text.slice(-32768),
                  outputOmitted,
                  outputTruncated: text.endsWith(TRUNCATION_MARKER),
                  exitCode: fullExit,
                  outputIndicatesFailure: Boolean(item.outputIndicatesFailure),
                },
              });
            } else {
              emit({
                event: "turn_item",
                item: {
                  id: item.id,
                  type: item.type,
                  status: item.status,
                  fileName: item.fileName ?? "",
                  changes: Array.isArray(item.changes) ? item.changes : [],
                },
              });
            }
          }
        }
        if (TERMINAL[run.status]) {
          const replies = (p.messages ?? []).filter((m: any) => m.runId === run.id && m.role === "assistant" && m.text);
          const allTurns = p.providerTurns ?? [];
          const byAttempt = run.activeAttemptId
            ? allTurns.filter((t: any) => t.runAttemptId === run.activeAttemptId)
            : [];
          const turns = byAttempt.length
            ? byAttempt
            : allTurns.filter((t: any) => String(t.runAttemptId ?? "").includes(encodeURIComponent(run.id)));
          const last = turns.at(-1) ?? null;
          const pt = (p.providerThreads ?? []).find((t: any) => t.id === run.providerThreadId);
          const errItem = items.filter((i: any) => i.type === "error").at(-1);
          const runError =
            run.status === "failed" || run.status === "rolled_back"
              ? (errItem?.failure?.message ?? errItem?.failure?.code ?? p.thread?.lastError ?? null)
              : null;
          return {
            ok: true,
            threadId,
            runId: run.id,
            status: TERMINAL[run.status],
            runStatus: run.status,
            runError,
            reply: replies.at(-1)?.text ?? null,
            nativeId: pt?.nativeThreadRef?.nativeId ?? null,
            tokenUsage: last?.tokenUsage ?? null,
            contextUsage: pt?.contextUsage ?? null,
            turnTokenUsage: last?.turnTokenUsage ?? null,
            compacted: items.some((i: any) => i.type === "compaction" && i.status === "completed"),
            commands: items.filter((i: any) => i.type === "command_execution").length,
            fileChanges: items.filter((i: any) => i.type === "file_change").length,
          };
        }
      }
      if (Date.now() > deadline) {
        const stopped = yield* forceStop(c, threadId);
        return { ok: false, threadId, sent: true, stopped, error: `timeout; run ${run?.status ?? "not started"}` };
      }
      yield* Effect.sleep("500 millis");
    }
  });

const turn = Effect.gen(function* () {
  const c = yield* client;
  return yield* work(c).pipe(
    Effect.catch((e: any) =>
      Effect.gen(function* () {
        // once the launch or dispatch went out, a run may exist even though this call failed: stop it
        const target = progress.threadId ?? (progress.sent ? req.threadIdForNew : null);
        const stopped = progress.sent && target ? yield* forceStop(c, target) : false;
        return { ok: false, threadId: progress.threadId, sent: progress.sent, stopped, error: sanitizeError(e) };
      }),
    ),
  );
});

const stop = Effect.gen(function* () {
  const c = yield* client;
  yield* c["orchestration.forceStopThread"]({ threadId: req.threadId });
  return { ok: true, threadId: req.threadId, stopped: true };
});

const approve = Effect.gen(function* () {
  const c = yield* client;
  yield* c["orchestration.dispatchCommand"]({
    type: "runtime-request.respond",
    commandId: req.commandId ?? `xmuse:approve:${req.requestId}:${req.decision}`,
    threadId: req.threadId,
    requestId: req.requestId,
    decision: req.decision,
  });
  return { ok: true, threadId: req.threadId, requestId: req.requestId, decision: req.decision };
});

const action = req.action === "stop" ? stop : req.action === "approve" ? approve : turn;
let result: unknown;
try {
  const layer = await connect(String(req.port), req.tokenFile);
  result = await Effect.runPromise(action.pipe(Effect.scoped, Effect.provide(layer)));
} catch (e: any) {
  result = { ok: false, threadId: progress.threadId, sent: progress.sent, stopped: false, error: sanitizeError(e) };
}
process.stdout.write(`${JSON.stringify(result)}\n`);
process.exit(0);
