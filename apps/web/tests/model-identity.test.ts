/**
 * Model identity (B04 follow-up): the chat header claimed «نُفّذ بنموذج آخر: claude-sonnet-5-5 بدلًا من Sonnet 5.5» on a reply that the
 * selected model itself wrote. OpenClaw 2026.11.10 runs Anthropic models through its Claude CLI backend and records the reply with the
 * RUNTIME as its provider: `{ provider: "claude-cli", model: "claude-sonnet-5-5" }` (cli-runner persistCliAssistantTranscript →
 * `buildAssistantMessage({ model: { api: "cli", provider: <cliExecutionProvider>, id: <modelId> } })`; imported Claude CLI history rows
 * likewise carry `provider: "claude-cli"`). The session and the catalog keep the canonical `anthropic/claude-sonnet-5-5`. The engine itself
 * calls the two equivalent (model-runtime-aliases: areRuntimeModelRefsEquivalent → canonicalizeRuntimeAliasProvider; the backend is
 * declared `{ id: "claude-cli", modelProvider: "anthropic" }`, and `{ id: "google-gemini-cli", modelProvider: "google" }`).
 */
import { describe, expect, it } from "vitest";
import type { BashtModel, BashtModelState } from "@/lib/basht-client";
import { headerModel, modelName, replyModelName } from "@/lib/basht-model";
import { modelStateOf } from "@/lib/basht-threads";

const row = (over: Partial<BashtModel>): BashtModel => ({ id: "x/y", name: "Y", provider: "x", provider_name: null, available: true, unavailable_reason: null,
  unavailable_until: null, context_window: null, reasoning: false, thinking_levels: [], thinking_default: null, fast_mode: false, tools: null, input: ["text"],
  recommended: false, selectable: true, ...over });
const models = [
  row({ id: "anthropic/claude-sonnet-5-5", name: "Sonnet 5.5", provider: "anthropic" }),
  row({ id: "anthropic/claude-opus-5-5", name: "Opus 5.5", provider: "anthropic", fast_mode: true }),
  row({ id: "anthropic/claude-sonnet-4-5", name: "Sonnet 4.5", provider: "anthropic" }),
  row({ id: "openai/gpt-x", name: "GPT X", provider: "openai" }),
  row({ id: "google/gemini-3-pro", name: "Gemini 3 Pro", provider: "google" }),
];
const st = (over: Partial<BashtModelState> = {}): BashtModelState => ({
  model: { id: "anthropic/claude-sonnet-5-5", provider: "anthropic", source: "default" },
  thinking: { level: null, default: "medium", effective: "medium", levels: [] }, fast: { supported: false, enabled: false },
  usage: { input_tokens: null, output_tokens: null, context_tokens: null, context_window: null }, last_reply: null, fallback: null, last_run: null, ...over });
const reply = (provider: string | null, model: string) => ({ last_reply: { provider, model, at: 1 } });

describe("the same model reached through a runtime alias or a bare id is not «another model»", () => {
  it("production case: claude-cli/claude-sonnet-5-5 executed, anthropic/claude-sonnet-5-5 selected → no warning, named Sonnet 5.5", () => {
    expect(headerModel(st(reply("claude-cli", "claude-sonnet-5-5")), models)).toEqual({ selected: "Sonnet 5.5", executed: "Sonnet 5.5", differs: false, reason: "" });
    // the same row arriving as the newest history row (__openclaw meta), before the model state reloads
    expect(headerModel(st(), models, { provider: "claude-cli", model: "claude-sonnet-5-5", at: 5 })).toEqual({ selected: "Sonnet 5.5", executed: "Sonnet 5.5", differs: false, reason: "" });
    // the full ref in one field
    expect(headerModel(st(reply(null, "claude-cli/claude-sonnet-5-5")), models).differs).toBe(false);
  });
  it("a bare claude-sonnet-5-5 (no provider) is the selected anthropic/claude-sonnet-5-5", () => {
    expect(headerModel(st(reply(null, "claude-sonnet-5-5")), models)).toEqual({ selected: "Sonnet 5.5", executed: "Sonnet 5.5", differs: false, reason: "" });
  });
  it("the per-message chip names the runtime-recorded reply after the catalog", () => {
    expect(replyModelName("claude-cli", "claude-sonnet-5-5", models)).toBe("Sonnet 5.5");
    expect(replyModelName(null, "claude-cli/claude-sonnet-5-5", models)).toBe("Sonnet 5.5");
    expect(modelName("claude-cli/claude-opus-5-5", models)).toBe("Opus 5.5");
    expect(replyModelName("claude-cli", "claude-opus-5-5-fast", models)).toBe("Opus 5.5 · سريع"); // the fast variant through the runtime, too
    expect(replyModelName("google-gemini-cli", "gemini-3-pro", models)).toBe("Gemini 3 Pro"); // the package's other CLI backend
  });
  it("a dated snapshot of the selected model is the same model (CLI-imported rows carry the API's dated id)", () => {
    expect(headerModel(st(reply("claude-cli", "claude-sonnet-5-5-20261001")), models)).toMatchObject({ executed: "Sonnet 5.5", differs: false });
    expect(headerModel(st(reply("anthropic", "claude-sonnet-5-5@20261001")), models)).toMatchObject({ executed: "Sonnet 5.5", differs: false });
  });
  it("no catalog at all: still the same model, and the raw id is shown only because nothing knows a name", () => {
    expect(headerModel(st(reply("claude-cli", "claude-sonnet-5-5")), [])).toEqual({ selected: "claude-sonnet-5-5", executed: "claude-sonnet-5-5", differs: false, reason: "" });
  });
  it("the gateway's google-gemini-cli backend is google's model; case never makes two models", () => {
    const g = st({ model: { id: "google/gemini-3-pro", provider: "google", source: "override" }, ...reply("google-gemini-cli", "gemini-3-pro") });
    expect(headerModel(g, models).differs).toBe(false);
    expect(headerModel(st(reply("Claude-CLI", "claude-sonnet-5-5")), models).differs).toBe(false);
  });
});

describe("a real switch to a different model still warns", () => {
  it("Opus executed, Sonnet selected (also through the CLI runtime)", () => {
    expect(headerModel(st(reply("anthropic", "claude-opus-5-5")), models)).toMatchObject({ selected: "Sonnet 5.5", executed: "Opus 5.5", differs: true });
    expect(headerModel(st(reply("claude-cli", "claude-opus-5-5")), models)).toMatchObject({ executed: "Opus 5.5", differs: true });
    expect(headerModel(st(reply(null, "claude-opus-5-5")), models).differs).toBe(true);
  });
  it("another version of the same family (5.5 vs 4.5), with or without a date", () => {
    expect(headerModel(st(reply("claude-cli", "claude-sonnet-4-5")), models)).toMatchObject({ executed: "Sonnet 4.5", differs: true });
    expect(headerModel(st(reply("anthropic", "claude-sonnet-4-5-20250929")), models)).toMatchObject({ executed: "Sonnet 4.5", differs: true });
    expect(headerModel(st(reply("anthropic", "claude-sonnet-5")), models).differs).toBe(true);
  });
  it("openai vs azure (two providers serving one model id) stay different; a runtime alias is not a wildcard", () => {
    const o = st({ model: { id: "openai/gpt-x", provider: "openai", source: "override" }, ...reply("azure", "gpt-x") });
    expect(headerModel(o, models).differs).toBe(true);
    expect(headerModel(st(reply("google-gemini-cli", "claude-sonnet-5-5")), models).differs).toBe(true); // google's CLI is not anthropic
    expect(headerModel(st(reply("openrouter", "claude-sonnet-5-5")), models).differs).toBe(true);
  });
  it("an engine fallback keeps its reason (fallback.to, or a different model in last_reply)", () => {
    const fb = st({ model: { id: "anthropic/claude-opus-5-5", provider: "anthropic", source: "fallback" },
      fallback: { from: "anthropic/claude-sonnet-5-5", to: "anthropic/claude-opus-5-5", reason: "overloaded" }, ...reply("claude-cli", "claude-opus-5-5") });
    expect(headerModel(fb, models)).toEqual({ selected: "Sonnet 5.5", executed: "Opus 5.5", differs: true, reason: "المزوّد مزدحم" });
    // fallback.to alone (no last_reply yet)
    expect(headerModel({ ...fb, last_reply: null }, models)).toEqual({ selected: "Sonnet 5.5", executed: "Opus 5.5", differs: true, reason: "المزوّد مزدحم" });
    // a different model in last_reply with its own fallback record
    expect(headerModel(st({ last_reply: { provider: "openai", model: "gpt-x", at: 1, fallback: { from: "anthropic/claude-sonnet-5-5", to: "openai/gpt-x", reason: "rate_limit" } } }), models))
      .toEqual({ selected: "Sonnet 5.5", executed: "GPT X", differs: true, reason: "تجاوز حدّ الاستخدام" });
  });
});

describe("per-conversation settings (B4 /threads/:tid/model) behave the same", () => {
  const thread = (id: string, source = "default") => modelStateOf({ started: true, model: { id, source } });
  it("the thread's model state with the CLI-recorded newest reply: no warning, catalog names", () => {
    expect(headerModel(thread("anthropic/claude-sonnet-5-5"), models, { provider: "claude-cli", model: "claude-sonnet-5-5", at: 3 }))
      .toEqual({ selected: "Sonnet 5.5", executed: "Sonnet 5.5", differs: false, reason: "" });
  });
  it("a different model in the thread still warns", () => {
    expect(headerModel(thread("anthropic/claude-sonnet-5-5", "override"), models, { provider: "claude-cli", model: "claude-opus-5-5", at: 3 }))
      .toMatchObject({ executed: "Opus 5.5", differs: true });
  });
});
