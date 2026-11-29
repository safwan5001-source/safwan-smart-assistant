/**
 * B5 (P2-B5-5) the model chip and the model sheet, from the engine's data only. Mutants killed here (plan §8): the chip reading the
 * legacy hook without the conversation's key; the fallback state dropped; a change applied to the wrong conversation.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { chipModel, fastSupported, headerModel, type HeaderModel } from "@/lib/basht-model";
import type { BashtModel, BashtModelState } from "@/lib/basht-client";
import ModelChip from "@/features/chat/model-chip";
import ModelPanel, { FOLD_AFTER } from "@/features/chat/model-panel";

const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");
const row = (id: string, name: string, over: Partial<BashtModel> = {}): BashtModel => ({ id, name, provider: id.split("/")[0], provider_name: id.split("/")[0], available: true, unavailable_reason: null,
  unavailable_until: null, context_window: 200000, reasoning: true, thinking_levels: ["low", "high"], thinking_default: "high", fast_mode: false, tools: true, input: ["text"], recommended: false, selectable: true, ...over });
const MODELS = [row("anthropic/claude-opus-4-5", "Claude Opus 4.5", { recommended: true, fast_mode: true }), row("anthropic/claude-sonnet-4-5", "Claude Sonnet 4.5")];
const state = (over: Partial<BashtModelState> = {}): BashtModelState => ({
  model: { id: "anthropic/claude-opus-4-5", provider: null, source: "default" }, thinking: { level: null, default: "high", effective: "high", levels: ["low", "high"] },
  fast: { supported: null, enabled: null }, usage: { input_tokens: null, output_tokens: null, context_tokens: null, context_window: null }, last_reply: null, fallback: null, last_run: null, ...over });
const noHead: HeaderModel = { selected: "", executed: "", differs: false, reason: "" };

describe("chipModel: what the engine says, nothing invented", () => {
  it("no model control on the engine: no chip", () => {
    expect(chipModel(state(), MODELS, noHead, { supported: false })).toBeNull();
  });
  it("reading: «…», disabled", () => {
    expect(chipModel(null, MODELS, null, { supported: null })).toMatchObject({ label: "…", loading: true, disabled: true, tone: "neutral" });
  });
  it("a new conversation on BASHT's default (no model yet): «افتراضي باشت»", () => {
    const c = chipModel(state({ model: { id: null, provider: null, source: "default" } }), MODELS, noHead, { supported: true })!;
    expect(c.label).toBe("افتراضي باشت");
    expect(c.tone).toBe("neutral");
  });
  it("the default model: its catalog name and level, neutral; pinned for this conversation: accent", () => {
    expect(chipModel(state(), MODELS, noHead, { supported: true })).toMatchObject({ label: "Claude Opus 4.5 · عالٍ", tone: "neutral" });
    const pinned = chipModel(state({ model: { id: "anthropic/claude-sonnet-4-5", provider: null, source: "override" } }), MODELS, noHead, { supported: true })!;
    expect(pinned).toMatchObject({ label: "Claude Sonnet 4.5 · عالٍ", tone: "accent" });
    expect(pinned.aria).toContain("مثبّت لهذه المحادثة");
  });
  it("the last reply ran on another model: «↪ that model», warning, said in full in the accessible name", () => {
    const s = state();
    const head = headerModel(s, MODELS, { provider: "anthropic", model: "claude-sonnet-4-5", at: 5, fallback: { reason: "rate_limit" } });
    expect(head.differs).toBe(true);
    const c = chipModel(s, MODELS, head, { supported: true })!;
    expect(c.tone).toBe("warn");
    expect(c.label).toBe("↪ Claude Sonnet 4.5");
    expect(c.aria).toContain("نُفّذ آخر رد بنموذج احتياطي Claude Sonnet 4.5 بدلًا من Claude Opus 4.5");
    expect(c.aria).toContain(c.label); // the visible label is part of the name (2.5.3)
  });
  it("a reply that ran before the owner changed the model is no fallback: the chip shows the selection, the name says who wrote it", () => {
    const s = state({ model: { id: "anthropic/claude-sonnet-4-5", provider: null, source: "override" } });
    const head = headerModel(s, MODELS, { provider: "anthropic", model: "claude-opus-4-5", at: 5 });
    const c = chipModel(s, MODELS, head, { supported: true, fellBack: false })!;
    expect(c).toMatchObject({ tone: "accent", label: "Claude Sonnet 4.5 · عالٍ" });
    expect(c.aria).toContain("آخر رد كتبه Claude Opus 4.5");
  });
  it("fast: only where the engine's catalog says the model supports it", () => {
    expect(fastSupported(state(), MODELS)).toBe(true);
    expect(fastSupported(state({ model: { id: "anthropic/claude-sonnet-4-5", provider: null, source: "override" } }), MODELS)).toBe(false);
    expect(chipModel(state({ fast: { supported: null, enabled: true } }), MODELS, noHead, { supported: true })!.label).toBe("Claude Opus 4.5 · عالٍ · سريع");
    expect(chipModel(state({ model: { id: "anthropic/claude-sonnet-4-5", provider: null, source: "override" }, fast: { supported: null, enabled: true } }), MODELS, noHead, { supported: true })!.label).not.toContain("سريع");
  });
  it("offline: the last known value, disabled", () => {
    expect(chipModel(state(), MODELS, noHead, { supported: true, offline: true })).toMatchObject({ disabled: true, label: "Claude Opus 4.5 · عالٍ" });
  });
});

describe("the chip and the sheet, rendered", () => {
  it("the chip is a dialog button whose name contains its text; a Latin name is LTR", () => {
    const c = chipModel(state(), MODELS, noHead, { supported: true })!;
    const h = renderToStaticMarkup(createElement(ModelChip, { chip: c, onOpen: () => {} }));
    expect(h).toContain('aria-haspopup="dialog"');
    expect(h).toContain(`aria-label="${c.aria}"`);
    expect(h).toContain('<span class="model-chip-text" dir="ltr" lang="en">Claude Opus 4.5 · عالٍ</span>'); // a Latin name sets the line LTR: the cut falls on its end
    const def = renderToStaticMarkup(createElement(ModelChip, { chip: chipModel(state({ model: { id: null, provider: null, source: "default" } }), MODELS, noHead, { supported: true })!, onOpen: () => {} }));
    expect(def).toContain('<span class="model-chip-text">افتراضي باشت</span>');
  });
  it("the sheet says «this conversation only» for an independent conversation", () => {
    const h = renderToStaticMarkup(createElement(ModelPanel, { models: MODELS, state: state(), busy: false, error: "", onApply: () => {}, conversation: "خطة الأسبوع" }));
    expect(h).toContain("التغيير يخص هذه المحادثة فقط");
    expect(h).toContain('role="radiogroup"');
    expect(h).toContain("مستوى التفكير");
    expect(h).toContain("السرعة"); // the catalog says this model has fast mode
    const legacy = renderToStaticMarkup(createElement(ModelPanel, { models: MODELS, state: state(), busy: false, error: "", onApply: () => {} }));
    expect(legacy).toContain("التغيير يخص محادثة التطبيق فقط");
  });
  it("while a reply runs: «يُطبَّق التغيير من رسالتك التالية»", () => {
    expect(renderToStaticMarkup(createElement(ModelPanel, { models: MODELS, state: state(), busy: false, error: "", onApply: () => {}, replying: true }))).toContain("يُطبَّق التغيير من رسالتك التالية");
  });
  it("more than 6 models that are not recommended fold under «المزيد من النماذج (N)»", () => {
    const many = [...MODELS, ...Array.from({ length: FOLD_AFTER + 2 }, (_, i) => row(`p/m${i}`, `M${i}`))];
    const h = renderToStaticMarkup(createElement(ModelPanel, { models: many, state: state(), busy: false, error: "", onApply: () => {} }));
    expect(h).toContain(`المزيد من النماذج (${FOLD_AFTER + 3})`);
    expect(h).not.toContain(">M0<");
  });
  it("an unavailable model shows why (the engine's reason), disabled", () => {
    const h = renderToStaticMarkup(createElement(ModelPanel, { models: [...MODELS, row("openai/gpt-5", "GPT-5", { available: false, unavailable_reason: "rate_limit" })], state: state(), busy: false, error: "", onApply: () => {} }));
    expect(h).toContain("غير متاح: تجاوز حدّ الاستخدام");
  });
});

describe("per conversation: the screen reads and applies through the conversation's key", () => {
  it("useBashtModel gets the open conversation's tid; the chip is built from it (no keyless legacy read with threads on)", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/const model = useBashtModel\(bashtOn && basht\.gate === "open", !!basht\.live, threadsOn \? tid : undefined\);/);
    expect(chat).toMatch(/chipModel\(model\.state, model\.models, head, \{ supported: model\.supported, offline: !engineUp,\s*fellBack: !!\(lastReplyRow\?\.fallback\?\.to \|\| model\.state\?\.fallback\?\.to \|\| model\.state\?\.model\.source === "fallback"\) \}\)/);
    expect(chat).toMatch(/onApply=\{\(c\) => \{ void model\.apply\(c\)/);
    const hook = src("features/chat/use-basht-model.ts");
    expect(hook).toMatch(/if \(tid\) \{\s*if \(c\.kind === "model"\) await threadsClient\.setModel\(tid, c\.value\);/);
  });
  it("no model names are written in the app: everything shown comes from the engine", () => {
    for (const f of ["features/chat/model-chip.tsx", "features/chat/model-panel.tsx", "features/chat/chat-screen.tsx", "features/chat/chat-header.tsx", "features/chat/composer.tsx"]) {
      expect(src(f)).not.toMatch(/claude-(opus|sonnet|haiku)|gpt-\d|gemini-\d|\bOpus \d|\bSonnet \d/i);
    }
    const lib = src("lib/basht-model.ts");
    expect(lib.slice(lib.indexOf("export function chipModel"))).not.toMatch(/claude|gpt|gemini|opus|sonnet/i);
  });
});
