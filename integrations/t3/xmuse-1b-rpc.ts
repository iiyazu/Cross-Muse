// Shared WS RPC connection for the xmuse 1b probe scripts: bearer token -> RPC ticket -> RpcClient(WsRpcGroup).
import * as NodeFS from "node:fs";
import { ORCHESTRATION_PROTOCOL_QUERY_PARAM, ORCHESTRATION_PROTOCOL_VERSION, WsRpcGroup } from "@t3tools/contracts";
import * as Effect from "effect/Effect";
import * as Layer from "effect/Layer";
import * as RpcClient from "effect/rpc/RpcClient";
import * as RpcSerialization from "effect/rpc/RpcSerialization";
import * as Socket from "effect/socket/Socket";

export async function connect(port: string, tokenFile: string) {
  let token: string;
  try {
    token = NodeFS.readFileSync(tokenFile, "utf8").trim();
  } catch (e: any) {
    throw new Error(`tokenFile unreadable (${tokenFile}): ${e?.code ?? e?.message ?? "read failed"}`);
  }
  if (!token) {
    throw new Error(`tokenFile is empty (${tokenFile}): re-issue with t3 auth session issue`);
  }
  const base = `http://127.0.0.1:${port}`;
  let res: Response;
  try {
    res = await fetch(`${base}/api/auth/websocket-ticket/rpc`, {
      method: "POST",
      headers: { authorization: `Bearer ${token}` },
    });
  } catch (e: any) {
    const cause = e?.cause?.code ?? e?.cause?.message ?? e?.message ?? String(e);
    throw new Error(`T3 server unreachable at ${base}: ${cause}`);
  }
  if (!res.ok) {
    const body = (await res.text()).slice(0, 200);
    const hint =
      res.status === 401 || res.status === 403
        ? " (token may be expired or missing scope; re-issue with t3 auth session issue)"
        : "";
    throw new Error(`ticket: HTTP ${res.status} ${body}${hint}`);
  }
  const { ticket } = (await res.json()) as { ticket: string };
  const url = new URL("/ws", base.replace("http", "ws"));
  url.searchParams.set(ORCHESTRATION_PROTOCOL_QUERY_PARAM, String(ORCHESTRATION_PROTOCOL_VERSION));
  url.searchParams.set("wsTicket", ticket);
  return Layer.effect(RpcClient.Protocol, RpcClient.makeProtocolSocket({ retryTransientErrors: false })).pipe(
    Layer.provide(
      Layer.mergeAll(
        Socket.layerWebSocket(url.toString()).pipe(Layer.provide(Socket.layerWebSocketConstructorGlobal)),
        RpcSerialization.layerJson,
      ),
    ),
  );
}

export function sanitizeError(err: unknown): string {
  const e = err as any;
  const parts: string[] = [];
  if (typeof e?.message === "string" && e.message) parts.push(e.message);
  if (e?.cause) {
    const c = typeof e.cause === "string" ? e.cause : (e.cause?.message ?? String(e.cause));
    if (c && !parts.some((p) => p.includes(c))) parts.push(c);
  }
  const raw = parts.length ? parts.join(": ") : String(e ?? "unknown error");
  return raw.replace(/wsTicket=[^&\s"']+/g, "wsTicket=***");
}

export const client = RpcClient.make(WsRpcGroup) as unknown as Effect.Effect<any, never, any>;
