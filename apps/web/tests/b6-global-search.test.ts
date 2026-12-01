import { describe, expect, it } from "vitest";
import { CHIP_DEBOUNCE_MS, DATE_CHIPS, DEBOUNCE_MS, fromMsOf, MIN_QUERY, relativeTime, resultCountText, retryDelayMs, SOURCE_CHIPS, sourcesOf } from "@/lib/global-search";
import { hitHref, isReadonlySource } from "@/lib/search-open";
import { pickViewerKey, MAIN_SESSION_KEY } from "@/server/basht-viewer";
import type { GlobalHit } from "@/lib/basht-threads";

const T1 = "0123456789abcdef0123456789abcdef";
const NOW = new Date("2026-12-01T15:30:00").getTime();
const hit = (over: Partial<GlobalHit>): GlobalHit => ({ source: "app", tid: T1, messageId: "row000007", role: "user", at: NOW, snippet: "x", ...over });
const sess = (key: string, channel: string, over: Record<string, unknown> = {}) => ({ key, label: key, channel, updated_at: 1, writable: false, ...over });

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
  it("only the two read-only sources open the viewer", () => {
    expect(isReadonlySource("main")).toBe(true);
    expect(isReadonlySource("whatsapp_owner")).toBe(true);
    for (const v of ["app", "agent:main:main", "whatsapp_group", "", null, undefined, 5]) expect(isReadonlySource(v)).toBe(false);
  });
  it("the SERVER picks the viewer's key from the owner's readable list: main exactly; WhatsApp = the one direct chat, never a group, never a guess", () => {
    const list = [sess("agent:main:app:owner", "app", { writable: true }), sess(MAIN_SESSION_KEY, "main"), sess("agent:main:whatsapp:direct:+9665", "whatsapp", { updated_at: 5 }),
      sess("agent:main:whatsapp:group:1203@g.us", "whatsapp", { updated_at: 9 })];
    expect(pickViewerKey(list, "main")).toBe(MAIN_SESSION_KEY);
    expect(pickViewerKey(list, "whatsapp_owner")).toBe("agent:main:whatsapp:direct:+9665");
    expect(pickViewerKey([sess("agent:main:whatsapp:group:1@g.us", "whatsapp")], "whatsapp_owner")).toBeNull();
    expect(pickViewerKey([sess("agent:main:app:owner", "app", { writable: true })], "main")).toBeNull();
    expect(pickViewerKey([], "whatsapp_owner")).toBeNull();
    expect(pickViewerKey("junk", "main")).toBeNull();
    // writable is never read-only; two direct chats are ambiguous: refused, not guessed
    expect(pickViewerKey([sess("agent:main:whatsapp:direct:x", "whatsapp", { writable: true })], "whatsapp_owner")).toBeNull();
    expect(pickViewerKey([sess("agent:main:whatsapp:direct:a", "whatsapp"), sess("agent:main:whatsapp:direct:b", "whatsapp")], "whatsapp_owner")).toBeNull();
  });
});

describe("the search budget", () => {
  it("3 letters at least; typing waits 400 ms, a chip 300 ms; a 429's retry waits the server's Retry-After, 60 s at most (15 s if it said nothing)", () => {
    expect(MIN_QUERY).toBe(3);
    expect(DEBOUNCE_MS).toBe(400);
    expect(CHIP_DEBOUNCE_MS).toBe(300);
    expect(retryDelayMs(7)).toBe(7000);
    expect(retryDelayMs(500)).toBe(60_000);
    expect(retryDelayMs(null)).toBe(15_000);
    expect(retryDelayMs(0)).toBe(15_000);
  });
});
