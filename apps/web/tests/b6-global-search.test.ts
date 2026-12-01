import { describe, expect, it } from "vitest";
import { DATE_CHIPS, fromMsOf, hitHref, MAIN_SESSION_KEY, pickSourceKey, relativeTime, resultCountText, SOURCE_CHIPS, sourcesOf } from "@/lib/global-search";
import type { BashtSession } from "@/lib/basht-client";
import type { GlobalHit } from "@/lib/basht-threads";

const T1 = "0123456789abcdef0123456789abcdef";
const NOW = new Date("2026-12-01T15:30:00").getTime();
const hit = (over: Partial<GlobalHit>): GlobalHit => ({ source: "app", tid: T1, messageId: "row000007", role: "user", at: NOW, snippet: "x", ...over });
const sess = (key: string, channel: string, over: Partial<BashtSession> = {}): BashtSession => ({ key, label: key, channel, updated_at: 1, writable: false, ...over });

describe("chips", () => {
  it("the four sources and four dates the owner asked for, in Arabic", () => {
    expect(SOURCE_CHIPS.map((c) => c.label)).toEqual(["الكل", "محادثات التطبيق", "الرئيسية", "واتساب"]);
    expect(DATE_CHIPS.map((c) => c.label)).toEqual(["اليوم", "7 أيام", "30 يومًا", "الكل"]);
  });
  it("«الكل» sends no `sources` (the API's default); a chip sends exactly its source", () => {
    expect(sourcesOf("all")).toBeUndefined();
    expect(sourcesOf("app")).toEqual(["app"]);
    expect(sourcesOf("whatsapp_owner")).toEqual(["whatsapp_owner"]);
  });
  it("date chips: today = this local midnight; 7 / 30 days back; all = no bound", () => {
    const midnight = new Date("2026-12-01T00:00:00").getTime();
    expect(fromMsOf("today", NOW)).toBe(midnight);
    expect(fromMsOf("7d", NOW)).toBe(NOW - 7 * 86_400_000);
    expect(fromMsOf("30d", NOW)).toBe(NOW - 30 * 86_400_000);
    expect(fromMsOf("all", NOW)).toBeUndefined();
  });
});

describe("Arabic wording", () => {
  it.each([[0, "0 نتيجة"], [1, "نتيجة واحدة"], [2, "نتيجتان"], [3, "3 نتائج"], [10, "10 نتائج"], [11, "11 نتيجة"], [25, "25 نتيجة"]])("%i → %s", (n, want) => expect(resultCountText(n)).toBe(want));
  it("a cut list says so", () => expect(resultCountText(25, true)).toBe("25 نتيجة (مقتطعة)"));
  it("relative time: now, minutes, hours, yesterday, days; older than a week is the caller's date", () => {
    expect(relativeTime(NOW - 5_000, NOW)).toBe("الآن");
    expect(relativeTime(NOW + 60_000, NOW)).toBe("الآن");
    expect(relativeTime(NOW - 5 * 60_000, NOW)).toMatch(/5/);
    expect(relativeTime(NOW - 3 * 3600_000, NOW)).toMatch(/3/);
    expect(relativeTime(NOW - 26 * 3600_000, NOW)).toBe("أمس");
    expect(relativeTime(NOW - 4 * 86_400_000, NOW)).toMatch(/4/);
    expect(relativeTime(NOW - 30 * 86_400_000, NOW)).toBeNull();
    expect(relativeTime(0, NOW)).toBeNull();
  });
});

describe("where a hit opens", () => {
  it("an app hit → its conversation at that message; the others → the read-only viewer", () => {
    expect(hitHref(hit({}))).toBe(`/chat?c=${T1}&m=row000007`);
    expect(hitHref(hit({ source: "main", tid: null }))).toBe("/chat?r=main&m=row000007");
    expect(hitHref(hit({ source: "whatsapp_owner", tid: null, messageId: "wa-00001" }))).toBe("/chat?r=whatsapp_owner&m=wa-00001");
  });
  it("the viewer's key comes from the owner's readable list only: main exactly; WhatsApp = the newest DIRECT chat, never a group", () => {
    const list = [sess("agent:main:app:owner", "app", { writable: true }), sess(MAIN_SESSION_KEY, "main"), sess("agent:main:whatsapp:direct:+9665", "whatsapp", { updated_at: 5 }),
      sess("agent:main:whatsapp:group:1203@g.us", "whatsapp", { updated_at: 9 })];
    expect(pickSourceKey(list, "main")).toBe(MAIN_SESSION_KEY);
    expect(pickSourceKey(list, "whatsapp_owner")).toBe("agent:main:whatsapp:direct:+9665");
    expect(pickSourceKey([sess("agent:main:whatsapp:group:1@g.us", "whatsapp")], "whatsapp_owner")).toBeNull();
    expect(pickSourceKey([sess("agent:main:app:owner", "app", { writable: true })], "main")).toBeNull();
    expect(pickSourceKey([], "whatsapp_owner")).toBeNull();
    // a writable session is never a read-only source
    expect(pickSourceKey([sess("agent:main:whatsapp:direct:x", "whatsapp", { writable: true })], "whatsapp_owner")).toBeNull();
  });
});
