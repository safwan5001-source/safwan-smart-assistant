// @vitest-environment happy-dom
/**
 * Flags off must be EXACTLY today's app: the app-wide search dialog (rendered by the shell on every page) asks the server nothing about
 * capabilities unless BASHT chat is configured, and fetches nothing of the conversations search unless search_v2 is on.
 */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const assistant = vi.hoisted(() => ({ status: { server: "checking" } as Record<string, unknown> }));
vi.mock("@/components/assistant-context", () => ({ useAssistant: () => ({ status: assistant.status, refresh() {}, refreshQuiet() {}, checkedAt: null }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock("@/features/search/global-search", () => ({ default: function Lazy() { return createElement("div", { "data-lazy-search": "loaded" }); } }));

import SearchDialog from "@/components/search-dialog";
import { engineStatusStore } from "@/lib/engine-status-store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const tick = (ms = 0) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
let fetched: string[];
let caps: Record<string, unknown> | null;
let root: Root | null = null;
beforeEach(() => {
  fetched = []; caps = null; engineStatusStore.reset();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    fetched.push(String(url));
    return new Response(JSON.stringify({ ok: true, features: [], ...(caps ? { capabilities: caps } : {}) }), { status: 200 });
  }));
});
afterEach(() => { act(() => root?.unmount()); root = null; document.body.innerHTML = ""; vi.unstubAllGlobals(); });
async function open(status: Record<string, unknown>, initialMode: "app" | "chats" = "app") {
  assistant.status = status;
  const el = document.createElement("div");
  document.body.appendChild(el);
  act(() => { root = createRoot(el); root.render(createElement(SearchDialog, { open: true, onClose: () => {}, initialMode })); });
  await tick(30);
  return document.body;
}

describe("the app search dialog with the flags off", () => {
  it.each([[{ server: "checking" }], [{ server: "offline" }], [{ server: "online", assistant: false, version: "1", basht: "unconfigured", bashtChat: false }]])(
    "BASHT chat not configured (%j): opening (⌘K) makes NO request to engine-status, /events or /threads/read, and nothing of the conversations search loads", async (status) => {
      const body = await open(status as Record<string, unknown>, "chats");
      expect(fetched).toEqual([]);
      expect(body.textContent).not.toContain("في المحادثات");
      expect(body.textContent).toContain("البحث يشمل بيانات هذا الجهاز فقط.");
      expect(body.querySelector("[data-lazy-search]")).toBeNull();
      await tick(200);
      expect(fetched.filter((u) => /engine-status|\/events|threads\/read/.test(u))).toEqual([]);
    });
  it("BASHT configured but the capability absent: one status read (as the app already does), no mode switch, the old wording, the search UI never loaded", async () => {
    const body = await open({ server: "online", assistant: false, version: "1", basht: "connected", bashtChat: true }, "chats");
    expect(fetched.filter((u) => u.includes("/api/basht/engine-status"))).toHaveLength(1);
    expect(fetched.filter((u) => /\/events|threads\/read/.test(u))).toEqual([]);
    expect(body.textContent).not.toContain("في المحادثات");
    expect(body.textContent).toContain("البحث يشمل بيانات هذا الجهاز فقط.");
    expect(body.querySelector("[data-lazy-search]")).toBeNull();
  });
  it("search_v2 on: the switch appears, and only now is the conversations search loaded (in its own mode)", async () => {
    caps = { search_v2: true };
    const body = await open({ server: "online", assistant: false, version: "1", basht: "connected", bashtChat: true }, "app");
    expect(body.textContent).toContain("في المحادثات");
    expect(body.querySelector("[data-lazy-search]")).toBeNull(); // «في التطبيق» is the open mode: still nothing loaded
    await act(async () => { ([...body.querySelectorAll("button")].find((b) => b.textContent === "في المحادثات") as HTMLButtonElement).click(); });
    await tick(30);
    expect(body.querySelector("[data-lazy-search]")).not.toBeNull();
    expect(body.textContent).not.toContain("هذا الجهاز فقط.");
  });
  it("the shell's search dialog statically imports none of the search UI, the Arabic folding, the threads client or the engine-status store", () => {
    const src = readFileSync("components/search-dialog.tsx", "utf8");
    for (const bad of ["features/search/global-search", "features/search/chats-layer", "lib/arabic-search", "lib/basht-threads", "lib/engine-status-store", "lib/global-search", "lib/search-cap", "lib/search-open"]) expect(src, bad).not.toMatch(new RegExp(`^import (?!type)[^\\n]*from "@/${bad}"`, "m")); // (a type-only import is erased)
    expect(src).toContain("lazy(() => import(\"@/features/search/chats-layer\")");
    const chat = readFileSync("features/chat/chat-screen.tsx", "utf8");
    for (const bad of ["features/search/global-search", "lib/arabic-search", "lib/global-search"]) expect(chat, bad).not.toMatch(new RegExp(`from "@/${bad}"`));
  });
});
