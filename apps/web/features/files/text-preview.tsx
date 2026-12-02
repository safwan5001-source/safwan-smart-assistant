"use client";
/**
 * B7: a SAFE preview of a text document (csv / txt / md / json) from the owner's library — read through the owner's session, at most
 * PREVIEW_BYTES, decoded as UTF-8 and shown as React TEXT only (never HTML, never Markdown rendering: a document is untrusted data).
 * CSV becomes a plain table (first PREVIEW_ROWS rows); JSON is pretty-printed when it parses; anything cut says so.
 * Its own chunk: loaded only when the owner asks for a preview.
 */
import { useEffect, useState } from "react";
import Icon from "@/components/icon";
import Modal from "@/components/modal";
import { fileHref, type FileKind } from "@/lib/basht-files";
import { parseCsv, PREVIEW_BYTES, PREVIEW_ROWS, readCapped } from "@/lib/text-preview";

type State = { status: "loading" } | { status: "error" } | { status: "ready"; text: string; cut: boolean };

export default function TextPreview({ file, onClose }: { file: { id: string; name: string; kind: FileKind }; onClose: () => void }) {
  const [st, setSt] = useState<State>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const ctl = new AbortController();
    setSt({ status: "loading" });
    void (async () => {
      try {
        const r = await fetch(fileHref(file.id), { credentials: "same-origin", cache: "no-store", signal: ctl.signal });
        if (!r.ok || !r.body) throw new Error(String(r.status));
        const { text, cut } = await readCapped(r.body, PREVIEW_BYTES);
        if (!ctl.signal.aborted) setSt({ status: "ready", text, cut });
      } catch { if (!ctl.signal.aborted) setSt({ status: "error" }); }
    })();
    return () => ctl.abort();
  }, [file.id, attempt]);

  let body: React.ReactNode = null;
  if (st.status === "ready") {
    if (file.kind === "csv") {
      const { rows, more } = parseCsv(st.text, PREVIEW_ROWS);
      body = (
        <div className="tp-table" role="region" aria-label="جدول الملف" tabIndex={0}>
          <table><tbody>{rows.map((r, i) => <tr key={i}>{r.map((c, j) => (i === 0 ? <th key={j} scope="col" dir="auto">{c}</th> : <td key={j} dir="auto">{c}</td>))}</tr>)}</tbody></table>
          {(more || st.cut) && <small className="muted">عُرض أول {rows.length.toLocaleString("en-US")} صف فقط.</small>}
        </div>
      );
    } else {
      let text = st.text;
      if (file.kind === "json" && !st.cut) { try { text = JSON.stringify(JSON.parse(text), null, 2); } catch { /* as it is */ } }
      body = <pre className="tp-text" dir="auto" tabIndex={0}>{text}</pre>;
    }
  }
  return (
    <Modal open onClose={onClose} label={"معاينة " + file.name}>
      <div className="dialog-card wide tp">
        <div className="row"><strong style={{ flex: 1, overflowWrap: "anywhere" }}><bdi dir="auto">{file.name}</bdi></strong>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="إغلاق المعاينة"><Icon name="close" size={20} /></button></div>
        {st.status === "loading" && <p className="muted" role="status"><span className="spinner" aria-hidden="true" /> جارٍ التحميل…</p>}
        {st.status === "error" && <div role="alert" className="row"><span style={{ flex: 1 }}>تعذّر عرض الملف.</span><button type="button" className="btn btn-sm" onClick={() => setAttempt((a) => a + 1)}>إعادة المحاولة</button></div>}
        {body}
        {st.status === "ready" && st.cut && <small className="muted">معاينة جزئية: عُرض أول {Math.round(PREVIEW_BYTES / 1024)} ك.ب. نزّل الملف لقراءته كاملًا.</small>}
        <small className="muted">معاينة نصية آمنة: لا يُنفَّذ شيء من محتوى الملف.</small>
      </div>
    </Modal>
  );
}
