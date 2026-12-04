"use client";
/**
 * B7: a document on a message — the owner's (sent to BASHT) or BASHT's — with its ORIGINAL name (the API swaps the engine's
 * `doc-<n>.<ext>` back), kind, size, what the extractor read (its warnings stay visible after the send: CONTRACT §6), and the actions:
 * a safe preview (PDF in the app's sandboxed viewer; csv/txt/md/json as text — never as HTML), «تنزيل» and «حفظ في ملفاتي» (a copy in
 * the device's library). The bytes come through the owner's session only (/api/basht/files/<id>), never cached by the browser.
 */
import { lazy, Suspense, useState } from "react";
import Icon from "@/components/icon";
import MediaViewer from "@/components/media-viewer";
import { useDialogs } from "@/components/dialogs";
import { downloadBlob, putFiles } from "@/lib/files-db";
import { fileHref, formatBytesAr, isFileKind, KIND_LABEL, previewOf, type Extract, type FileKind } from "@/lib/basht-files";
import type { ViewerItem } from "@/lib/viewer-items";
import { FileNotes, KindTile } from "./composer-files";

const TextPreview = lazy(() => import("@/features/files/text-preview"));

async function fetchFile(id: string): Promise<Blob> {
  const r = await fetch(fileHref(id), { credentials: "same-origin", cache: "no-store" });
  if (!r.ok) throw new Error(String(r.status));
  return r.blob();
}
/** «تنزيل»: the stored original, under its own name. */
export async function downloadServerFile(id: string, name: string): Promise<void> { downloadBlob(await fetchFile(id), name); }
/** «حفظ في ملفاتي»: a copy into the device's Files library (lib/files-db, «على جهازك»). */
export async function saveServerFile(id: string, name: string): Promise<void> {
  const blob = await fetchFile(id);
  await putFiles([{ id: crypto.randomUUID(), name, size: blob.size, type: blob.type || "غير معروف", file: blob, added: Date.now() }]);
}
/** Kind of a file from what a history row says (its `mime`, else its name). */
export function kindOf(name: string, mime?: string | null): FileKind | null {
  const ext = /\.([a-z0-9]{1,5})$/i.exec(name)?.[1]?.toLowerCase();
  if (ext === "markdown") return "md";
  if (isFileKind(ext)) return ext;
  const m = (mime ?? "").toLowerCase();
  return m === "application/pdf" ? "pdf" : m === "text/csv" ? "csv" : m === "text/markdown" ? "md" : m === "application/json" ? "json" : m.startsWith("text/") ? "txt"
    : m.includes("wordprocessingml") ? "docx" : m.includes("spreadsheetml") ? "xlsx" : m.includes("presentationml") ? "pptx" : m === "application/vnd.ms-excel" ? "xls" : null;
}

export function FilePreviews({ text, pdf, onClose }: { text: { id: string; name: string; kind: FileKind } | null; pdf: ViewerItem | null; onClose: () => void }) {
  return (
    <>
      {text && <Suspense fallback={null}><TextPreview file={text} onClose={onClose} /></Suspense>}
      <MediaViewer items={pdf ? [pdf] : []} index={pdf ? 0 : null} onIndex={() => {}} onClose={onClose} />
    </>
  );
}

export default function MessageFile({ id, name, kind: given, mime, size, extract, available = true }: {
  id: string | null; name: string; kind?: FileKind | null; mime?: string | null; size?: number | null; extract?: Extract | null; available?: boolean;
}) {
  const kind = given ?? kindOf(name, mime);
  const { toast } = useDialogs();
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<"pdf" | "text" | null>(null);
  const k: FileKind = kind ?? "txt";
  const ok = available && !!id;
  const pv = ok ? previewOf(kind) : null;
  const act = async (f: () => Promise<void>, done: string, fail: string) => {
    if (busy) return; setBusy(true);
    try { await f(); if (done) toast(done); } catch { toast(fail, "error"); } finally { setBusy(false); }
  };
  return (
    <div className={"msg-file" + (ok ? "" : " unavailable")} role="group" aria-label={`ملف ${name}${kind ? "، " + KIND_LABEL[kind] : ""}`}>
      <div className="fchip-row">
        <KindTile kind={k} />
        <span className="fchip-body">
          <bdi className="fchip-name" dir="auto">{name}</bdi>
          <small className="fchip-meta">{kind && <span>{KIND_LABEL[kind]}</span>}{size ? <span className="num">{formatBytesAr(size)}</span> : null}{!ok && <span>غير متاح</span>}</small>
        </span>
      </div>
      {ok && (
        <div className="fchip-act-row">
          {pv && <button type="button" className="icon-btn" onClick={() => setOpen(pv)} aria-label={"معاينة " + name} title="معاينة"><Icon name="search" size={18} /></button>}
          <button type="button" className="icon-btn" disabled={busy} onClick={() => void act(() => downloadServerFile(id!, name), "", "تعذّر تنزيل الملف.")} aria-label={"تنزيل " + name} title="تنزيل"><Icon name="download" size={18} /></button>
          <button type="button" className="icon-btn" disabled={busy} onClick={() => void act(() => saveServerFile(id!, name), "حُفظ في ملفاتي", "تعذّر الحفظ في ملفاتي.")} aria-label={"حفظ " + name + " في ملفاتي"} title="حفظ في ملفاتي"><Icon name="files" size={18} /></button>
        </div>
      )}
      <FileNotes extract={extract} />
      {open && id && <FilePreviews text={open === "text" ? { id, name, kind: k } : null} pdf={open === "pdf" ? { id: "f:" + id, kind: "pdf", name, mime: "application/pdf", src: fileHref(id) } : null} onClose={() => setOpen(null)} />}
    </div>
  );
}

/** The documents that went with a turn, on the live / unsettled bubble (from this device's memory until the history has the row). */
export function SentFiles({ files }: { files: { id: string; name: string; kind: FileKind; size: number; extract: Extract | null }[] | undefined }) {
  if (!files?.length) return null;
  return <div className="msg-files">{files.map((f) => <MessageFile key={f.id} id={f.id} name={f.name} kind={f.kind} size={f.size} extract={f.extract} />)}</div>;
}
