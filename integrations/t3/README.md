# T3 Code executor (form 1b / F2a)

The bridge script and its RPC helper no longer live here. The master copy is in the T3 fork:

- `apps/server/scripts/xmuse-bridge.ts` (the script the hub runs once per turn; `t3.bridge` in `config.json` points at it)
- `apps/server/scripts/xmuse-bridge-start.ts` and `apps/server/scripts/xmuse-1b-rpc.ts` (it needs both next to it)

The request fields the hub sends are listed at the top of `xmuse-bridge.ts`. With `t3.tools` = `t3mcp` (the default)
every request carries `bind: {state, agentId, roomUid, xmuseThreadId}`, and `precheck` / `xmuse doctor` refuse a bridge
without `xmuse-bridge-start.ts` next to it (the 1b bridge). With `t3.tools` = `project` the hub works as in form 1b
and any bridge will do.

The tool schemas the fork serves are generated from the room's `tools.json`
(`node scripts/xmuse/gen-tool-schemas.ts <state>/tools.json` in the fork); `xmuse doctor` compares the two.

The hub's tests use their own fake bridge (`tests/fakes/fake_t3_bridge.py`).
