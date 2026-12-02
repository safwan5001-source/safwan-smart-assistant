/**
 * B5 verifier round 2, perf: no long task at the send tap (CPU ×4, iPhone emulation; e2e/chat-ui/perf-hot.mjs measures it). The tap's
 * own task only checks and returns: the send's work and the screen's re-render run in the next task, the busy look renders as a
 * transition (in slices), a second tap never sends twice (a ref set at the tap), and an activity change re-renders the app shell's
 * orbs only — not its navigation, icons and search dialog. Also: no `:has(… :focus)` rule re-checked on every DOM change.
 */
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");
const chat = src("features/chat/chat-screen.tsx");
const send = chat.slice(chat.indexOf("const send = async () => {"), chat.indexOf("/** A voice note: recorded here"));

describe("the send tap: one short task, then the work", () => {
  it("a second tap is refused by a ref set AT the tap (before any re-render), cleared when the send ends", () => {
    expect(chat).toMatch(/const sendingIn = useRef\(new Set<string>\(\)\);/);
    const guard = send.indexOf("if (sendingIn.current.has(sendKey)) return;");
    const mark = send.indexOf("sendingIn.current.add(sendKey);");
    const yieldAt = send.indexOf("await new Promise<void>((r) => setTimeout(r, 0));");
    expect(guard).toBeGreaterThan(-1);
    expect(mark).toBeGreaterThan(guard);
    expect(yieldAt).toBeGreaterThan(mark); // guarded first, then the tap's task ends
    // B7: the documents of the send are locked at the tap (right after the mark) and unlocked in the same `finally` on every exit
    const lockAt = send.indexOf("docs.queue?.lock(docIds);");
    expect(lockAt).toBeGreaterThan(mark); expect(lockAt).toBeLessThan(yieldAt);
    expect(send).toMatch(/finally \{ docs\.queue\?\.unlock\(docIds\); setBusyFor\(sendKey, false\); sendingIn\.current\.delete\(sendKey\); \}/);
  });
  it("the tap's task ends before the send's work: the yield comes before the busy state, the quick command and the request", () => {
    const yieldAt = send.indexOf("await new Promise<void>((r) => setTimeout(r, 0));");
    expect(yieldAt).toBeLessThan(send.indexOf("setBusyFor(sendKey, true)"));
    expect(yieldAt).toBeLessThan(send.indexOf("runQuickCommand(text)"));
    expect(yieldAt).toBeLessThan(send.indexOf("basht.send("));
    // the text sent is the draft as it was at the tap
    expect(send.indexOf("const raw = drafts().get(convKey);")).toBeLessThan(yieldAt);
  });
  it("the busy look is a transition (rendered in slices)", () => {
    expect(send).toMatch(/startTransition\(\(\) => setBusyFor\(sendKey, true\)\);/);
  });
});

describe("the app shell: an activity change re-renders the orbs, not the chrome", () => {
  const shell = src("components/app-shell.tsx");
  it("navigation, tab links, the top actions and the search dialog are made once per route", () => {
    expect(shell).toMatch(/const navLinks = useMemo\(\(\) => NAV\.map\(\(n\) => \(\n[^]*?\n  \)\), \[pathname\]\);\n  const tabLinks/);
    expect(shell).toMatch(/const tabLinks = useMemo\(\(\) => TABS\.map\(\(n\) => \{\n[^]*?\n  \}\), \[pathname\]\);\n  const topActions/);
    expect(shell).toMatch(/const search = useMemo\(\(\) => <SearchDialog open=\{searchOpen\} onClose=\{closeSearch\} initialMode=\{searchMode\} \/>, \[searchOpen, closeSearch, searchMode\]\);/);
    expect(shell).toMatch(/const topActions = useMemo\(/);
    expect(shell).toMatch(/const BELL = <NotificationBell \/>;/);
    expect(shell).not.toMatch(/onClose=\{\(\) => setSearchOpen\(false\)\}/);
  });
});

describe("no :has() rule on focus (re-checked on every DOM change of the conversation)", () => {
  it("chat.css and globals.css", () => {
    expect(src("features/chat/chat.css") + src("app/globals.css")).not.toMatch(/:has\([^)]*:focus/);
  });
});
