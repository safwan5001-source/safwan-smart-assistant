// @vitest-environment happy-dom
/**
 * B5 (P2-B5-4) the «+» sheet and the bottom sheet. Mutants killed here (plan §8): a quick command that sends; `click()` after an await
 * (outside the tap: iOS refuses the chooser); the focus not given back.
 */
import { act, createElement, createRef } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
import PlusSheet, { QUICK_FILLS } from "@/features/chat/plus-sheet";
import BottomSheet, { DRAG_CLOSE_PX } from "@/components/bottom-sheet";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");
const refs = () => ({ photos: createRef<HTMLInputElement>(), camera: createRef<HTMLInputElement>(), file: createRef<HTMLInputElement>() });
const html = (over = {}) => renderToStaticMarkup(createElement(PlusSheet, { open: true, onClose: () => {}, ...refs(), photoCount: 0, modelReadsImages: true, onFill: () => {}, ...over }));

describe("the «+» sheet offers what is allowed today", () => {
  it("photos (up to 8), the camera, and a file kept on this device only (D-B5-4)", () => {
    const h = html();
    expect(h).toContain("الصور"); expect(h).toContain("حتى 8 صور");
    expect(h).toContain("الكاميرا"); expect(h).toContain("التقط صورة");
    expect(h).toContain("ملف"); expect(h).toContain("يُحفظ على جهازك فقط");
    expect(h).toContain("تُرسل مع رسالتك التالية في هذه المحادثة");
  });
  it("8 photos waiting: the photo and camera tiles are off and say why", () => {
    const h = html({ photoCount: 8 });
    expect(h).toContain("بلغت 8 صور");
    expect((h.match(/<button type="button" class="plus-tile" disabled=""/g) ?? []).length).toBe(2);
  });
  it("a model that does not read images: a note (the confirmation at send time stays)", () => {
    expect(html({ modelReadsImages: false })).toContain("لا يقرأ الصور");
    expect(html({ modelReadsImages: true })).not.toContain("لا يقرأ الصور");
  });
  it("«اطّلع» rows are links to read-only places, not switches", () => {
    const h = html();
    expect(h).toMatch(/<a class="sheet-row" href="\/memory">/);
    expect(h).toMatch(/<a class="sheet-row" href="\/integrations">/);
    expect(h).not.toMatch(/role="switch"|aria-pressed|type="checkbox"/);
  });
  it("no make-believe controls: no execution mode, skills or search toggles (they need the capability matrix, batch 10)", () => {
    expect(html()).not.toMatch(/وضع التنفيذ|المهارات/);
  });
});

describe("tiles and quick commands, rendered", () => {
  it("a tile opens its picker synchronously inside the tap, then the sheet closes; a quick command only fills", async () => {
    const r = refs();
    const onClose = vi.fn(), onFill = vi.fn();
    const host = document.createElement("div"); document.body.append(host);
    const root = createRoot(host);
    const inputs = ["photos", "camera", "file"].map(() => document.createElement("input"));
    (r.photos as { current: HTMLInputElement }).current = inputs[0];
    (r.camera as { current: HTMLInputElement }).current = inputs[1];
    (r.file as { current: HTMLInputElement }).current = inputs[2];
    const clicks = inputs.map((i) => vi.spyOn(i, "click").mockImplementation(() => {}));
    HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.setAttribute("open", ""); };
    await act(async () => { root.render(createElement(PlusSheet, { open: true, onClose, ...r, photoCount: 0, modelReadsImages: true, onFill })); });
    const tile = (name: string) => [...host.querySelectorAll<HTMLButtonElement>(".plus-tile")].find((b) => b.textContent?.includes(name))!;
    tile("الصور").click();
    expect(clicks[0]).toHaveBeenCalledTimes(1); // in the same task as the tap: no await before click()
    expect(onClose).toHaveBeenCalledTimes(1);
    tile("الكاميرا").click(); expect(clicks[1]).toHaveBeenCalledTimes(1);
    tile("ملف").click(); expect(clicks[2]).toHaveBeenCalledTimes(1);
    const quick = [...host.querySelectorAll<HTMLButtonElement>(".sheet-row")].find((b) => b.textContent?.includes("/مهمة"))!;
    quick.click();
    expect(onFill).toHaveBeenCalledWith(QUICK_FILLS[0].text);
    await act(async () => { root.unmount(); });
    host.remove();
  });
  it("the pick handler has no await (iOS opens a chooser only from inside the gesture)", () => {
    expect(src("features/chat/plus-sheet.tsx")).toMatch(/const pick = \(ref: RefObject<HTMLInputElement \| null>\) => \(\) => \{ ref\.current\?\.click\(\); onClose\(\); \};/);
  });
  it("the screen: a quick fill never sends; the camera input asks for the camera; the old file input stays (B4 tests use it)", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/onFill=\{\(t\) => \{ fillDraft\(t\); requestAnimationFrame\(\(\) => input\.current\?\.focus\(\)\); \}\}/);
    expect(chat).toMatch(/<input ref=\{cameraPicker\} type="file" accept="image\/\*" capture="environment" hidden/);
    expect(chat).toMatch(/<input ref=\{photoPicker\} type="file" accept="image\/\*" multiple hidden/);
    expect(chat).toContain('aria-label="إضافة مرفقات من الجهاز"');
  });
});

describe("the bottom sheet", () => {
  it("a grip, a title, a close button; closing by drag needs a real pull", () => {
    const h = renderToStaticMarkup(createElement(BottomSheet, { open: true, onClose: () => {}, label: "ورقة", title: "عنوان", subtitle: "سطر", children: "محتوى" }));
    expect(h).toContain('class="bottom-dialog"');
    expect(h).toContain('class="bsheet-grip" aria-hidden="true"');
    expect(h).toContain('aria-label="إغلاق"');
    expect(DRAG_CLOSE_PX).toBeGreaterThanOrEqual(60);
  });
  it("Modal gives the focus back to what opened it (the «+» button, the chip)", () => {
    expect(src("components/modal.tsx")).toMatch(/const previous = document\.activeElement as HTMLElement \| null;[\s\S]*previous\?\.focus\?\.\(\);/);
  });
  it("reduced motion: no slide", () => {
    expect(src("app/globals.css")).toContain("@media (prefers-reduced-motion: reduce) { dialog[open] .bsheet { animation: none; }");
  });
});
