import "server-only";
/**
 * GET /api/basht/viewer?source=main|whatsapp_owner — B6-3: which engine conversation the READ-ONLY viewer opens for a search hit.
 * The browser names only the SOURCE; this route (behind the same owner door, and only while the API's `search_v2` capability is on)
 * picks the key from the owner's own readable list (the API's /sessions, which the engine builds itself) — never a key from the client:
 *   main            -> exactly `agent:main:main`, and only when the list holds it;
 *   whatsapp_owner  -> the owner's DIRECT WhatsApp chat: the readable, non-writable WhatsApp session that is not a group. If the list does
 *                      not hold EXACTLY ONE such session the answer is 404 (an ambiguous list is never guessed at).
 * The answer is `{ source, key }`; the viewer then reads it through the existing readable-key history route.
 */
import { b6Caps, parseEngineStatus } from "@/lib/engine-status";
import type { Deps } from "./basht-chat";

const HEADERS = { "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff" } as const;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: HEADERS });
const KEY = /^agent:[a-z0-9_-]{1,64}:\S{1,200}$/i;
export const MAIN_SESSION_KEY = "agent:main:main";

type Row = { key: string; channel: string; writable: boolean };
export function pickViewerKey(sessions: unknown, source: "main" | "whatsapp_owner"): string | null {
  const rows: Row[] = (Array.isArray(sessions) ? sessions : []).flatMap((r) => {
    const o = (r && typeof r === "object" ? r : {}) as Record<string, unknown>;
    return typeof o.key === "string" && KEY.test(o.key) ? [{ key: o.key, channel: typeof o.channel === "string" ? o.channel : "", writable: o.writable === true }] : [];
  });
  if (source === "main") return rows.some((r) => r.key === MAIN_SESSION_KEY && !r.writable) ? MAIN_SESSION_KEY : null;
  const dm = rows.filter((r) => /whatsapp/i.test(r.channel) && !r.writable && !/group|@g\.us/i.test(r.key));
  return dm.length === 1 ? dm[0].key : null;
}

export async function handleBashtViewer(req: Request, route: string, ctx: { deps: Deps; account: string | null }): Promise<Response | null> {
  if (route !== "viewer") return null;
  if (req.method !== "GET") return json({ error: "not_found" }, 404);
  const source = new URL(req.url).searchParams.get("source");
  if (source !== "main" && source !== "whatsapp_owner") return json({ error: "bad_request" }, 400);
  const { deps, account } = ctx;
  const base = { method: "GET" as const, env: deps.env, timeoutMs: 8_000, maxBytes: 512 * 1024, ...(account ? { account } : {}) };
  // the same feature gate as the rest of search_v2: without the capability this route does not exist
  const st = await deps.callBackend({ path: "/internal/v1/basht/engine-status", ...base });
  if (!b6Caps(st.kind === "ok" && st.status === 200 ? parseEngineStatus(st.json) : null).searchV2) return json({ error: "not_found" }, 404);
  const r = await deps.callBackend({ path: "/internal/v1/basht/sessions", ...base });
  if (r.kind !== "ok" || r.status !== 200) return json({ error: "unavailable" }, 503);
  const key = pickViewerKey((r.json as { sessions?: unknown } | null)?.sessions, source);
  return key ? json({ source, key }) : json({ error: "not_found" }, 404);
}
