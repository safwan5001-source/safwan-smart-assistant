"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type RefObject } from "react";
import Icon from "@/components/icon";
import { Notice, VoiceOrb } from "@/components/ui";
import { clock, voicePlayer } from "@/lib/basht-voice";
import { enterVoiceSession, leaveVoiceSession, type VoiceToken } from "@/lib/audio";
import { b8Caps } from "@/lib/engine-status";
import { useEngineStatus } from "@/lib/engine-status-store";
import { releaseVoicePress } from "@/lib/voice-launch";
import type { VoiceState } from "@/lib/voice-state";
import { CALL_NOTE, INITIAL_VIEW, browserCallDeps, callText, createVoiceCall, createVoiceCallApi, type CallView, type VoiceCall } from "@/lib/voice-call";

/** Where the existing turn-by-turn voice conversation (B8-2) lives: the honest fallback whenever the call is not available. */
export const FALLBACK_URL = "/chat?voice=1";

/**
 * B8-3: the realtime voice call screen. Full screen like the voice conversation (same look, same classes), RTL.
 * It starts only inside a tap (microphone, audio session) and only when the engine status says `voice_call` is on; otherwise it says
 * so plainly and offers the existing voice conversation. It never starts by itself: a reload or a bookmark opens the start button.
 */
export default function CallScreen() {
  const snap = useEngineStatus(true);
  return <CallPanel available={b8Caps(snap.status).voiceCall} checking={snap.at === 0} />;
}

/** The screen's state and the call object (no engine-status hook: tests give `available` directly). */
export function CallPanel({ available, checking }: { available: boolean; checking: boolean }) {
  const router = useRouter();
  const [view, setView] = useState<CallView>(INITIAL_VIEW);
  const call = useRef<VoiceCall | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  const unsub = useRef<(() => void) | null>(null);

  const begin = () => {
    // inside the tap: any other voice (a spoken reply, an unclaimed long-press) gives way, then the call takes the audio session
    voicePlayer().stop(); releaseVoicePress();
    unsub.current?.();
    const c = createVoiceCall({
      ...browserCallDeps(createVoiceCallApi(), () => audio.current),
      enterSession: () => enterVoiceSession("play-and-record"),
      leaveSession: (t) => leaveVoiceSession(t as VoiceToken),
    });
    call.current = c;
    unsub.current = c.subscribe(() => setView(c.get()));
    setView(c.get());
    void c.start();
  };
  // leaving the screen (any way) ends the call and frees the engine's slot; a page going away does too, with a request that still completes
  useEffect(() => {
    const away = () => { void call.current?.end("user", { keepalive: true }); };
    window.addEventListener("pagehide", away);
    return () => { window.removeEventListener("pagehide", away); unsub.current?.(); void call.current?.end("user"); };
  }, []);

  return (
    <CallBody view={view} available={available} checking={checking} audioRef={audio} onStart={begin} onEnd={() => void call.current?.end("user")}
      onMute={(m) => call.current?.setMuted(m)} onResumeAudio={() => void call.current?.resumeAudio()} onBack={() => router.push("/chat")} />
  );
}

export type CallBodyProps = {
  view: CallView; available: boolean; checking: boolean; audioRef?: RefObject<HTMLAudioElement | null>;
  onStart: () => void; onEnd: () => void; onMute: (muted: boolean) => void; onResumeAudio: () => void; onBack: () => void;
};

/** Purely presentational: every state of the call, from the view (rendered directly by tests). */
export function CallBody({ view, available, checking, audioRef, onStart, onEnd, onMute, onResumeAudio, onBack }: CallBodyProps) {
  const live = view.phase === "listening" || view.phase === "thinking" || view.phase === "speaking";
  const busy = live || view.phase === "connecting";
  const over = view.phase === "ended" || view.phase === "error";
  const t = callText(view);
  const orb: VoiceState = view.phase === "error" ? "error" : view.phase === "listening" && !view.muted ? "listening" : "ready";
  const dataPhase = view.phase === "error" ? "error" : view.phase === "connecting" ? "starting" : view.muted && live ? "muted" : view.consulting && live ? "thinking" : view.phase;
  const lines = view.lines.filter((l) => l.text.trim()).slice(-4);

  if (!available && !busy && !over) {
    return (
      <div className="vs call-page" data-phase={checking ? "starting" : "error"} data-call="unavailable">
        <Top title="مكالمة فورية مع باشت" onClose={onBack} label="رجوع إلى المحادثة" />
        <div className="vs-stage">
          <div className="vs-face"><span className="vs-ring" aria-hidden="true" /><span className="vs-ring r2" aria-hidden="true" /><VoiceOrb state="ready" /></div>
          <div className="vs-text">
            <h2 id="call-h" className="vs-label" role="status" aria-live="polite">{checking ? "يتحقق من توفّر المكالمة…" : "المكالمة الفورية غير متاحة الآن"}</h2>
            <p className="vs-sub">{checking ? "لا يبدأ أي تسجيل قبل ذلك." : "غير مفعّلة في المحرك أو لا يمكن قراءة حالته. المحادثة الصوتية بالتناوب تعمل كالمعتاد."}</p>
          </div>
        </div>
        {!checking && <div className="vs-row"><Link href={FALLBACK_URL} className="btn btn-primary"><Icon name="mic" size={18} />المحادثة الصوتية بالتناوب</Link></div>}
        <footer className="vs-foot"><strong>مكالمة فورية — تجريبية</strong></footer>
      </div>
    );
  }

  return (
    <div className="vs call-page" data-phase={dataPhase} data-call={view.phase}>
      <audio ref={audioRef} autoPlay playsInline hidden />
      <Top title="مكالمة فورية مع باشت" onClose={busy ? onEnd : onBack} label={busy ? "إنهاء المكالمة وإغلاقها" : "رجوع إلى المحادثة"} />
      <div className="vs-stage">
        <div className="vs-face"><span className="vs-ring" aria-hidden="true" /><span className="vs-ring r2" aria-hidden="true" /><VoiceOrb state={orb} /></div>
        <div className="vs-text">
          <h2 id="call-h" className="vs-label" role="status" aria-live="polite">{t.title}</h2>
          <p className="vs-sub">{t.sub}</p>
          {live && (
            <span className="call-timer" role="timer" aria-label="مدة المكالمة">
              <bdi className="num">{clock(view.elapsedMs)}</bdi>{view.maxMs ? <bdi className="num call-max"> / {clock(view.maxMs)}</bdi> : null}
            </span>
          )}
          {view.nearLimit && live && <span className="vs-flag" role="status"><Icon name="clock" size={14} />تقترب نهاية المدة المسموحة للمكالمة.</span>}
          {view.muted && live && <span className="vs-flag"><Icon name="mic-off" size={14} />الميكروفون مكتوم: لا يسمعك باشت.</span>}
          {view.notice && live && <span className="vs-flag">{view.notice}</span>}
        </div>
      </div>
      {view.audioBlocked && live && (
        <div className="vs-row"><button type="button" className="btn" onClick={onResumeAudio}><Icon name="play" size={18} />شغّل الصوت</button></div>
      )}
      {lines.length > 0 && (
        <ol className="call-strip" aria-label="نص المكالمة">
          {lines.map((l) => <li key={l.role + l.id} data-role={l.role} data-final={l.final}><strong>{l.role === "user" ? "أنت" : "باشت"}:</strong> {l.text}</li>)}
        </ol>
      )}
      {view.error && <Notice tone="danger" role="alert">{view.error.text}</Notice>}
      <div className="vs-controls">
        {busy ? (
          <>
            <button type="button" className="vs-side" onClick={() => onMute(!view.muted)} disabled={!live} aria-pressed={view.muted}
              aria-label={view.muted ? "ألغِ كتم الميكروفون" : "اكتم الميكروفون"}><Icon name={view.muted ? "mic-off" : "mic"} size={22} /><span>{view.muted ? "مكتوم" : "الميكروفون"}</span></button>
            <span className="vs-main-wrap">
              <button type="button" className="vs-main" data-kind="stop" onClick={onEnd} aria-label="إنهاء المكالمة" autoFocus><Icon name="stop" size={32} /></button>
              <span className="vs-main-label" aria-hidden="true">إنهاء المكالمة</span>
            </span>
          </>
        ) : (
          <span className="vs-main-wrap">
            <button type="button" className="vs-main" data-kind="mic" onClick={onStart} aria-label={over ? "ابدأ مكالمة جديدة" : "ابدأ المكالمة (يبدأ التسجيل)"} autoFocus><Icon name="mic" size={32} /></button>
            <span className="vs-main-label" aria-hidden="true">{over ? "مكالمة جديدة" : "ابدأ المكالمة"}</span>
          </span>
        )}
      </div>
      {over && view.error?.fallback !== false && (
        <div className="vs-row"><Link href={FALLBACK_URL} className="btn"><Icon name="mic" size={18} />المحادثة الصوتية بالتناوب</Link></div>
      )}
      {!busy && <div className="vs-row"><button type="button" className="btn btn-ghost" onClick={onBack}><Icon name="back" size={18} />رجوع إلى المحادثة</button></div>}
      <footer className="vs-foot">
        <strong>مكالمة فورية — تجريبية</strong>
        <small>{CALL_NOTE} يُفضّل استخدام سماعة رأس حتى لا يسمع الميكروفون صوت باشت.</small>
      </footer>
    </div>
  );
}

function Top({ title, onClose, label }: { title: string; onClose: () => void; label: string }) {
  return (
    <div className="vs-top">
      <span className="grow vs-title"><strong>{title}</strong></span>
      <button type="button" className="icon-btn vs-close" onClick={onClose} aria-label={label}><Icon name="close" size={22} /></button>
    </div>
  );
}
