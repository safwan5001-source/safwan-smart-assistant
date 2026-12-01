/**
 * B5 (P2-B5-1) the conversation's ONE banner slot under the header. Several conditions can hold at once (BASHT offline AND the
 * conversation archived, say); the owner sees the most important one only, in a fixed order, so the conversation never sinks
 * under a stack of strips. Pure: the screen passes the conditions, this picks.
 *
 * Order (plan §4.2): 1 the BASHT session is locked · 2 BASHT is offline (or not configured on the server) · 3 archived automatically
 * by the engine · 3b archived by the owner · 4 BASHT is replying in another conversation · 5 a search window (older messages) is on
 * screen · 6 the conversation could not be loaded.
 */
export type BannerState = {
  locked?: boolean;
  offline?: boolean;
  notConfigured?: boolean;
  autoArchived?: boolean;
  ownerArchived?: boolean;
  busyElsewhere?: boolean;
  searchWindow?: boolean;
  loadFailed?: boolean;
};
export type BannerKind = "locked" | "offline" | "notConfigured" | "autoArchived" | "ownerArchived" | "busyElsewhere" | "searchWindow" | "loadFailed";

/** Highest priority first. */
export const BANNER_ORDER: readonly BannerKind[] = ["locked", "offline", "notConfigured", "autoArchived", "ownerArchived", "busyElsewhere", "searchWindow", "loadFailed"];

export function pickBanner(s: BannerState): BannerKind | null {
  for (const k of BANNER_ORDER) if (s[k]) return k;
  return null;
}
