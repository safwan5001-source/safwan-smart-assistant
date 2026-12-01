/**
 * B6-3: where a global search hit opens — kept tiny on purpose: the chat screen and the search dialog import it without pulling the
 * search screen, the Arabic folding or the threads client.
 */
import type { GlobalHit } from "./basht-threads";

/** An app hit → its conversation at that message; the others → the read-only viewer (`r` = which one; the SERVER names the engine key). */
export function hitHref(h: Pick<GlobalHit, "source" | "tid" | "messageId">): string {
  const m = `m=${encodeURIComponent(h.messageId)}`;
  return h.source === "app" && h.tid ? `/chat?c=${h.tid}&${m}` : `/chat?r=${h.source === "main" ? "main" : "whatsapp_owner"}&${m}`;
}
export const READONLY_SOURCES = ["main", "whatsapp_owner"] as const;
export type ReadonlySource = (typeof READONLY_SOURCES)[number];
export const isReadonlySource = (v: unknown): v is ReadonlySource => v === "main" || v === "whatsapp_owner";
