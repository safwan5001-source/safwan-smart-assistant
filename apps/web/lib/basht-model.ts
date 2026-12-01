/**
 * Model control (M), display side: turns what the engine reports into short Arabic labels. Nothing here invents a model, a level
 * or a capability — every value shown comes from the engine (models.list / sessions.describe through the bridge).
 */
import type { BashtModel, BashtModelState } from "./basht-client";

/**
 * Every label is unique (a test pins it): two levels that read the same would let the owner pick one thinking it were the other.
 * `max` and `ultra` are two different engine levels, so they are two different words; the stored ids and the API are unchanged.
 */
export const LEVELS: Record<string, string> = {
  off: "بدون تفكير", minimal: "أدنى", low: "منخفض", medium: "متوسط", high: "عالٍ", xhigh: "عالٍ جدًا", max: "أقصى", ultra: "فائق", adaptive: "تكيّفي",
};
/** Arabic label of a thinking level id; an id we do not know is shown as the engine sent it. */
export const levelLabel = (id: string | null | undefined) => (id ? LEVELS[id] ?? id : "");

/** Display order of the levels this app knows: weakest first. An id it does not know keeps the engine's order, after the known ones. */
const LEVEL_RANK = ["off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "adaptive"];
export const orderLevels = (levels: readonly string[]): string[] => {
  const rank = (l: string) => { const i = LEVEL_RANK.indexOf(l); return i < 0 ? LEVEL_RANK.length : i; };
  return levels.map((l, i) => ({ l, i })).sort((a, b) => rank(a.l) - rank(b.l) || a.i - b.i).map((x) => x.l);
};

export type ThinkingOption = { key: string; label: string; value: string; pressed: boolean; isDefault: boolean };
/**
 * The buttons of the thinking-level control. One button per level, in display order; the engine's default is a BADGE on the level it
 * maps to (clicking it clears the owner's override), never a second button that repeats a level. Only when the default maps to none of
 * the levels offered (or is unknown) is there one extra «الافتراضي» button, which then repeats nothing.
 */
export function thinkingOptions(levels: readonly string[], level: string | null, dflt: string | null): ThinkingOption[] {
  const ordered = orderLevels(Array.from(new Set(levels)));
  const mapped = dflt !== null && ordered.includes(dflt);
  const overridden = level !== null && ordered.includes(level);
  const out: ThinkingOption[] = ordered.map((l) => {
    const isDefault = mapped && l === dflt;
    return { key: l, label: levelLabel(l), value: isDefault ? "default" : l, isDefault, pressed: overridden ? level === l : isDefault };
  });
  if (!mapped) out.push({ key: "default", label: "الافتراضي", value: "default", isDefault: true, pressed: !overridden });
  return out;
}

const REASONS: Record<string, string> = {
  server_error: "خطأ في خادم المزوّد", rate_limit: "تجاوز حدّ الاستخدام", rate_limited: "تجاوز حدّ الاستخدام", timeout: "انتهت المهلة",
  overloaded: "المزوّد مزدحم", auth: "مشكلة في مفتاح المزوّد", billing: "مشكلة في رصيد المزوّد", context_length: "تجاوز طول السياق",
  unavailable: "غير متاح", model_not_found: "النموذج غير موجود لدى المزوّد",
  "missing-auth": "لا يوجد مفتاح للمزوّد", "auth-failed": "فشل التحقق من مفتاح المزوّد", cooldown: "متوقف مؤقتًا بعد أخطاء متكررة",
  "unsupported-runtime": "غير مدعوم في بيئة التشغيل",
};
export const reasonLabel = (r: string | null | undefined) => (r ? REASONS[r] ?? r : "");

/**
 * CLI runtimes the engine runs a provider's models through, and that provider. OpenClaw records a reply that such a runtime wrote with
 * the RUNTIME as its provider (`{ provider: "claude-cli", model: "claude-sonnet-5-5" }`) while the session and the catalog keep the
 * canonical `anthropic/claude-sonnet-5-5`: the same model. Exactly the backends OpenClaw 2026.11.10 declares (`{ id, modelProvider }` of
 * extensions/anthropic and extensions/google), which the engine itself treats as equivalent refs (areRuntimeModelRefsEquivalent).
 * Nothing else is an alias: two real providers serving one model id (openai/azure, openrouter) stay two models.
 */
const RUNTIME_PROVIDER: Record<string, string> = { "claude-cli": "anthropic", "google-gemini-cli": "google" };
/**
 * One model id in a comparable form: lower-case; each provider segment through RUNTIME_PROVIDER; a dated snapshot suffix of the model
 * ("-20261001", Vertex-style "@20261001") removed — the provider's dated snapshot of the very same model, never another version or family.
 * With `fast`, the provider's fast variant ("-fast") is removed too (the same model running fast); names keep it, so a fast run is named so.
 */
function canonicalId(id: string, fast = false): string {
  const parts = id.trim().toLowerCase().split("/");
  let m = parts.pop() ?? "";
  const dateless = (x: string) => x.replace(/[-@]\d{8}$/, "");
  m = dateless(m);
  if (fast) m = dateless(m.replace(/-fast$/, ""));
  return [...parts.map((p) => RUNTIME_PROVIDER[p] ?? p), m].join("/");
}
/** A canonical id names the other one: equal, or one has more provider segments in front (a bare "x" is "p/x"; "openrouter/p/x" is "p/x"). */
const covers = (x: string, y: string) => x === y || x.endsWith("/" + y) || y.endsWith("/" + x);

/** The catalog row an id names: the exact id, else the same canonical id, else one the id names bare (first match in the engine's order). */
function catalogRow(id: string, models: BashtModel[] | null | undefined): BashtModel | undefined {
  if (!models?.length) return undefined;
  const c = canonicalId(id);
  return models.find((m) => m.id === id) ?? models.find((m) => canonicalId(m.id) === c) ?? models.find((m) => canonicalId(m.id).endsWith("/" + c));
}

/** "anthropic/claude-sonnet-4-5" (or the runtime's "claude-cli/claude-sonnet-4-5") → the catalog's display name when known, else the part after the provider. */
export function modelName(id: string | null | undefined, models: BashtModel[] | null | undefined): string {
  if (!id) return "";
  const row = catalogRow(id, models);
  if (row) return row.name;
  const i = id.indexOf("/");
  return i >= 0 ? id.slice(i + 1) : id;
}
/** The id a reply/fallback names may be bare ("echo2") or full ("mock/echo2"): resolve it against the catalog. */
export function replyModelName(provider: string | null | undefined, model: string | null | undefined, models: BashtModel[] | null | undefined) {
  if (!model) return "";
  const id = provider && !model.includes("/") ? `${provider}/${model}` : model;
  // fast mode runs the provider's fast variant (e.g. grok-3 → grok-3-fast): name it after the catalog model it belongs to
  if (id.endsWith("-fast") && !catalogRow(id, models)) {
    const base = catalogRow(id.slice(0, -5), models);
    if (base?.fast_mode) return `${base.name} · سريع`;
  }
  return modelName(id, models);
}

export const seconds = (ms: number | null | undefined) =>
  ms == null ? "" : ms < 1000 ? `${Math.max(0.1, Math.round(ms / 100) / 10)} ث` : `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} ث`;

export function tokens(n: number | null | undefined): string {
  if (n == null) return "";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n % 1_000_000 ? 1 : 0)}M`;
  if (n >= 1000) return `${Math.round(n / 1000)}K`;
  return String(n);
}

/** Capability badges of a catalog row, only from flags the engine sent. */
export function capabilities(m: BashtModel): string[] {
  const out: string[] = [];
  if (m.reasoning) out.push("تفكير"); // the catalog's own flag: levels alone do not mean the provider reasons
  if (m.fast_mode) out.push("سريع");
  if (m.input.includes("image")) out.push("صور");
  if (m.input.includes("document")) out.push("مستندات");
  if (m.tools) out.push("أدوات");
  if (m.context_window) out.push(`سياق ${tokens(m.context_window)}`);
  return out;
}

/** Models grouped by provider, in the engine's own order (recommended first within a provider). */
export function byProvider(models: BashtModel[]): { provider: string; rows: BashtModel[] }[] {
  const groups = new Map<string, BashtModel[]>();
  for (const m of models) {
    const p = m.provider_name || m.provider || "أخرى";
    groups.set(p, [...(groups.get(p) ?? []), m]);
  }
  return [...groups].map(([provider, rows]) => ({ provider, rows: [...rows].sort((a, b) => Number(b.recommended) - Number(a.recommended)) }));
}

/** One-line summary for the chat header: model · thinking · fast. */
export function summary(state: BashtModelState | null, models: BashtModel[] | null): string {
  return summaryParts(state, models).join(" · ");
}
/** The summary's parts: the model's name, then the level, «سريع», «احتياطي» — each one whole (the chip drops parts, never cuts one). */
export function summaryParts(state: BashtModelState | null, models: BashtModel[] | null): string[] {
  if (!state?.model.id) return [];
  const parts = [modelName(state.model.id, models)];
  const eff = state.thinking.effective;
  if (eff && state.thinking.levels.length > 1 && state.thinking.levels.includes(eff)) parts.push(levelLabel(eff)); // only a level this model has
  if (state.fast.enabled && state.fast.supported) parts.push("سريع"); // only where the model really runs fast
  if (state.model.source === "fallback") parts.push("احتياطي");
  return parts;
}
/**
 * The chip's short form of a catalog name (verifier m-4): the family and version, so the level beside it is readable on a phone. Read
 * from the name itself, no name written here: with three words or more, a second word that starts with a letter and a version number
 * after it, the first word (the maker's line) goes — «X Opus 4.5» → «Opus 4.5»; «Y 2.5 Pro» and two-word names stay as they are.
 */
export function shortModelName(name: string): string {
  const w = name.trim().split(/\s+/);
  // verifier m-c: only a known maker line in front of its own family is dropped («Claude Opus 4.5» → «Opus 4.5»); another vendor's
  // words are never cut («Mistral Large 2», «Qwen3 Coder 480B», «Kimi K2 Instruct» stay whole)
  return w.length >= 3 && FAMILY_LINES[w[0].toLowerCase()]?.includes(w[1].toLowerCase()) && /\d/.test(w.slice(2).join(" ")) ? w.slice(1).join(" ") : name.trim();
}
/** The maker lines whose second word is the model family (the chip shows the family and version only for these). */
const FAMILY_LINES: Record<string, string[]> = { claude: ["opus", "sonnet", "haiku"] };

/** True when the last reply came from a different model than the one selected (a fallback really happened). */
export function fellBack(state: BashtModelState | null): boolean {
  return !!state?.fallback?.to;
}

/** The bare/full id a reply names, as one catalog id ("mock" + "echo2" → "mock/echo2"). The gateway's own "openclaw" provider is no model. */
const replyId = (provider: string | null | undefined, model: string | null | undefined): string => {
  if (!model || provider === "openclaw") return "";
  return provider && !model.includes("/") ? `${provider}/${model}` : model;
};
/**
 * The same model: canonical ids (runtime alias → its provider, dated snapshot and the fast variant removed, case ignored) compared as
 * whole strings, where one may be the other with more provider segments in front ("openrouter/anthropic/claude" is "anthropic/claude";
 * a bare "grok-3" is "xai/grok-3"; "claude-cli/claude-sonnet-5-5" is "anthropic/claude-sonnet-5-5"). Two ids that both name a provider
 * must agree on all of it ("openai/gpt-x" and "azure/gpt-x" are different models), and the model part must be equal (Sonnet ≠ Opus, 5.5 ≠ 4.5).
 */
const sameModel = (a: string, b: string) => covers(canonicalId(a, true), canonicalId(b, true));

export type HeaderModel = {
  /** Name of the model the owner (or BASHT's default) selected; "" when unknown. */
  selected: string;
  /** Name of the model that executed the LAST reply, as the engine recorded it; "" when it is not known (nothing is then claimed). */
  executed: string;
  /** True only when both are known and they are different models (a fallback really happened). */
  differs: boolean;
  /** Arabic reason of the fallback, only when it differs and the engine gave one. */
  reason: string;
};
/**
 * Chat header: the selected model next to the model that really executed the last reply. `lastMessage` is the newest assistant row of
 * the conversation that carries a model (a fallback when the model state has no `last_reply` yet). Unknown stays unknown.
 */
export function headerModel(state: BashtModelState | null, models: BashtModel[] | null | undefined,
  lastMessage?: { provider?: string | null; model?: string | null; fallback?: { reason?: string | null } | null; at?: number | null } | null): HeaderModel {
  // While the engine says the conversation is on its automatic fallback, `model.id` is the model switched TO; what was selected is `fallback.from`.
  const selectedId = (state?.model.source === "fallback" && state.fallback?.from ? state.fallback.from : state?.model.id) ?? "";
  const lr = state?.last_reply ?? null;
  const lrId = replyId(lr?.provider, lr?.model);
  const msgId = replyId(lastMessage?.provider, lastMessage?.model);
  // the newer of the engine's last_reply and the newest reply row wins (right after a reply the row arrives before the model state reloads)
  const useMsg = !!msgId && (!lrId || (lastMessage?.at != null && lastMessage.at > (lr?.at ?? 0)));
  const executedId = useMsg ? msgId : lrId || replyId(null, state?.fallback?.to) || msgId;
  const selected = selectedId ? modelName(selectedId, models) : "";
  if (!executedId) return { selected, executed: "", differs: false, reason: "" };
  const executed = replyModelName(null, executedId, models);
  const differs = !!selectedId && !sameModel(selectedId, executedId);
  const rawReason = useMsg ? lastMessage?.fallback?.reason ?? null : state?.fallback?.reason ?? lr?.fallback?.reason ?? lastMessage?.fallback?.reason ?? null;
  return { selected, executed, differs, reason: differs ? reasonLabel(rawReason) : "" };
}

/** The catalog's word on fast mode for the current model, when the state does not say (a conversation's state reports `enabled` only). */
export function fastSupported(state: BashtModelState | null, models: BashtModel[] | null | undefined): boolean {
  if (state?.fast.supported != null) return state.fast.supported;
  const id = state?.model.id;
  return !!id && !!catalogRow(id, models)?.fast_mode;
}

export type ChipTone = "neutral" | "accent" | "warn";
/** `label` is the full text (part of the accessible name); the chip SHOWS `name` (short, may be cut with «…» — a Latin name or a
 *  short Arabic label) and `details` (each one whole: dropped when there is no room, never cut — no lone mark of «عالٍ» is left). */
export type Chip = { label: string; name: string; details: string[]; tone: ChipTone; aria: string; loading: boolean; disabled: boolean };
/**
 * B5 (P2-B5-5) the header's model chip (D-B5-1), from the engine's data only (the conversation's model state, the catalog, and the
 * model that executed the last reply — headerModel). Null when the engine has no model control (the chip hides).
 *  - reading: «…» · a conversation on BASHT's default with no model yet: «افتراضي باشت» · the default model: its name · level (neutral)
 *  - pinned for this conversation: name · level (accent) · the last reply fell back to another model (the engine recorded a
 *    fallback): «↪ <that model>» (warning)
 *  - offline: the last known value, disabled
 * The full text is in `aria` («النموذج لهذه المحادثة: …»), which always contains the visible label (WCAG 2.5.3).
 */
export function chipModel(state: BashtModelState | null, models: BashtModel[] | null | undefined, head: HeaderModel | null,
  opts: { supported: boolean | null; offline?: boolean; fellBack?: boolean } = { supported: true }): Chip | null {
  if (opts.supported === false) return null;
  const disabled = !!opts.offline;
  if (!state) return { label: "…", name: "…", details: [], tone: "neutral", aria: "النموذج لهذه المحادثة: يُقرأ من باشت", loading: true, disabled: true };
  const fast = fastSupported(state, models);
  const parts = summaryParts({ ...state, fast: { ...state.fast, supported: fast } }, models ?? null);
  const base = parts.join(" · ");
  const current = base || "افتراضي باشت";
  // a warning only for a REAL fallback (the engine recorded one, on the reply or in the state): a reply that ran before the owner
  // changed the model differs too, but that is no fallback — the sheet and the reply's own tag still say which model wrote it
  const fell = opts.fellBack ?? true;
  if (head?.differs && head.executed && fell) {
    const label = `↪ ${head.executed}`;
    return { label, name: `↪ ${shortModelName(head.executed)}`, details: [], tone: "warn", disabled, loading: false,
      aria: `${label}: نُفّذ آخر رد بنموذج احتياطي ${head.executed}${head.selected ? ` بدلًا من ${head.selected}` : ""}${head.reason ? ` (${head.reason})` : ""}. النموذج لهذه المحادثة: ${current}` };
  }
  const pinned = state.model.source === "override";
  const label = state.model.id ? current : "افتراضي باشت";
  const shown = state.model.id && parts.length ? { name: shortModelName(parts[0]), details: parts.slice(1) } : { name: label, details: [] };
  const last = head?.differs && head.executed ? `. آخر رد كتبه ${head.executed}` : "";
  return { label, ...shown, tone: pinned ? "accent" : "neutral", disabled, loading: false,
    aria: `النموذج لهذه المحادثة: ${label}${pinned ? " (مثبّت لهذه المحادثة)" : state.model.id ? " (افتراضي باشت)" : ""}${last}` };
}
