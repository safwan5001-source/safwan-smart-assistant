import { beforeEach, describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { installBrowser } from "./setup";
import { runCommand } from "@/lib/commands";
import { threadsStore } from "@/lib/stores";
import { parseThreads } from "@/lib/domain";
import { agentState } from "@/lib/agent-activity";

const WEB = resolve(__dirname, "..");
const src = (p: string) => readFileSync(join(WEB, p), "utf8");
beforeEach(() => { installBrowser(); threadsStore.reset(); });

describe("U1: one conversation — the app is BASHT", () => {
  it("the conversation has exactly ONE on-device thread for its local events; old threads are the archive", async () => {
    const old = await runCommand("chat.send", { threadId: null, text: "محادثة قديمة" });
    const a = await runCommand("chat.send", { threadId: null, main: true, text: "/مهمة أولى" });
    const b = await runCommand("chat.send", { threadId: null, main: true, text: "رد النظام", role: "system" });
    expect(a.status).toBe("executed"); expect(b.status).toBe("executed");
    const threads = threadsStore.getSnapshot();
    const main = threads.filter((t) => t.main);
    expect(main).toHaveLength(1);
    expect(main[0].messages.map((m) => m.text)).toEqual(["/مهمة أولى", "رد النظام"]);
    expect(threads.find((t) => old.status === "executed" && t.id === old.data)?.main).toBeUndefined();
    // the flag survives a reload; existing data without it parses unchanged
    expect(parseThreads(JSON.parse(JSON.stringify(threads))).filter((t) => t.main)).toHaveLength(1);
    expect(parseThreads([{ id: "x", title: "t", created: 1, messages: [] }])[0].main).toBeUndefined();
  });

  it("the conversation's own thread is never refused by the archive's thread cap (a command that already ran is never left to repeat)", async () => {
    threadsStore.set(Array.from({ length: 500 }, (_, i) => ({ id: "t" + i, title: "t", created: i, messages: [] })));
    expect((await runCommand("chat.send", { threadId: null, text: "سلسلة جديدة" })).status).not.toBe("executed");
    expect((await runCommand("chat.send", { threadId: null, main: true, text: "/مهمة" })).status).toBe("executed");
    expect(threadsStore.getSnapshot().filter((t) => t.main)).toHaveLength(1);
    // save → reload round trip keeps ALL 500 archived conversations plus the main thread
    const reloaded = parseThreads(JSON.parse(JSON.stringify(threadsStore.getSnapshot())));
    expect(reloaded).toHaveLength(501);
    expect(reloaded.filter((t) => !t.main)).toHaveLength(500);
    expect(reloaded.some((t) => t.id === "t499")).toBe(true);
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/if \(quick\.handled\) \{ clearSent\(\);/); // B5: the conversation's draft (lib/drafts)
  });

  it("direct Claude backing the conversation never dead-ends at the server's per-conversation cap", async () => {
    const r = await runCommand("chat.send", { threadId: null, main: true, text: "x" });
    expect(r.status).toBe("executed");
    const id = r.status === "executed" ? r.data : "";
    const rot = await runCommand("chat.claude.rotate", { id });
    expect(rot.status).toBe("executed");
    const cid = rot.status === "executed" ? rot.data : "";
    expect(cid).toMatch(/^[0-9a-f-]{36}$/); expect(cid).not.toBe(id);
    expect(parseThreads(JSON.parse(JSON.stringify(threadsStore.getSnapshot()))).find((t) => t.main)?.claudeId).toBe(cid);
    const old = await runCommand("chat.send", { threadId: null, text: "أرشيف" });
    expect((await runCommand("chat.claude.rotate", { id: old.status === "executed" ? old.data : "" })).status).not.toBe("executed");
    expect(src("features/chat/chat-screen.tsx")).toMatch(/e\.code === "conversation_full"[\s\S]*?chat\.claude\.rotate[\s\S]*?assistantService\.chat\(cid/);
  });

  it("a down engine is re-checked automatically and by the conversation's refresh control", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/setInterval\(refreshHealth, 20_000\)/);
    // B5: the refresh control moved from a header icon to «إجراءات هذه المحادثة» (the header's title opens it)
    expect(chat).toMatch(/<ThreadActions [\s\S]*?refresh=\{\(\) => \{ refreshHealth\(\); basht\.refresh\(\); \}\}/);
    expect(src("features/chat/thread-actions.tsx")).toMatch(/\{ label: "تحديث المحادثة", icon: "repeat", run: refresh \}/);
  });

  it("agent state follows BASHT (the engine), not Claude; an unreachable engine reads as offline, never as notes", () => {
    const idle = { phase: "idle" as const, at: 0 };
    const on = { server: "online" as const, assistant: false, version: "1", bashtChat: true };
    expect(agentState({ ...on, basht: "connected" }, idle)).toBe("ready");
    expect(agentState({ ...on, basht: "offline" }, idle)).toBe("offline");
    expect(agentState({ ...on, basht: "starting" }, idle)).toBe("offline");
    // without an engine: direct Claude still backs the conversation, or nothing does
    expect(agentState({ ...on, bashtChat: false, basht: "unconfigured", assistant: true }, idle)).toBe("ready");
    expect(agentState({ ...on, bashtChat: false, basht: "unconfigured" }, idle)).toBe("notes");
  });

  it("free text is sent only to a reachable brain, and the draft is cleared only after BASHT accepted the turn", () => {
    const chat = src("features/chat/chat-screen.tsx");
    // refused up front, nothing recorded, draft kept
    expect(chat).toMatch(/if \(!quick\.handled && \(text \|\| photos\.length(?: \|\| docFiles\.length)?\) && !ready\) \{[\s\S]*?return;\s*\}/);
    expect(chat).toMatch(/try \{ await basht\.send\(text, photos, threadsOn \? \{ tid: sendKey(?:, \.\.\.docsOpt)? \} : \{\}\); clearSent\(\); pics\.clear\(photos\.map\(\(p\) => p\.id\)\);(?: \}|[^\n]*\n[^\n]*\} \/\/ the documents)/);
    expect(chat).toMatch(/const clearSent = \(\) => drafts\(\)\.consume\(sendKey, raw\);/);
    // no silent fallback to notes: Claude backs the chat only when NO engine is configured
    expect(chat).toMatch(/const claudeOn = !bashtOn && aiReady\(status\);/);
    // still ONE conversation: «محادثة جديدة» (B1) resets BASHT's context in the same engine session (nothing deleted), it never opens
    // a second, parallel thread
    expect(chat).toMatch(/const e = await basht\.newConversation\(\);/);
    expect(chat).not.toMatch(/"chat\.create"/);
  });

  it("every entry point lands in the same conversation; the old addresses still work", () => {
    const cfg = src("next.config.ts");
    expect(cfg).toMatch(/source: "\/chat\/basht", destination: "\/chat"/);
    expect(cfg).toMatch(/source: "\/calls", destination: "\/chat\?voice=1"/);
    expect(cfg).not.toMatch(/rewrites/);
    expect(src("features/dashboard/dashboard-screen.tsx")).not.toMatch(/\/chat\/basht/);
    expect(src("features/calls/calls-screen.tsx")).not.toMatch(/href=|next\/link/); // the voice panel hands its text to the composer
  });
});
