"use client";
/**
 * B7 «إلى باشت»: the documents waiting above the composer, one chip each — what it is (kind · size), where its upload is (a real
 * progress bar), what the extractor said (the warnings, BEFORE the send: CONTRACT §6) and what can be done (cancel / remove, retry,
 * «أكمل الرفع» after the phone slept). Only this strip follows the upload's progress (lib/file-upload coalesces it); the conversation
 * screen reads the coarse summary and is not re-rendered by it.
 *
 * Accessibility: each chip is a labelled group; the progress bar is a progressbar with its value; phase changes (done, failed, paused) are
 * said once in a polite status line — never every percent. Every button is a 44 pt target. RTL with logical properties only.
 */
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import Icon from "@/components/icon";
import { coverageText, extractNotes, formatBytesAr, KIND_ICON, KIND_LABEL, type Extract, type FileKind } from "@/lib/basht-files";
import type { UploadItem, UploadQueue } from "@/lib/file-upload";
import "./composer-files.css";

const NO_ITEMS: UploadItem[] = [];

const PHASE_TEXT: Record<UploadItem["phase"], string> = {
  hashing: "يجهّز…", queued: "في الانتظار…", uploading: "يرفع", extracting: "يقرأ باشت الملف…", ready: "جاهز للإرسال", failed: "تعذّر الرفع", paused: "توقّف الرفع",
};

export function FileNotes({ extract, compact = false }: { extract: Extract | null | undefined; compact?: boolean }) {
  const notes = extractNotes(extract);
  if (!notes.length) return null;
  return (
    <div role="note" aria-label="ملاحظات القراءة" className={"file-notes" + (compact ? " compact" : "")}>
      <ul>{notes.map((n) => <li key={n.code} data-tone={n.tone}><Icon name={n.tone === "warn" ? "alert" : "info"} size={14} /><span>{n.text}</span></li>)}</ul>
    </div>
  );
}

export function KindTile({ kind }: { kind: FileKind }) {
  return <span className={"fchip-ico k-" + kind} aria-hidden="true"><Icon name={KIND_ICON[kind]} size={18} /><b>{kind.toUpperCase()}</b></span>;
}

function Chip({ it, queue }: { it: UploadItem; queue: UploadQueue }) {
  const pct = it.size ? Math.round((it.loaded / it.size) * 100) : 0;
  const working = it.phase === "uploading" || it.phase === "extracting" || it.phase === "queued" || it.phase === "hashing";
  const cov = it.phase === "ready" ? coverageText(it.extract) : null;
  const warned = it.phase === "ready" && extractNotes(it.extract).some((n) => n.tone === "warn");
  return (
    <li className="fchip" data-phase={it.phase} data-warn={warned ? "true" : undefined}>
     <div className="fchip-in" role="group" aria-label={`${it.name}، ${KIND_LABEL[it.kind]}`}>
      <div className="fchip-row">
        <KindTile kind={it.kind} />
        <span className="fchip-body">
          <bdi className="fchip-name" dir="auto">{it.name}</bdi>
          <small className="fchip-meta">
            <span>{KIND_LABEL[it.kind]}</span><span className="num">{formatBytesAr(it.size)}</span>
            <span className="fchip-state">{it.phase === "uploading" ? <><bdi className="num">{pct}%</bdi> {PHASE_TEXT.uploading}</> : warned ? "جاهز · مع ملاحظات" : PHASE_TEXT[it.phase]}</span>
            {cov && <span className="num">{cov}</span>}
          </small>
        </span>
        {it.phase === "paused"
          ? <button type="button" className="btn btn-sm fchip-act" onClick={() => queue.retry(it.key)}><Icon name="repeat" size={16} />أكمل الرفع</button>
          : it.phase === "failed" && it.error?.retryable
            ? <button type="button" className="btn btn-sm fchip-act" onClick={() => queue.retry(it.key)}><Icon name="repeat" size={16} />إعادة المحاولة</button>
            : null}
        <button type="button" className="icon-btn fchip-x" onClick={() => queue.remove(it.key)} disabled={it.locked === true}
          aria-label={(working ? "إلغاء رفع " : "إزالة ") + it.name}><Icon name="close" size={16} /></button>
      </div>
      {(it.phase === "uploading" || it.phase === "extracting") && (
        <span className="fchip-bar" role="progressbar" aria-label={"تقدّم رفع " + it.name} aria-valuemin={0} aria-valuemax={100} aria-valuenow={it.phase === "extracting" ? 100 : pct}
          data-indeterminate={it.phase === "extracting" ? "true" : undefined}><i style={{ inlineSize: (it.phase === "extracting" ? 100 : pct) + "%" }} /></span>
      )}
      {it.error && (it.phase === "failed" || it.phase === "paused") && <small className="fchip-err" role={it.phase === "failed" ? "alert" : undefined}>{it.error.text}</small>}
      {it.phase === "ready" && <FileNotes extract={it.extract} compact />}
     </div>
    </li>
  );
}

/** The strip above the composer. `limits` only for the footer line. */
export function ComposerFiles({ queue, maxFiles }: { queue: UploadQueue | null; maxFiles: number }) {
  const items = useSyncExternalStore((f) => (queue ? queue.subscribe(f) : () => {}), () => (queue ? queue.getSnapshot() : NO_ITEMS), () => NO_ITEMS);
  // one polite line per phase change (done / failed / paused) — never the progress itself
  const [say, setSay] = useState("");
  const prev = useRef(new Map<string, UploadItem["phase"]>());
  useEffect(() => {
    const was = prev.current, next = new Map<string, UploadItem["phase"]>();
    for (const it of items) {
      next.set(it.key, it.phase);
      if (was.get(it.key) === it.phase) continue;
      if (it.phase === "ready") setSay(`اكتمل رفع ${it.name}` + (extractNotes(it.extract).length ? "، مع ملاحظات" : ""));
      else if (it.phase === "failed") setSay(`تعذّر رفع ${it.name}`);
      else if (it.phase === "paused") setSay(`توقّف رفع ${it.name}. اضغط أكمل الرفع.`);
    }
    prev.current = next;
  }, [items]);
  if (!queue || !items.length) return <span className="sr-only" role="status" aria-live="polite">{say}</span>;
  const paused = items.filter((i) => i.phase === "paused").length;
  return (
    <div className="composer-files">
      <ul className="fchips" aria-label="ملفات إلى باشت">{items.map((it) => <Chip key={it.key} it={it} queue={queue} />)}</ul>
      <small className="muted num fchips-foot">{items.length}/{maxFiles} · تُقرأ نصوصها لباشت، وتبقى في «مع باشت» بملفاتك{paused > 1 ? " · " : ""}
        {paused > 1 && <button type="button" className="btn-link" onClick={() => queue.resumeAll()}>أكمل الكل</button>}</small>
      <span className="sr-only" role="status" aria-live="polite">{say}</span>
    </div>
  );
}
