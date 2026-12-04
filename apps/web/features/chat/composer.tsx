"use client";
/**
 * B5 (P2-B5-2) the composer, out of the conversation screen: one floating pill — [attach/«+»] [the draft] [the ONE mic] [the main
 * button] — with the strips above it (retry, photos, files, the voice-note bar, one error line ABOVE the draft so the keyboard never
 * hides it). The main button follows lib/composer-state composerPrimary: stop / stopping / send / preparing photos / the voice
 * conversation (D-B5-7). Enter follows enterPolicy (touch: new line; fine pointer: send; never while an IME composes). The draft
 * grows to 6 lines or 35% of the visible screen (lib/autosize) and keeps its writing direction per text (dir="auto").
 *
 * The mic is unchanged: a voice note through BASHT's engine when it transcribes, browser dictation otherwise — one button either way.
 */
import { useEffect, useLayoutEffect, type ReactNode, type RefObject } from "react";
import Icon from "@/components/icon";
import { useMediaQuery } from "@/lib/hooks";
import { autosize } from "@/lib/autosize";
import { composerPrimary, enterKeyHintFor, enterPolicy, FINE_POINTER_QUERY } from "@/lib/composer-state";
import { clock, type useVoiceRecorder } from "@/lib/basht-voice";
import type { useDictation } from "@/lib/speech";
import { drafts } from "@/lib/drafts";
import { useDraft } from "./use-draft";

export type ComposerProps = {
  /** The conversation the draft belongs to (lib/drafts: per owner and conversation, on this device). */
  conv: string;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  onSend: () => void;
  onStop: () => void;
  /** A reply of THIS conversation is running / «إيقاف» was tapped. */
  running: boolean; stopping: boolean;
  /** Sending is not possible now (a send in flight here, the conversation archived). */
  blocked: boolean;
  /** Photos or files wait to go with the next message. */
  hasAttachments: boolean;
  preparing: boolean;
  /** B7: documents still uploading (the send waits; absent with files off). */
  uploading?: boolean;
  /** B7: with documents attached the text is capped (7,000): a counter shows near the cap. Absent = no counter (as before). */
  limit?: number;
  /** The voice conversation opens from the main button when the composer is empty. */
  voice: boolean; onVoice: () => void;
  /** The button at the start of the pill (attach today, «+» with P2-B5-4). */
  attach: ReactNode;
  mic: {
    noteMode: boolean; recorder: ReturnType<typeof useVoiceRecorder>; dictation: ReturnType<typeof useDictation>;
    noteBusy: boolean; live: boolean; recordNote: () => void;
  };
  error: string;
  /** Strips above the pill: retry, photos, files. */
  children?: ReactNode;
};

export default function Composer({ conv, inputRef, onSend, onStop, running, stopping, blocked, hasAttachments, preparing, uploading, limit, voice, onVoice, attach, mic, error, children }: ComposerProps) {
  const fine = useMediaQuery(FINE_POINTER_QUERY);
  const { text: draft, set: setDraft, restored } = useDraft(conv);
  const { noteMode, recorder, dictation, noteBusy, live, recordNote } = mic;
  const primary = composerPrimary({ running, stopping, hasContent: !!draft.trim() || hasAttachments, preparing, blocked, voice, ...(uploading ? { uploading } : {}) });
  // the draft grows with its text; CSS field-sizing does it where supported, lib/autosize measures elsewhere (one frame per change)
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    const f = requestAnimationFrame(() => autosize(el, window.visualViewport?.height ?? window.innerHeight));
    return () => cancelAnimationFrame(f);
  }, [draft, inputRef]);
  // Codex P2: the keyboard opening over a multi-line draft, or a rotation, changes the visible viewport without changing the text:
  // the 35% limit (an inline max-height) is measured again then, once per frame however many resize events arrive
  useEffect(() => {
    const vv = typeof window !== "undefined" ? window.visualViewport : null;
    let f = 0;
    const again = () => {
      cancelAnimationFrame(f);
      f = requestAnimationFrame(() => { const el = inputRef.current; if (el) autosize(el, window.visualViewport?.height ?? window.innerHeight); });
    };
    vv?.addEventListener("resize", again);
    window.addEventListener("resize", again);
    return () => { cancelAnimationFrame(f); vv?.removeEventListener("resize", again); window.removeEventListener("resize", again); };
  }, [inputRef]);
  return (
    <div className="composer">
      {children}
      {(recorder.phase !== "idle" || noteBusy) && (
        <div className="voice-note-bar" role="status">
          <span className="rec-dot" data-busy={noteBusy || recorder.starting ? "true" : undefined} aria-hidden="true" />
          <span className="grow">{noteBusy ? "يُفرَّغ تسجيلك في محرك باشت ثم يُرسل…" : recorder.starting ? "يفتح الميكروفون… (لم يبدأ التسجيل بعد)"
            : <>يسجّل رسالة صوتية لباشت <bdi className="num">{clock(recorder.elapsed)}</bdi> / 3:00 · أوقف التسجيل ليُفرَّغ في محرك باشت ويُرسل</>}</span>
          {recorder.phase !== "idle" && <button type="button" className="btn btn-sm" onClick={recorder.cancel} aria-label="إلغاء التسجيل">إلغاء</button>}
        </div>
      )}
      {dictation.listening && <small role="status" className="composer-line" style={{ color: "var(--ai-ink)" }}>إملاء المتصفح يستمع الآن (ليس تفريغ باشت)… تحدّث بالعربية ثم راجع النص قبل الإرسال.</small>}
      {error && <small role="alert" className="composer-line composer-error">{error}</small>}
      {limit !== undefined && draft.length > limit - 500 && (
        <small className={"composer-line num" + (draft.length > limit ? " composer-error" : "")} role="status">
          {draft.length.toLocaleString("en-US")} / {limit.toLocaleString("en-US")}{draft.length > limit ? " · مع الملفات يمكن أن تكون رسالتك 7,000 حرف على الأكثر" : ""}</small>
      )}
      {restored && <small className="composer-line draft-tag"><Icon name="check" size={14} />مسودة محفوظة على هذا الجهاز</small>}
      <div className="composer-row">
        {attach}
        <textarea ref={inputRef} className="textarea" rows={1} dir="auto" aria-label="اكتب رسالة" placeholder="اكتب لباشت…" value={draft} maxLength={8000}
          onChange={(e) => setDraft(e.target.value)} enterKeyHint={enterKeyHintFor(fine)}
          onFocus={() => drafts().typing(conv)} onBlur={() => { drafts().typing(null); drafts().flush(); }}
          onKeyDown={(e) => { if (enterPolicy({ key: e.key, shiftKey: e.shiftKey, altKey: e.altKey, isComposing: e.nativeEvent.isComposing, keyCode: e.keyCode }, fine) === "send") { e.preventDefault(); onSend(); } }} />
        {noteMode
          ? <button type="button" className={"icon-btn bordered mic-btn " + (recorder.recording ? "recording" : "")} data-kind="engine" disabled={noteBusy || recorder.phase === "starting" || (!recorder.recording && live)} aria-pressed={recorder.recording}
              aria-label={recorder.recording ? "إنهاء التسجيل وإرسال الرسالة الصوتية إلى باشت" : "تسجيل رسالة صوتية إلى باشت (يُفرَّغ في محرك باشت)"} title="رسالة صوتية لباشت — تفريغ في محرك باشت"
              onClick={() => (recorder.recording ? recorder.stop() : void recordNote())}><Icon name={recorder.recording ? "stop" : "mic"} size={20} /><span className="mic-kind" aria-hidden="true">باشت</span></button>
          : <button type="button" className={"icon-btn bordered mic-btn " + (dictation.listening ? "recording" : "")} data-kind="dictation" disabled={!dictation.supported} aria-pressed={dictation.listening}
              aria-label={dictation.listening ? "إيقاف إملاء المتصفح" : "بدء إملاء المتصفح (ليس تفريغ باشت)"} title={dictation.supported ? "إملاء المتصفح — يكتب كلامك في المربع لتراجعه" : "التعرف الصوتي غير مدعوم في هذا المتصفح"}
              onClick={() => (dictation.listening ? dictation.stop() : dictation.start(draft, setDraft))}><Icon name={dictation.listening ? "stop" : "mic"} size={20} /><span className="mic-kind" aria-hidden="true">إملاء</span></button>}
        <button type="button" className={"icon-btn send-btn primary-btn" + (primary.kind === "stop" || primary.kind === "stopping" ? " stop-btn" : "")} data-kind={primary.kind}
          disabled={primary.disabled} aria-label={primary.label} title={primary.kind === "voice" ? "محادثة صوتية: يبدأ الاستماع فورًا (أو اضغط مطولًا على زر باشت في الأسفل)" : primary.label}
          // «إرسال» keeps the focus in the draft: the keyboard stays open between two messages, and nothing moves under the finger
          onPointerDown={(e) => { if (primary.kind === "send") e.preventDefault(); }} onMouseDown={(e) => { if (primary.kind === "send") e.preventDefault(); }}
          onClick={() => { if (primary.kind === "stop") onStop(); else if (primary.kind === "voice") onVoice(); else if (primary.kind === "send") onSend(); }}>
          {primary.kind === "stopping" ? <span className="spinner" aria-hidden="true" /> : <Icon name={primary.kind === "stop" ? "stop" : primary.kind === "voice" ? "wave" : "arrow-up"} size={20} />}
        </button>
      </div>
    </div>
  );
}
