"use client";
/**
 * B5 (P2-B5-1) the one banner under the header: the screen picks WHICH condition shows (lib/chat-banner pickBanner, fixed priority)
 * and passes its content; this places it. At most one action per banner, ≥ 44 px (the pieces it shows already are).
 */
import type { ReactNode } from "react";
import type { BannerKind } from "@/lib/chat-banner";

export default function BannerSlot({ kind, children }: { kind: BannerKind | null; children: ReactNode }) {
  if (!kind || children == null || children === false) return null;
  return <div className="chat-banner" data-kind={kind}>{children}</div>;
}
