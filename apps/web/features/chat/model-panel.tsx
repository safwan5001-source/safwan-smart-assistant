"use client";
/**
 * «النموذج والقدرات» — model control for the app conversation (M), inside the chat. Shows only what the engine reports:
 * the active model and where it comes from, the model that actually answered (and any fallback), measured latency, context use,
 * the agent's allowed models with their real capabilities, and thinking / fast controls only where the current model offers them.
 */
import Icon from "@/components/icon";
import { Badge, Notice } from "@/components/ui";
import type { BashtModel, BashtModelState } from "@/lib/basht-client";
import { useState } from "react";
import { byProvider, capabilities, fastSupported, modelName, reasonLabel, replyModelName, seconds, thinkingOptions, tokens } from "@/lib/basht-model";
import type { ModelChange } from "./use-basht-model";
import UsageRow from "./usage-row";

/** `conversation` (B5): the open conversation's title — the change is for it only («لهذه المحادثة»); absent = the legacy app
 *  conversation. `replying`: a reply runs now — a change applies from the next message. The sheet around it gives the title. */
type Props = { models: BashtModel[] | null; state: BashtModelState | null; busy: boolean; error: string; onApply: (c: ModelChange) => void;
  conversation?: string | null; replying?: boolean };
/** More than this many models that are not recommended: the rest folds under «المزيد من النماذج (N)». */
export const FOLD_AFTER = 6;

export default function ModelPanel({ models, state, busy, error, onApply, conversation, replying }: Props) {
  const [more, setMore] = useState(false);
  const current = state?.model.id ?? null;
  const row = models?.find((m) => m.id === current) ?? null;
  const levels = state?.thinking.levels ?? [];
  const usage = state?.usage;
  const pct = usage?.context_tokens != null && usage.context_window ? Math.min(100, Math.round((usage.context_tokens / usage.context_window) * 100)) : null;
  const last = state?.last_reply;
  const lastName = last ? replyModelName(last.provider, last.model, models) : "";
  const fb = state?.fallback;

  return (
    <div className="model-panel">
      {replying && <small className="model-busy" role="note">باشت يرد الآن؛ يُطبَّق التغيير من رسالتك التالية.</small>}

      {busy && <small role="status" className="model-busy">جارٍ التطبيق على باشت… يظهر الإعداد هنا بعد أن يؤكده المحرك.</small>}
      {!state ? <small className="muted">جارٍ قراءة إعدادات باشت…</small> : (
        <div className="stack" style={{ gap: 14 }}>
          <section className="card card-pad stack" style={{ gap: 8 }} aria-label="النموذج النشط">
            <div className="row" style={{ justifyContent: "space-between", gap: 8 }}>
              <span className="stack" style={{ gap: 2, minWidth: 0 }}>
                <strong className="model-name">{modelName(current, models) || "—"}</strong>
                <small className="muted" dir="ltr" style={{ textAlign: "end" }}>{current}</small>
              </span>
              <Badge tone={state.model.source === "override" ? "accent" : state.model.source === "fallback" ? "warn" : undefined}>
                {state.model.source === "override" ? "مثبّت لهذه المحادثة" : state.model.source === "fallback" ? "احتياطي تلقائي" : "افتراضي باشت"}</Badge>
            </div>
            {last && lastName && (
              <small className="muted">آخر رد نفّذه: <bdi>{lastName}</bdi>{state.last_run?.total_ms != null && <> · زمن أول حرف {seconds(state.last_run.first_token_ms)} · الإجمالي {seconds(state.last_run.total_ms)}</>}</small>
            )}
            {state.model.source === "fallback" && (
              <small className="muted">انتقل باشت تلقائيًا إلى هذا النموذج بعد تعذّر النموذج الأساسي، ويعود إليه عندما يتاح.</small>
            )}
            {fb?.to && (
              <Notice tone="warn" role="status">انتقل باشت إلى نموذج احتياطي في آخر رد: <bdi>{replyModelName(null, fb.from, models)}</bdi> ← <bdi>{replyModelName(null, fb.to, models)}</bdi>{fb.reason ? ` (${reasonLabel(fb.reason)})` : ""}.</Notice>
            )}
            {pct != null && (
              <div className="meter-row">
                <div className="meter-head"><span>سياق المحادثة</span><bdi className="num" dir="ltr">{tokens(usage!.context_tokens)} / {tokens(usage!.context_window)}</bdi></div>
                <div className="meter" role="progressbar" aria-label="استخدام سياق المحادثة" aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct}><i data-level={pct >= 90 ? "high" : pct >= 70 ? "mid" : "low"} style={{ inlineSize: pct + "%" }} /></div>
              </div>
            )}
          </section>

          <UsageRow />

          {levels.length > 1 && (
            <section className="stack" style={{ gap: 6 }} aria-labelledby="think-h">
              <strong id="think-h">مستوى التفكير</strong>
              <div className="seg seg-wrap" role="group" aria-labelledby="think-h">
                {thinkingOptions(levels, state.thinking.level, state.thinking.default).map((o) => (
                  <button key={o.key} aria-pressed={o.pressed} disabled={busy} onClick={() => onApply({ kind: "thinking", value: o.value })}>
                    {o.label}{o.isDefault && o.key !== "default" && <span className="think-default">افتراضي</span>}
                  </button>
                ))}
              </div>
              <small className="muted">كلما ارتفع المستوى زادت دقة الاستدلال وزمن الرد والتكلفة. الشارة «افتراضي» تعلّم مستوى باشت الافتراضي؛ اختره لإلغاء التثبيت.</small>
            </section>
          )}

          {(fastSupported(state, models) || state.fast.enabled) && (
            <section className="stack" style={{ gap: 6 }} aria-labelledby="fast-h">
              <strong id="fast-h">السرعة</strong>
              <div className="seg" role="group" aria-labelledby="fast-h">
                <button aria-pressed={state.fast.enabled === false} disabled={busy} onClick={() => onApply({ kind: "fast", value: "off" })}>عادي</button>
                {fastSupported(state, models) && <button aria-pressed={state.fast.enabled === true} disabled={busy} onClick={() => onApply({ kind: "fast", value: "on" })}><Icon name="bolt" size={16} />سريع</button>}
              </div>
              <small className="muted">{fastSupported(state, models) ? "الوضع السريع يستخدم مسار المزوّد الأسرع لهذا النموذج." : "هذا النموذج لا يدعم الوضع السريع؛ اختر «عادي» لإلغاء إعداد سابق."}</small>
            </section>
          )}

          <section className="stack" style={{ gap: 8 }} aria-labelledby="models-h">
            <strong id="models-h">النماذج المتاحة لباشت</strong>
            <div role="radiogroup" aria-labelledby="models-h" className="stack" style={{ gap: 8 }}>
              <button role="radio" aria-checked={state.model.source !== "override"} className="model-row" disabled={busy} onClick={() => onApply({ kind: "model", value: "default" })}>
                <span className="stack" style={{ gap: 2 }}><strong>افتراضي باشت</strong><small className="muted">النموذج الأساسي في إعدادات باشت، مع النماذج الاحتياطية.</small></span>
              </button>
              {models === null ? <small className="muted">جارٍ تحميل القائمة…</small> : (() => {
                // more than FOLD_AFTER models that are not recommended: those fold (the current one always shows)
                const extra = models.filter((m) => !m.recommended && m.id !== current);
                const fold = extra.length > FOLD_AFTER && !more;
                const shown = fold ? models.filter((m) => m.recommended || m.id === current) : models;
                return <>{byProvider(shown).map((g) => (
                <div key={g.provider} className="stack" style={{ gap: 6 }}>
                  <small className="muted model-group">{g.provider}</small>
                  {g.rows.map((m) => {
                    const on = state.model.source === "override" && m.id === current; // an automatic fallback is not the owner's choice
                    return (
                      <button key={m.id} role="radio" aria-checked={on} className="model-row" disabled={busy || !m.selectable} onClick={() => onApply({ kind: "model", value: m.id })}>
                        <span className="stack" style={{ gap: 4, minWidth: 0 }}>
                          <span className="row" style={{ gap: 6 }}><strong>{m.name}</strong>{m.recommended && <Badge tone="gold">موصى به</Badge>}</span>
                          <span className="model-caps">{capabilities(m).map((c) => <span key={c} className="cap">{c}</span>)}</span>
                          {!m.available && <small style={{ color: "var(--danger)" }}>غير متاح{m.unavailable_reason ? `: ${reasonLabel(m.unavailable_reason)}` : ""}</small>}
                          {m.available && !m.selectable && <small className="muted">لا يُختار يدويًا</small>}
                        </span>
                      </button>
                    );
                  })}
                </div>
              ))}
              {fold && <button type="button" className="btn btn-sm" onClick={() => setMore(true)}>المزيد من النماذج ({extra.length})</button>}
              </>;
              })()}
            </div>
          </section>

          {error && <Notice tone="warn" role="alert">{error}</Notice>}
          <small className="muted">{conversation ? "التغيير يخص هذه المحادثة فقط" : "التغيير يخص محادثة التطبيق فقط"}، ويحتفظ بسياقها وبذاكرة باشت المشتركة. لا يغيّر واتساب ولا إعدادات باشت العامة ولا المحادثات الأخرى.
            {row && !row.fast_mode && " الوضع السريع غير مدعوم في هذا النموذج."}</small>
        </div>
      )}
    </div>
  );
}
