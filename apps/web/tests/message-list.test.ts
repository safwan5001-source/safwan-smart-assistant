/**
 * B5 (P2-B5-6) the reading position: the anchor and its correction, a position per conversation, «أحدث الرسائل» and its count, the
 * announcements. Mutants killed here (plan §8): the correction removed; following while the reader is away; one global position
 * instead of one per conversation; aria-live back on the log. (WebKit measures the real scrolling in e2e/chat-ui/scroll.spec.mjs.)
 */
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { anchorCorrection, countNew, createPositions, isAtBottom, jumpBehavior, jumpVisible, pickAnchor, STICK_PX } from "@/lib/chat-scroll";

const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

describe("the anchor keeps the reading position", () => {
  it("the first message whose bottom is below the log's top, with its offset", () => {
    const rows = [{ id: "m-1", top: -300, bottom: -10 }, { id: "m-2", top: -10, bottom: 120 }, { id: "m-3", top: 120, bottom: 300 }];
    expect(pickAnchor(rows, 0)).toEqual({ id: "m-2", offset: -10 });
    expect(pickAnchor([], 0)).toBeNull();
  });
  it("rows landing above it move it down by their height: the log scrolls by exactly that", () => {
    expect(anchorCorrection({ id: "m-2", offset: -10 }, 1490, 0)).toBe(1500);
    expect(anchorCorrection({ id: "m-2", offset: -10 }, -10, 0)).toBe(0);
    expect(anchorCorrection({ id: "m-2", offset: 40 }, 40.3, 0)).toBe(0); // sub-pixel noise is no change
    expect(anchorCorrection(null, 100, 0)).toBe(0);
    expect(anchorCorrection({ id: "gone", offset: 0 }, null, 0)).toBe(0);
  });
  it("the list corrects every commit and every content resize while the reader is away; follows only at the bottom", () => {
    const list = src("features/chat/message-list.tsx");
    expect(list).toMatch(/if \(stick\.current\) \{ el\.scrollTop = el\.scrollHeight; return; \}/);
    expect(list).toMatch(/const d = anchorCorrection\(a, [^;]+\);\s*if \(d\) el\.scrollTop \+= d;/);
    // every commit schedules ONE settle for the frame (requestAnimationFrame: before that frame's paint)
    expect(list).toMatch(/const schedule = useCallback\(\(\) => \{ if \(!frame\.current\) frame\.current = requestAnimationFrame\(\(\) => \{ frame\.current = 0; settleRef\.current\(\); \}\); \}, \[\]\);/);
    expect(list).toMatch(/useLayoutEffect\(\(\) => \{ schedule\(\); \}\);/);
    expect(list).toMatch(/new ResizeObserver\(\(\) => settle\(\)\)/);
    expect(list).toMatch(/if \(log\.current\) ro\.observe\(log\.current\);/); // the keyboard shrinking the log keeps its end in view
  });
  it("«at the bottom» is within 80 px", () => {
    expect(STICK_PX).toBe(80);
    expect(isAtBottom(2000, 1250, 700)).toBe(true);
    expect(isAtBottom(2000, 1200, 700)).toBe(false);
  });
});

describe("a position per conversation (memory)", () => {
  it("A and B are remembered apart", () => {
    const p = createPositions();
    p.set("c:A", { atBottom: false, anchor: { id: "m-7", offset: 12 } });
    p.set("c:B", { atBottom: true, anchor: null });
    expect(p.get("c:A")).toEqual({ atBottom: false, anchor: { id: "m-7", offset: 12 } });
    expect(p.get("c:B")?.atBottom).toBe(true);
    expect(p.get("c:C")).toBeNull();
  });
  it("the screen keys the list by the conversation", () => {
    expect(src("features/chat/chat-screen.tsx")).toMatch(/<MessageList ref=\{listApi\} listKey=\{view\.kind === "main" \? "c:" \+ convKey : view\.kind === "engine" \? "e:" \+ view\.key : "a:" \+ view\.id\}/);
    expect(src("features/chat/message-list.tsx")).toMatch(/positions\.set\(keyRef\.current, \{ atBottom: stick\.current, anchor: anchor\.current \}\);/);
  });
});

describe("«أحدث الرسائل»", () => {
  it("shows beyond one screen, or when new rows came while away", () => {
    expect(jumpVisible(900, 700, 0)).toBe(true);
    expect(jumpVisible(500, 700, 0)).toBe(false);
    expect(jumpVisible(120, 700, 2)).toBe(true);
    expect(jumpVisible(40, 700, 2)).toBe(false);
  });
  it("counts rows that arrived while away; at the bottom the count is zero", () => {
    expect(countNew(0, 10, 12, false)).toBe(2);
    expect(countNew(2, 12, 13, false)).toBe(3);
    expect(countNew(3, 13, 14, true)).toBe(0);
    expect(countNew(1, 14, 12, false)).toBe(1);
  });
  it("instant over more than two screens or with reduced motion, smooth otherwise", () => {
    expect(jumpBehavior(1500, 700, false)).toBe("instant");
    expect(jumpBehavior(900, 700, false)).toBe("smooth");
    expect(jumpBehavior(900, 700, true)).toBe("instant");
  });
  it("sits at the start side (right in RTL) above the composer, 44 px, glass", () => {
    expect(src("features/chat/chat.css")).toMatch(/\.chat-jump \{ position: absolute; inset-block-end: 10px; inset-inline-start: 12px;[^}]*inline-size: 44px; block-size: 44px;/);
  });
});

describe("announcements: the log is silent, one status region speaks", () => {
  it("role=log with aria-live=off; a hidden role=status region", () => {
    const list = src("features/chat/message-list.tsx");
    expect(list).toMatch(/className="chat-log" ref=\{log\} onScroll=\{onScroll\} role="log" aria-live="off"/);
    expect(list).toMatch(/<div className="sr-only" role="status">\{said \|\| announce\}<\/div>/);
  });
  it("«باشت يكتب الرد» once when a reply starts, how it ended when it ends — never the streaming text", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/if \(liveRun && liveRun !== lastRun\.current\) setAnnounce\("باشت يكتب الرد"\);/);
    expect(chat).toMatch(/"أُوقف الرد" : activity\.phase === "reply_failed" \? "تعذّر رد باشت" : "اكتمل رد باشت"/);
    expect(chat).not.toMatch(/aria-live="polite" aria-label="رسائل المحادثة"/);
  });
  it("no smooth scrolling in the log's CSS (a send and a switch jump at once)", () => {
    expect(src("features/chat/chat.css")).not.toMatch(/scroll-behavior:\s*smooth/);
  });
});

describe("perf: the finished reply keeps the live reply's DOM", () => {
  it("the live reply and the reply row share the key r-<run>, with the body in the same slot", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/m\.role === "assistant" && m\.runId \? `r-\$\{m\.runId\}`/);
    expect(chat).toMatch(/<article key=\{"r-" \+ live\.runId\} className="bubble assistant streaming" aria-busy="true">/);
    // the engine row: heading, who, «resumed», voice, BODY · the live reply: heading, who, false, false, BODY
    expect(chat).toMatch(/<span className="who"><BrandMark size="xs" \/>باشت<\/span>\s*\{false\}\{false/);
    expect(chat).toMatch(/\{\[\.\.\.timeline,/);
  });
});

