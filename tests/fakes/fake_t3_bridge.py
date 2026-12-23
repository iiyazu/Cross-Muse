#!/usr/bin/env python3
"""Fake xmuse-bridge.ts for hub tests: answers like the real bridge, and acts like the member would.

The plan comes from $HOME/fake-t3/plan.json: a list of steps consumed one per call (counter in $HOME/fake-t3/n).
Step keys:
  state, as   the hub state dir and the agent id whose token to use for tool calls (needed when it sends)
  events      JSON event dicts printed and flushed before `calls` (e.g. run_started, turn_item)
  pause       seconds to wait after printing `events` before running `calls` (lets the adapter flush the run log)
  calls       [[tool, args], ...] made through the hub before the result
  result      fields merged over the default result (status, reply, nativeId, ok, error, threadId, ...)
  sleep       seconds to wait before answering (interrupt tests)
Every request is appended to $HOME/fake-t3/calls.jsonl.
"""
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

home = Path(os.environ["HOME"]) / "fake-t3"
home.mkdir(parents=True, exist_ok=True)
req = json.loads(sys.stdin.read())
if req.get("action") in ("stop", "approve", "unbind", "note"):
    with (home / "calls.jsonl").open("a") as f:
        f.write(json.dumps(req) + "\n")
    if req["action"] == "stop":
        print(json.dumps({"ok": True, "threadId": req["threadId"], "stopped": True}), flush=True)
        sys.exit(0)
    if req["action"] == "unbind":
        print(json.dumps({"ok": True, "threadId": req["threadId"], "unbound": True}), flush=True)
        sys.exit(0)
    if req["action"] == "note":  # $HOME/fake-t3/note-result.json overrides the answer
        refusal = home / "note-result.json"
        print(refusal.read_text() if refusal.exists() else json.dumps({"ok": True, "threadId": req["threadId"]}),
              flush=True)
        sys.exit(0)
    override = home / "approve-result.json"
    if override.exists():
        res = json.loads(override.read_text())
        override.unlink()
    else:
        (home / f"approved-{req['requestId']}").write_text(str(req["decision"]))
        res = {"ok": True, "threadId": req["threadId"], "requestId": req["requestId"], "decision": req["decision"]}
    print(json.dumps(res), flush=True)
    sys.exit(0)

n = int((home / "n").read_text()) if (home / "n").exists() else 0
(home / "n").write_text(str(n + 1))
plan = json.loads((home / "plan.json").read_text()) if (home / "plan.json").exists() else []
step = plan[n] if n < len(plan) else {}
with (home / "calls.jsonl").open("a") as f:
    f.write(json.dumps({"n": n, **req}) + "\n")

for ev in step.get("events", []):
    print(json.dumps(ev), flush=True)
if step.get("pause"):
    time.sleep(step["pause"])
if step.get("wait_approved"):
    wait_ids = step["wait_approved"]
    if isinstance(wait_ids, str):
        wait_ids = [wait_ids]
    deadline = time.time() + 10
    while not all((home / f"approved-{aid}").exists() for aid in wait_ids) and time.time() < deadline:
        time.sleep(0.05)
for ev in step.get("after_events", []):
    print(json.dumps(ev), flush=True)

for name, args in step.get("calls", []):
    state = Path(step["state"])
    port = json.loads((state / "hub.json").read_text())["port"]
    token = (state / "tokens" / step["as"]).read_text().strip()
    r = urllib.request.Request(f"http://127.0.0.1:{port}/v1/tools/{name}", method="POST",
                               data=json.dumps({"args": args}).encode(),
                               headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
    urllib.request.urlopen(r, timeout=10).read()
time.sleep(step.get("sleep", 0))

thread = req.get("threadId") or req["threadIdForNew"]
result = {"ok": True, "threadId": thread, "runId": f"run:{thread}:{n}", "status": "succeeded",
          "runStatus": "completed", "reply": "fake reply", "nativeId": "native-1",
          "tokenUsage": {"usedTokens": 1200, "inputTokens": 1000, "outputTokens": 20},
          "contextUsage": None,
          "turnTokenUsage": {"inputTokens": 1000, "cachedInputTokens": 800, "cacheCreationTokens": 150,
                             "outputTokens": 20},
          "compacted": False,
          "commands": 0, "fileChanges": 0}
result.update(step.get("result", {}))
print("some log line from the bridge", flush=True)
print(json.dumps(result), flush=True)
