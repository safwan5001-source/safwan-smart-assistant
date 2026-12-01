/**
 * B5 (P2-B5-6) the reading position: the anchor and its correction, a position per conversation, «أحدث الرسائل» and its count, the
 * announcements. Mutants killed here (plan §8): the correction removed; following while the reader is away; one global position
 * instead of one per conversation; aria-live back on the log. (WebKit measures the real scrolling in e2e/chat-ui/scroll.spec.mjs.)
 */
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { anchorCorrection, countNew, prependedCount, createPositions, isAtBottom, jumpBehavior, jumpVisible, pickAnchor, STICK_PX } from "@/lib/chat-scroll";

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
  it("verifier I-1: the «new» count follows ENGINE rows only (a device-local row on top never hides an older page landing)", () => {
    const list = src("features/chat/message-list.tsx");
    expect(list).toMatch(/const ids = \[\.\.\.\(log\.current\?\.querySelectorAll<HTMLElement>\('article\[id\^="m-"\]'\) \?\? \[\]\)\]\.map\(\(a\) => a\.id\);\s*const before = prependedCount\(ids, firstId\.current\);/);
    // with a local row first the old selector saw no prepend: [l-1, m-1…] vs first «l-1» → 0; engine rows only → the page counts as prepended
    expect(prependedCount(["l-1", "m-a", "m-b", "m-c"], "l-1")).toBe(0);
    expect(prependedCount(["m-a", "m-b", "m-c"], "m-c")).toBe(2);
  });
  it("review I-4: an older page landing ABOVE is not «new» — only rows appended at the end count", () => {
    expect(prependedCount(["m1", "m2", "m3", "m4"], "m3")).toBe(2);
    expect(prependedCount(["m3", "m4"], "m3")).toBe(0);
    expect(prependedCount(["m3", "m4"], null)).toBe(0);
    expect(prependedCount(["m3", "m4"], "gone")).toBe(0);
    expect(countNew(0, 50, 100, false, 50)).toBe(0); // 50 older rows, nothing new
    expect(countNew(0, 50, 101, false, 50)).toBe(1); // and one reply at the end
    const ml = src("features/chat/message-list.tsx");
    expect(ml).toMatch(/const before = prependedCount\(ids, firstId\.current\)/);
    expect(ml).toMatch(/countNew\(n, rowsRef\.current, rows, stick\.current, before\)/);
  });
  it("instant over more than two screens or with reduced motion, smooth otherwise", () => {
    expect(jumpBehavior(1500, 700, false)).toBe("instant");
    expect(jumpBehavior(900, 700, false)).toBe("smooth");
    expect(jumpBehavior(900, 700, true)).toBe("instant");
  });
  it("sits at the END side (left in RTL: the owner's bubbles are on the right — review M-4) above the composer, 44 px, glass", () => {
    expect(src("features/chat/chat.css")).toMatch(/\.chat-jump \{ position: absolute; inset-block-end: 10px; inset-inline-end: 12px;[^}]*inline-size: 44px; block-size: 44px;/);
  });
});

describe("announcements: the log is silent, one status region speaks", () => {
  it("role=log with aria-live=off; a hidden role=status region", () => {
    const list = src("features/chat/message-list.tsx");
    expect(list).toMatch(/className="chat-log" ref=\{log\} onScroll=\{onScroll\} role="log" aria-live="off"/);
    expect(list).toMatch(/<div className="sr-only" role="status">\{said\}<\/div>/);
  });
  it("«باشت يكتب الرد» once when a reply starts, how it ended when it ends — never the streaming text", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/if \(replyRun && replyRun !== lastRun\.current\?\.id\) say\("باشت يكتب الرد"\);/);
    // Codex P2: the direct-Claude fallback (streaming, no basht.live) is announced the same way: the run is either source
    expect(chat).toMatch(/const claudeRun = !bashtOn && streaming \? "claude:" \+ streaming\.threadId : null;/);
    expect(chat).toMatch(/const replyRun = liveRun \?\? claudeRun;/);
    expect(chat).toMatch(/\}, \[replyRun, activity\.phase\]\);/);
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
    expect(src("lib/row-keys.ts")).toMatch(/run && run !== liveRunId && last\.get\(run\) === n \? `r-\$\{run\}`/);
    expect(chat).toMatch(/<article key=\{"r-" \+ live\.runId\} className="bubble assistant streaming" aria-busy="true">/);
    // the engine row: heading, who, «resumed», voice, BODY · the live reply: heading, who, false, false, BODY
    expect(chat).toMatch(/<span className="who"><BrandMark size="xs" \/>باشت<\/span>\s*\{false\}\{false/);
    expect(chat).toMatch(/\{\[\.\.\.timeline,/);
  });
});


describe("review fixes wired in the screen (behaviour: e2e/chat-ui/review.spec.mjs)", () => {
  const chat = src("features/chat/chat-screen.tsx");
  it("I-2: both hooks' stop() say whether the engine took it; a refused stop gives the button back", () => {
    const hook = src("features/chat/use-basht.ts");
    expect(hook.match(/const stop = useCallback\(async \(\): Promise<boolean>/g)?.length).toBe(2);
    expect(hook.match(/setError\(errText\(e\)\); return false; \}/g)?.length).toBeGreaterThanOrEqual(2);
    expect(chat).toMatch(/if \(!\(await basht\.stop\(\)\)\) \{ clearTimeout\(stopTimer\.current\); setStopping\(false\); \}/);
    expect(chat).toMatch(/stopTimer\.current = setTimeout\(\(\) => setStopping\(false\), STOP_WAIT_MS\)/);
  });
  it("I-3: «ملف» has its own input, always kept on the device (never the photo path)", () => {
    expect(chat).toMatch(/<PlusSheet open=[^\n]*file=\{filePicker\}/);
    expect(chat).toMatch(/ref=\{filePicker\}[^>]*onChange=\{\(e\) => void addFiles\(e\.target\.files, \{ localOnly: true \}\)\}/);
    expect(chat).toMatch(/if \(bashtOn && !localOnly\) \{ files = await pics\.take\(files\)/);
  });
  it("I-6 / m-2: a request not announced before is said (by id: returning to a conversation does not say it again)", () => {
    expect(chat).toMatch(/const fresh = ids\.filter\(\(id\) => !announcedApprovals\.current\.has\(id\)\);/);
    expect(chat).toMatch(/if \(fresh\.length\) say\("طلب ينتظر موافقتك"\);/);
    expect(chat).toMatch(/fresh\.forEach\(\(id\) => announcedApprovals\.current\.add\(id\)\);/); // remembered: said once
    expect(chat).toMatch(/<ApprovalInlineCard [^>]*onPending=\{onApprovals\}/);
    expect(src("features/chat/approval-inline-card.tsx")).toMatch(/useEffect\(\(\) => \{ onPending\?\.\(ids \? ids\.split\(","\) : \[\]\); \}, \[ids, onPending\]\);/);
  });
  it("M-3: only a reply that ended in the conversation on screen is announced", () => {
    expect(chat).toMatch(/else if \(!replyRun && lastRun\.current && lastRun\.current\.conv === conv\)/);
  });
  it("M-5: a conversation that could not be read shows «تعذّر تحميل المحادثة» with one retry", () => {
    expect(chat).toMatch(/loadFailed: bashtOn && basht\.gate === "open" && basht\.messages !== null && basht\.messages\.length === 0 && basht\.loadError,/);
    // I-C: only the history load sets it (both hooks), and it is cleared by a successful load and a conversation switch
    const hook = src("features/chat/use-basht.ts");
    expect(hook.match(/setError\(errText\(e\)\); setLoadError\(true\);/g)?.length).toBe(2);
    expect(hook.match(/setLoadError\(true\)/g)?.length).toBe(2);
    expect(hook.match(/setLoadError\(false\);/g)?.length).toBe(4);
    expect(chat).toMatch(/banner === "loadFailed" \? \(/);
  });
});

describe("review survivors: the capture's early stop and the jump's words (mutants P6, R11)", () => {
  const ml = src("features/chat/message-list.tsx");
  it("perf: the anchor capture measures rows only until the first one on screen (never all of a long log)", () => {
    expect(ml).toMatch(/for \(const a of el\.querySelectorAll<HTMLElement>\("article\[id\]"\)\) \{ const r = a\.getBoundingClientRect\(\); list\.push\(\{ id: a\.id, top: r\.top, bottom: r\.bottom \}\); if \(r\.bottom > t \+ 1\) break; \}/);
  });
  it("I-5: the jump's spoken count gives way to the NEXT announcement at once, and clears by itself after 4 s", () => {
    expect(ml).toMatch(/useEffect\(\(\) => \{ if \(announce === heard\.current\) return; heard\.current = announce; setSaid\(announce\); \}, \[announce\]\);/);
    expect(ml).toMatch(/const t = setTimeout\(\(\) => setSaid\(""\), 4000\)/);
    // m-1: after the 4 s the region is EMPTY — the old announcement is never put back
    expect(ml).toMatch(/role="status">\{said\}<\/div>/);
    expect(ml).not.toMatch(/said \|\| announce/);
  });
});

describe("Codex P2: device-local messages take part in the reading-position anchor", () => {
  it("a local bubble (direct-Claude fallback, archive) has a stable id the anchor selector finds, apart from engine rows", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/<article key=\{m\.id\} id=\{m\.id \? "l-" \+ m\.id : undefined\} className=\{"bubble " \+ \(m\.role \?\? "user"\)\}>/);
    expect(src("features/chat/message-list.tsx")).toMatch(/querySelectorAll<HTMLElement>\("article\[id\]"\)/);
  });
});
