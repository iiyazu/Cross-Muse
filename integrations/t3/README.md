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

A Codex seat can opt into explicit effort with
`xmuse agent add <seat> --vendor t3 --model <codex-instance>/<model-id> --t3-reasoning-effort high`.
Select a model and effort from the signed-in Codex catalog. When specified, the bridge applies the seat's model
and effort on both launch and continuation; without the flag, an existing T3 thread keeps its original selection.
Use a new seat when changing providers rather than reusing a vendor's native-session history.

The hub's tests use their own fake bridge (`tests/fakes/fake_t3_bridge.py`).

## Verified step dependencies in a T3 room

Run the following from the Hub checkout for a **stopped** T3-backed workspace. Use the same
`XMUSE_REGISTRY_DIR` and `XMUSE_STATE_ROOT` as the existing local setup. The T3 server must
already be serving that project with this fork's MCP and web build. Point `t3.bridge` at the
fork's bridge, use `t3.tools = "t3mcp"`, and keep the information layer on. Leave the room's
runtime approval policy in effect.

```sh
bin/xmuse init "$WORKSPACE" --milestones
bin/xmuse --ws "$WORKSPACE" doctor
bin/xmuse --ws "$WORKSPACE" hub run
```

The flag persists in the room configuration. Ordinary init preserves the setting. Restart the
Hub after changing it. Generate the fork's shared schemas from an enabled room. T3 checks
the bound room's tool manifest on listing and calling `xmuse_dependency`. Plain or older rooms
keep their previous tools. The Hub independently checks the caller, current turn and thread.

Open the project in T3, select **xmuse 房间 → #room** and use explicit mentions. For a room
with seats named `reader` and `maker`, try these two messages in order.

1. `@reader 用 xmuse_dependency 登记 need，步骤 convert，候选人 maker，要求确认时间单位。结束本轮。收到验证结果后 pull，核对转换规则，用实际采用的 version 和 digest 执行 adopt，然后汇报。`
2. Once the step appears under **步骤依赖**, send
   `@maker 用 requests 查看需求，claim reader 的 convert，键名 units。运行本项目的单位契约测试，成功后以原命令、必要事实和版本 1 执行 publish。`

A candidate invitation is passive. A running producer can check requests at a safe point.
For a known producer and key, use `wait` directly. Publication requires the latest observed
matching command in the producer's current turn to have complete, successful native exit
metadata. A pending permission, partial result, workspace setup item or success text alone
cannot release the step. If the bridge has not flushed the receipt yet, retry publication
in that same turn. A duplicate version with the same facts and command releases nobody.

The first verified version queues only the waiting consumer, subject to pause and chain state.
Reading does not count as adoption. A later version marks an older adoption **需复核**. At
integration, check the used version and pull again if stale. A revision does not launch another
turn automatically. The SHA-256 shown in the operator sidebar covers the exact UTF-8 facts.
It does not attest the current working tree or establish that the test proves the stated facts.
Raw facts, commands and assumptions stay out of the dependency panel.

The Hub keeps the T3 thread in `sessions.vendor_session` and the last observed provider ID in
`sessions.native_id`. Missing IDs preserve the prior value. A changed provider ID clears the
alignment watermark for the next wake, including after a Hub restart.

### Group chat and member actions in the T3 web app

Open **xmuse 房间** in the sidebar, choose a room, then select its conversation tab.
Use the main editor for normal messages. Type `@` to choose who wakes. An unaddressed
group message is delivered without waking anyone. **成员与详情** opens member controls and version details.
Room-wide approvals appear inline above the editor with the existing confirmation flow.

### Permission level per member

Pick a level on the member's card in **成员与详情**, with `xmuse permission <member> <level>`, or with
`--permission` when adding it. It applies from the member's next turn. Only the user can change it.
A member without its own choice follows the room's `t3.runtime_mode`; without that setting it runs at `auto`.

| Level | Claude | Codex | Antigravity |
| --- | --- | --- | --- |
| `approval-required` | default (asks) | read-only sandbox, asks | default (asks) |
| `auto-accept-edits` | acceptEdits | workspace-write, asks beyond it | edits run, the rest asks |
| `auto` (default) | auto | workspace-write, requests go to Codex's own reviewer | agy's own Auto, what it sends still asks |
| `full-access` (alias `turbo`) | bypassPermissions | no sandbox, no approvals | Turbo: nothing asks |

These are T3's own runtime modes. If a provider does not offer the chosen level (an Antigravity version without Auto),
the turn runs at the widest narrower one, here `auto-accept-edits`, and the card says so. It never becomes `full-access`.
After a change, send the member a normal message before running a Skill or command in its session.

For a Codex Skill or an Antigravity command, first establish the member's native session
in this conversation with an ordinary mention. In **群聊 · Skill / 命令**, select one
member and then a discovered action. Add any arguments after the inserted name and click
**执行**. The room shows the action name, member and response. Arguments go to the selected
thread and can still appear in its logs, tool requests or generated response. Do not use
this as a private channel. T3 UI and session controls belong in a single-agent thread.

Use matching Hub and T3 builds with the t3mcp bridge. The operator's room view supplies
the active session revision. The web app intersects it with T3 bindings and reads the
provider's catalog for that member's working directory. The Hub accepts only the dedicated
`invoke` action for that target. It schedules one delivery without an alignment wake pack.
The bridge checks the live binding, workspace, mode, native ID and catalog before dispatch.
It cannot create a replacement session for this action. Check the original T3 thread if a
restart interrupted an action. Admitted actions with uncertain outcomes are not auto-replayed.
