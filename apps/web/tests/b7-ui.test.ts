// @vitest-environment happy-dom
/**
 * BASHT B7 (W), RENDERED: the flag-off screens are IDENTICAL to the pre-B7 ones (the «+» sheet, /files, a message's media — each
 * rendered next to a copy of the file as it was on origin/main, tests/fixtures/pre-b7), and with files_v1 the new parts render as
 * specified: «إلى باشت» + «حفظ على جهازك فقط», the upload chips (progress, warnings before the send, «أكمل الرفع»), a message's document
 * chip with its notes and actions, the global search's «ملفات», and the /files tabs.
 */
import { act, createElement, type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

const search = vi.hoisted(() => ({ params: new URLSearchParams() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => {}, replace: () => {} }), useSearchParams: () => search.params, usePathname: () => "/" }));
vi.mock("@/components/dialogs", () => ({ useDialogs: () => ({ confirm: async () => true, prompt: async () => null, toast: () => {} }) }));
const assist = vi.hoisted(() => ({ status: { server: "checking" } as Record<string, unknown> }));
vi.mock("@/components/assistant-context", async (orig) => ({ ...(await orig<typeof import("@/components/assistant-context")>()), useAssistant: () => ({ status: assist.status, refresh: () => {}, refreshQuiet: () => {}, checkedAt: null }) }));
const cap = vi.hoisted(() => ({ value: { on: false, office: false, usage: null as null | { count: number; bytes: number }, limits: null } }));
vi.mock("@/lib/files-cap", async (orig) => ({ ...(await orig<typeof import("@/lib/files-cap")>()), watchFilesCap: (f: (c: typeof cap.value) => void) => { f(cap.value); return () => {}; } }));

import PlusSheet from "@/features/chat/plus-sheet";
import OldPlusSheet from "./fixtures/pre-b7/plus-sheet";
import FilesScreen from "@/features/files/files-screen";
import OldFilesScreen from "./fixtures/pre-b7/files-screen";
import MessageMedia from "@/features/chat/message-media";
import OldMessageMedia from "./fixtures/pre-b7/message-media";
import { ComposerFiles } from "@/features/chat/composer-files";
import MessageFile from "@/features/chat/message-file";
import GlobalSearch from "@/features/search/global-search";
import { createUploadQueue, type XhrLike } from "@/lib/file-upload";
import type { GlobalSearchBody, GlobalSearchResult } from "@/lib/basht-threads";
import type { BashtMedia } from "@/lib/basht-client";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const FID = "11111111-2222-4333-8444-555555555555";
let roots: Root[] = [];
afterEach(() => { for (const r of roots) act(() => r.unmount()); roots = []; document.body.innerHTML = ""; cap.value = { on: false, office: false, usage: null, limits: null }; search.params = new URLSearchParams(); assist.status = { server: "checking" }; vi.unstubAllGlobals(); });
function mount(el: ReactElement): HTMLElement {
  const host = document.createElement("div"); document.body.appendChild(host);
  const root = createRoot(host); roots.push(root);
  act(() => root.render(el));
  return host;
}
const tick = (ms = 0) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
const ref = () => ({ current: null });
class MiniXhr implements XhrLike {
  status = 0; responseText = ""; timeout = 0;
  upload = { onprogress: null as XhrLike["upload"]["onprogress"], onload: null as (() => void) | null };
  onload: (() => void) | null = null; onerror: (() => void) | null = null; ontimeout: (() => void) | null = null; onabort: (() => void) | null = null;
  open() {} setRequestHeader() {} send() {} abort() { this.onabort?.(); } getResponseHeader() { return null; }
  fire(s: number, b: unknown) { this.status = s; this.responseText = JSON.stringify(b); this.onload?.(); }
}
const sheetProps = { open: true, onClose: () => {}, photos: ref(), camera: ref(), file: ref(), photoCount: 0, modelReadsImages: null, onFill: () => {} };

describe("flag off: byte-for-byte the screens before B7", () => {
  it("the «+» sheet without `toBasht` renders exactly the pre-B7 markup (and with it: «إلى باشت» + «حفظ على جهازك فقط»)", () => {
    for (const p of [sheetProps, { ...sheetProps, photoCount: 8, modelReadsImages: false }]) {
      expect(renderToStaticMarkup(createElement(PlusSheet, p))).toBe(renderToStaticMarkup(createElement(OldPlusSheet, p)));
    }
    const on = mount(createElement(PlusSheet, { ...sheetProps, toBasht: { picker: ref(), count: 0, max: 3, office: true } }));
    const tiles = [...on.querySelectorAll(".plus-tile strong")].map((x) => x.textContent);
    expect(tiles).toEqual(["الصور", "الكاميرا", "إلى باشت", "حفظ على جهازك فقط"]);
    expect(on.querySelector(".plus-tiles.four")).not.toBeNull();
    const full = mount(createElement(PlusSheet, { ...sheetProps, toBasht: { picker: ref(), count: 3, max: 3, office: false } }));
    const tile = [...full.querySelectorAll<HTMLButtonElement>(".plus-tile")].find((b) => b.textContent?.includes("إلى باشت"))!;
    expect(tile.disabled).toBe(true);
    expect(full.textContent).toContain("بلغت 3 ملفات");
    expect(full.textContent).toContain("ملفات Word وExcel وPowerPoint تبقى على جهازك الآن");
  });
  it("/files without files_v1 renders exactly the pre-B7 screen (no tabs, no request)", () => {
    expect(renderToStaticMarkup(createElement(FilesScreen))).toBe(renderToStaticMarkup(createElement(OldFilesScreen)));
    const host = mount(createElement(FilesScreen));
    expect(host.querySelector("[role=tablist]")).toBeNull();
  });
  it("a message's media without the B7 fields renders exactly as before (files, images, links)", () => {
    const media: BashtMedia[] = [{ kind: "file", name: "doc-1.pdf", ref: "a".repeat(32), mime: "application/pdf", size: 1200, available: true },
      { kind: "file", name: "x.csv", ref: "b".repeat(32), mime: "text/csv", size: 10, available: false }, { kind: "link", name: "رابط", url: "https://example.com" }];
    const p = { sessionKey: "thread:" + "0".repeat(32), messageId: "row000001", media };
    expect(renderToStaticMarkup(createElement(MessageMedia, p))).toBe(renderToStaticMarkup(createElement(OldMessageMedia, p)));
  });
});

describe("files_v1 on", () => {
  it("/files: two tabs («على جهازك» selected, «مع باشت»), keyboard arrows switch, ?tab=basht opens the server library", async () => {
    const fetches: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (u: string, init?: RequestInit) => { fetches.push(u + " " + (init?.body ?? "")); return new Response(JSON.stringify({ items: [
      { id: FID, name: "عقد الإيجار.pdf", kind: "pdf", size: 2048, direction: "in", thread: null, createdAt: 1_700_000_000_000, available: true }], next: null }), { status: 200 }); }));
    // BASHT chat configured but files_v1 off: still today's screen
    assist.status = { server: "online", bashtChat: true };
    expect(mount(createElement(FilesScreen)).querySelector("[role=tablist]")).toBeNull();
    cap.value = { on: true, office: true, usage: { count: 2, bytes: 1_500_000_000 }, limits: null };
    const host = mount(createElement(FilesScreen));
    const tabs = [...host.querySelectorAll<HTMLButtonElement>("[role=tab]")];
    expect(tabs.map((t) => [t.textContent, t.getAttribute("aria-selected")])).toEqual([["على جهازك", "true"], ["مع باشت", "false"]]);
    expect(host.querySelector("#files-panel-device .dropzone")).not.toBeNull(); // the device library, unchanged, inside its tab
    act(() => { tabs[0].focus(); tabs[0].dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); });
    await tick(30); await tick(30);
    expect(host.querySelector('[role=tab][aria-selected="true"]')?.textContent).toBe("مع باشت");
    expect(document.activeElement?.id).toBe("files-tab-basht");
    await tick(400);
    expect(fetches.some((f) => f.startsWith("/api/basht/files/list"))).toBe(true);
    expect(host.querySelector("#files-panel-basht bdi")?.textContent).toBe("عقد الإيجار.pdf");
    const meter = host.querySelector('#files-panel-basht [role=progressbar]')!;
    expect(meter.getAttribute("aria-valuenow")).toBe("75");
    expect(host.textContent).toContain("تجاوزت مكتبة باشت 70%");
    expect(host.querySelector('button[aria-label="حذف عقد الإيجار.pdf من باشت"]')).not.toBeNull();
    search.params = new URLSearchParams("tab=basht");
    const direct = mount(createElement(FilesScreen));
    expect(direct.querySelector('[role=tab][aria-selected="true"]')?.textContent).toBe("مع باشت");
  });
  it("Codex P2, rendered: a «تحميل المزيد» still on its way when the filter changes never lands on the new list; the chosen sort is sent to the server", async () => {
    const row = (id: string, name: string) => ({ id, name, kind: "pdf", size: 100, direction: "in", thread: null, createdAt: 1_700_000_000_000, available: true });
    const A = row("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "الصفحة الأولى.pdf"), B = row("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "نتيجة فلتر PDF.pdf"), C = row("cccccccc-cccc-4ccc-8ccc-cccccccccccc", "من الاستعلام القديم.pdf");
    const bodies: Record<string, unknown>[] = [];
    let releaseOld!: () => void;
    const oldPage = new Promise<void>((r) => { releaseOld = r; });
    vi.stubGlobal("fetch", vi.fn(async (_u: string, init?: RequestInit) => {
      const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      bodies.push(b);
      const ok = (o: unknown) => new Response(JSON.stringify(o), { status: 200 });
      if (b.before) { await oldPage; return ok({ items: [C], next: "c2" }); }   // the old filter's next page: held, and it IGNORES the abort signal
      if (b.kind === "pdf") return ok({ items: [B], next: null });
      return ok({ items: [A], next: "c1" });
    }));
    assist.status = { server: "online", bashtChat: true };
    cap.value = { on: true, office: true, usage: { count: 1, bytes: 1000 }, limits: null };
    search.params = new URLSearchParams("tab=basht");
    const host = mount(createElement(FilesScreen));
    await tick(400);
    const panel = () => host.querySelector("#files-panel-basht")!;
    expect([...panel().querySelectorAll("bdi")].map((x) => x.textContent)).toEqual(["الصفحة الأولى.pdf"]);
    const more = [...panel().querySelectorAll<HTMLButtonElement>("button")].find((x) => x.textContent === "تحميل المزيد")!;
    act(() => { more.click(); });
    await tick(20);
    expect(bodies.at(-1)).toMatchObject({ before: "c1" });            // the next page is on its way ...
    const pdf = [...panel().querySelectorAll<HTMLButtonElement>(".chips button")].find((x) => x.textContent === "PDF")!;
    act(() => { pdf.click(); });                                       // ... when the owner changes the filter
    await tick(400);
    expect([...panel().querySelectorAll("bdi")].map((x) => x.textContent)).toEqual(["نتيجة فلتر PDF.pdf"]);
    releaseOld();                                                      // now the OLD page arrives
    await tick(100);
    expect([...panel().querySelectorAll("bdi")].map((x) => x.textContent)).toEqual(["نتيجة فلتر PDF.pdf"]);   // not appended
    expect([...panel().querySelectorAll("button")].some((x) => x.textContent === "تحميل المزيد")).toBe(false);  // and the old cursor did not come back
    // the sort is the server's: choosing «الأقدم» asks the API (the whole library), not a re-sort of the loaded page
    const sel = panel().querySelector<HTMLSelectElement>("select.select")!;
    act(() => { sel.value = "old"; sel.dispatchEvent(new Event("change", { bubbles: true })); });
    await tick(400);
    expect(bodies.at(-1)).toMatchObject({ sort: "old" });
  });
  it("Codex P2, rendered: a chip whose send is in flight cannot be removed (the button is disabled, a click does nothing), and it is enabled again when the send is refused", async () => {
    const xhrs: MiniXhr[] = [];
    const deleted: string[] = [];
    const q = createUploadQueue({
      xhr: () => { const x = new MiniXhr(); xhrs.push(x); return x; },
      digest: async () => "a".repeat(64), head: async (b, n) => new Uint8Array(await b.slice(0, n).arrayBuffer()), online: () => true, hidden: () => false,
      uuid: () => crypto.randomUUID(), discard: (id) => deleted.push(id),
    });
    const host = mount(createElement(ComposerFiles, { queue: q, maxFiles: 3 }));
    await act(async () => { await q.add([new File(["%PDF-1.7\n" + "x".repeat(4000)], "في الطريق.pdf")], { office: true }); });
    await tick();
    act(() => { xhrs[0].upload.onload?.(); });
    act(() => xhrs[0].fire(201, { file: { id: FID, name: "في الطريق.pdf", kind: "pdf", size: 4009 }, extract: { kind: "pdf", truncated: false, warnings: [] } }));
    const remove = () => host.querySelector<HTMLButtonElement>('button[aria-label="إزالة في الطريق.pdf"]')!;
    expect(remove().disabled).toBe(false);
    act(() => { q.lock([FID]); });                       // the send is in flight
    expect(remove().disabled).toBe(true);
    act(() => { remove().click(); });
    expect(host.querySelector(".fchip")).not.toBeNull();  // still there
    expect(deleted).toEqual([]);                          // and NOTHING was deleted on the server
    act(() => { q.unlock([FID]); });                      // the send was refused
    expect(remove().disabled).toBe(false);
  });
  it("Codex P2, rendered: searching «الفاتورة» keeps the row the server matched by its expanded query (فاتورة.pdf) — it is not filtered away locally", async () => {
    const hit = { id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", name: "فاتورة.pdf", kind: "pdf", size: 100, direction: "in", thread: null, createdAt: 1_700_000_000_000, available: true };
    const asked: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (_u: string, init?: RequestInit) => {
      const b = JSON.parse(String(init?.body ?? "{}")) as { q?: string };
      asked.push(b.q ?? null);
      return new Response(JSON.stringify({ items: [hit], next: null }), { status: 200 });   // the server's Arabic expansion matches «الفاتورة» to «فاتورة.pdf»
    }));
    assist.status = { server: "online", bashtChat: true };
    cap.value = { on: true, office: true, usage: { count: 1, bytes: 1000 }, limits: null };
    search.params = new URLSearchParams("tab=basht");
    const host = mount(createElement(FilesScreen));
    await tick(400);
    const input = host.querySelector<HTMLInputElement>('#files-panel-basht input[type=search]')!;
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    act(() => { set.call(input, "الفاتورة"); input.dispatchEvent(new Event("input", { bubbles: true })); });
    await tick(500);                                                   // past the typing pause: the server answered for THIS query
    expect(asked).toContain("الفاتورة");
    expect([...host.querySelectorAll("#files-panel-basht bdi")].map((x) => x.textContent)).toEqual(["فاتورة.pdf"]);
  });
  it("the upload chips: progress bar, «يقرأ باشت الملف…», ready with the extractor's warnings BEFORE the send, «أكمل الرفع» when paused", async () => {
    const xhrs: MiniXhr[] = [];
    let hidden = false;
    const q = createUploadQueue({
      xhr: () => { const x = new MiniXhr(); xhrs.push(x); return x; },
      digest: async () => "a".repeat(64), head: async (b, n) => new Uint8Array(await b.slice(0, n).arrayBuffer()), online: () => true, hidden: () => hidden,
      uuid: () => crypto.randomUUID(),
    });
    const host = mount(createElement(ComposerFiles, { queue: q, maxFiles: 3 }));
    await act(async () => { await q.add([new File(["%PDF-1.7\n" + "x".repeat(4000)], "كشف حساب.pdf")], { office: true }); });
    await tick();
    act(() => { xhrs[0].upload.onprogress?.({ loaded: 2000, total: 4009 }); });
    await tick(150);
    const bar = host.querySelector("[role=progressbar]")!;
    expect(bar.getAttribute("aria-valuenow")).toBe("50");
    expect(host.textContent).toContain("50%");
    act(() => { xhrs[0].upload.onload?.(); });
    expect(host.textContent).toContain("يقرأ باشت الملف…");
    act(() => xhrs[0].fire(201, { file: { id: FID, name: "كشف حساب.pdf", kind: "pdf", size: 4009 }, extract: { kind: "pdf", truncated: true, warnings: ["ocr_used", "pages_truncated"], pages: 30, pagesRead: 20 } }));
    expect(host.querySelector(".fchip")?.getAttribute("data-phase")).toBe("ready");
    expect(host.textContent).toContain("جاهز · مع ملاحظات");
    expect([...host.querySelectorAll(".file-notes li")].map((li) => li.textContent)).toEqual(["ممسوح ضوئيًا: قراءة جزئية بـOCR، تحقق من المبالغ.", "قرأ باشت 20 من 30 صفحة فقط."]);
    expect(host.querySelector("[role=status]")?.textContent).toBe("اكتمل رفع كشف حساب.pdf، مع ملاحظات");
    expect(host.querySelector('button[aria-label="إزالة كشف حساب.pdf"]')).not.toBeNull();
    // a second one, cut by the background
    await act(async () => { await q.add([new File(["a,b\n1,2"], "data.csv")], { office: true }); });
    await tick();
    hidden = true;
    act(() => { xhrs[1].onerror?.(); });
    const paused = [...host.querySelectorAll(".fchip")].find((c) => c.getAttribute("data-phase") === "paused")!;
    expect(paused.textContent).toContain("أكمل الرفع");
    expect(paused.querySelector('button[aria-label="إزالة data.csv"]')).not.toBeNull();
    hidden = false;
    act(() => { paused.querySelector<HTMLButtonElement>(".fchip-act")!.click(); });
    await tick();
    expect(xhrs).toHaveLength(3);
  });
  it("a message's document: original name, kind and size, the extractor's notes AFTER the send, preview/download/save; unavailable has no actions", async () => {
    const host = mount(createElement(MessageFile, { id: FID, name: "تقرير الربع.pdf", kind: "pdf", size: 2_200_000, extract: { kind: "pdf", truncated: true, warnings: ["text_truncated"], chars: 90000, charsRead: 60000 } }));
    expect(host.querySelector("[role=group]")?.getAttribute("aria-label")).toBe("ملف تقرير الربع.pdf، PDF");
    expect(host.textContent).toContain("2.1 م.ب");
    expect(host.textContent).toContain("قُصَّ النص عند 60,000 حرف من 90,000");
    expect([...host.querySelectorAll("button")].map((b) => b.getAttribute("aria-label"))).toEqual(["معاينة تقرير الربع.pdf", "تنزيل تقرير الربع.pdf", "حفظ تقرير الربع.pdf في ملفاتي"]);
    const gone = mount(createElement(MessageFile, { id: FID, name: "x.docx", kind: "docx", available: false }));
    expect(gone.querySelectorAll("button")).toHaveLength(0);
    expect(gone.textContent).toContain("غير متاح");
    // in a history row (the API's fileId/extract): MessageMedia uses this chip
    const row = mount(createElement(MessageMedia, { sessionKey: "thread:x", messageId: "row000001", media: [{ kind: "file", name: "عقد.csv", mime: "text/csv", size: 10, fileId: FID, extract: null, ref: "a".repeat(32) }] }));
    expect(row.querySelector(".media-chip")?.textContent).toBe("عقد.csv"); // (its chip is a lazy chunk: a plain chip until it is in)
    await tick(50); await tick(50);
    expect(row.querySelector(".msg-file bdi")?.textContent).toBe("عقد.csv");
    expect(row.querySelector('button[aria-label="معاينة عقد.csv"]')).not.toBeNull();
  });
  it("global search: «ملفات» only with onOpenFile; file hits by name open the library; without it the body has no `types`", async () => {
    const bodies: GlobalSearchBody[] = [];
    const client = { searchAll: async (b: GlobalSearchBody): Promise<GlobalSearchResult> => { bodies.push(b); return { results: [], truncated: false, indexing: false,
      ...(b.types ? { files: [{ type: "file" as const, fileId: FID, name: "عقد الإيجار.pdf", kind: "pdf" as const, tid: null, at: Date.now() - 60_000 }] } : {}) }; } };
    const opened: string[] = [];
    const host = mount(createElement(GlobalSearch, { onOpen: () => {}, client, onOpenFile: (h) => opened.push(h.name) }));
    const input = host.querySelector<HTMLInputElement>("input")!;
    expect([...host.querySelectorAll('[aria-label="نوع النتائج"] button')].map((b) => b.textContent)).toEqual(["الكل", "رسائل", "ملفات"]);
    act(() => { const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!; set.call(input, "عقد"); input.dispatchEvent(new Event("input", { bubbles: true })); });
    await tick(450);
    expect(bodies.at(-1)).toMatchObject({ q: "عقد", types: ["messages", "files"] });
    const hit = host.querySelector<HTMLButtonElement>('[data-type="file"]')!;
    expect(hit.textContent).toContain("عقد الإيجار.pdf");
    expect(hit.querySelector("mark")?.textContent).toBe("عقد");
    act(() => hit.click());
    expect(opened).toEqual(["عقد الإيجار.pdf"]);
    act(() => [...host.querySelectorAll<HTMLButtonElement>('[aria-label="نوع النتائج"] button')][1].click());
    await tick(350);
    expect(bodies.at(-1)!.types).toBeUndefined(); // «رسائل» = the search exactly as before
    const plain = mount(createElement(GlobalSearch, { onOpen: () => {}, client }));
    expect(plain.querySelector('[aria-label="نوع النتائج"]')).toBeNull();
  });
});
