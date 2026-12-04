"use client";
/**
 * B7 /files «مع باشت»: the documents the owner sent to BASHT (and, later, the ones BASHT made), read from the server — names only, never
 * content. Search by name (the API's Arabic folding; the loaded rows are also filtered here as you type), kind and direction filters, a
 * sort, preview (PDF in the sandboxed viewer, text safely), download, «فتح المحادثة», delete with a confirmation, and the usage meter.
 * Its own chunk (loaded only when the capability is on). Nothing here touches the device's storage (no IndexedDB, no cache): sign-out
 * leaves nothing behind.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import Icon from "@/components/icon";
import { Empty, ListSkeleton } from "@/components/ui";
import { useDialogs } from "@/components/dialogs";
import { DIRECTION_LABEL, formatBytesAr, GROUP_LABEL, KIND_LABEL, LIBRARY_SOFT_BYTES, previewOf, type Direction, type KindGroup, type LibraryFile, type UploadQuota, fileHref } from "@/lib/basht-files";
import { kindParam, kindsParam, SORT_LABEL, usageLevel, viewLibrary, type GroupChip, type SortKey } from "@/lib/files-library";
import { deleteLibraryFile, FilesError, listLibrary } from "@/lib/files-client";
import { formatTime } from "@/lib/format";
import type { FilesUsage } from "@/lib/engine-status";
import { downloadServerFile, FilePreviews, saveServerFile } from "@/features/chat/message-file";
import { KindTile } from "@/features/chat/composer-files";
import "@/features/chat/composer-files.css";

const GROUPS: GroupChip[] = ["all", "pdf", "text", "sheet", "doc", "slides"];
const DIRS: ({ id: "all" } | { id: Direction })[] = [{ id: "all" }, { id: "in" }, { id: "out" }];
type Load = { status: "loading" } | { status: "error"; code: string } | { status: "ready" };

export default function BashtFilesTab({ usage, initialQuery }: { usage: FilesUsage | null; initialQuery: string }) {
  const router = useRouter();
  const { confirm, toast } = useDialogs();
  const [q, setQ] = useState(initialQuery);
  const [asked, setAsked] = useState(initialQuery.trim());
  const [group, setGroup] = useState<GroupChip>("all");
  const [dir, setDir] = useState<"all" | Direction>("all");
  const [sort, setSort] = useState<SortKey>("new");
  const [items, setItems] = useState<LibraryFile[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [load, setLoad] = useState<Load>({ status: "loading" });
  const [more, setMore] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [preview, setPreview] = useState<{ file: LibraryFile; as: "pdf" | "text" } | null>(null);
  const [nonce, setNonce] = useState(0);
  const [quota, setQuota] = useState<UploadQuota | null>(null);
  const ctl = useRef<AbortController | null>(null);
  // every first-page request starts a new generation: a page still on its way for the OLD filters is aborted and never applied (Codex P2)
  const gen = useRef(0);
  const moreCtl = useRef<AbortController | null>(null);

  // typing waits for a short pause before asking the server (the rows already here are filtered at once)
  useEffect(() => { const t = setTimeout(() => setAsked(q.trim()), 300); return () => clearTimeout(t); }, [q]);
  useEffect(() => {
    ctl.current?.abort();
    moreCtl.current?.abort(); gen.current++; setMore(false);
    const c = new AbortController(); ctl.current = c;
    setLoad({ status: "loading" });
    listLibrary({ q: asked || undefined, direction: dir === "all" ? undefined : dir, kind: kindParam(group), kinds: kindsParam(group), sort }, c.signal).then(
      (p) => { if (c.signal.aborted) return; setItems(p.items); setNext(p.next); if (p.quota) setQuota(p.quota); setLoad({ status: "ready" }); },
      (e: unknown) => { if (c.signal.aborted) return; setLoad({ status: "error", code: e instanceof FilesError ? e.code : "unavailable" }); });
    return () => c.abort();
  }, [asked, dir, group, sort, nonce]);
  const loadMore = useCallback(async () => {
    if (!next || more) return;
    setMore(true);
    const g = gen.current; const c = new AbortController(); moreCtl.current = c;
    try {
      const p = await listLibrary({ q: asked || undefined, direction: dir === "all" ? undefined : dir, kind: kindParam(group), kinds: kindsParam(group), sort, before: next }, c.signal);
      if (g !== gen.current || c.signal.aborted) return; // the filters changed meanwhile: this page belongs to another query
      setItems((old) => [...old, ...p.items.filter((x) => !old.some((o) => o.id === x.id))]); setNext(p.next);
    } catch { if (g === gen.current && !c.signal.aborted) toast("تعذّر تحميل المزيد.", "error"); } finally { if (g === gen.current) setMore(false); }
  }, [next, more, asked, dir, group, sort, toast]);

  // the rows the server answered for THIS query are shown as they came (it expands the query: variants a local filter would drop);
  // while the owner is still typing, the rows already here are filtered locally for instant feedback
  const confirmed = load.status === "ready" && q.trim() === asked;
  const shown = useMemo(() => viewLibrary(items, { group, q: confirmed ? "" : q }), [items, group, q, confirmed]);
  const remove = async (f: LibraryFile) => {
    if (!(await confirm({ title: "حذف الملف من باشت؟", message: `سيُحذف «${f.name}» من الخادم نهائيًا. الرسائل التي أرسلته تبقى وتعرضه «غير متاح». نسخة «على جهازك» (إن حفظتها) لا تتأثر.`, confirmLabel: "حذف", tone: "danger" }))) return;
    setBusyId(f.id);
    try { await deleteLibraryFile(f.id); setItems((o) => o.filter((x) => x.id !== f.id)); toast("حُذف الملف"); }
    catch { toast("تعذّر حذف الملف. أعد المحاولة.", "error"); }
    finally { setBusyId(null); }
  };
  const act = async (f: LibraryFile, run: () => Promise<void>, ok: string, fail: string) => {
    setBusyId(f.id);
    try { await run(); if (ok) toast(ok); } catch { toast(fail, "error"); } finally { setBusyId(null); }
  };
  const meter = usage ? usageLevel(usage.bytes) : null;
  // the API's rolling 24 h upload quota (its first list page): a second meter, warned the same way
  const daily = quota ? usageLevel(quota.usedBytes, quota.dailyBytes) : null;

  return (
    <div className="files-panel" role="tabpanel" id="files-panel-basht" aria-labelledby="files-tab-basht">
      <div className="stack">
        <div className="search"><Icon name="search" size={18} />
          <input className="input" type="search" enterKeyHint="search" autoComplete="off" aria-label="البحث بالاسم في ملفات باشت" placeholder="ابحث بالاسم" value={q} onChange={(e) => setQ(e.target.value)} /></div>
        <div className="chips" role="group" aria-label="نوع الملف">
          {GROUPS.map((g) => <button key={g} type="button" className="chip" aria-pressed={group === g} onClick={() => setGroup(g)}>{g === "all" ? "الكل" : GROUP_LABEL[g as KindGroup]}</button>)}
        </div>
        <div className="chips" role="group" aria-label="الاتجاه">
          {DIRS.map((d) => <button key={d.id} type="button" className="chip" aria-pressed={dir === d.id} onClick={() => setDir(d.id)}>{d.id === "all" ? "الكل" : DIRECTION_LABEL[d.id]}</button>)}
        </div>
        <div className="files-tools">
          <label className="files-sort"><span className="muted">الترتيب</span>
            <select className="select" value={sort} onChange={(e) => setSort(e.target.value as SortKey)} aria-label="ترتيب الملفات">
              {(Object.keys(SORT_LABEL) as SortKey[]).map((k) => <option key={k} value={k}>{SORT_LABEL[k]}</option>)}
            </select></label>
        </div>
      </div>

      <section aria-label="ملفات باشت" aria-live="polite" aria-busy={load.status === "loading"}>
        {load.status === "loading" ? <ListSkeleton rows={3} h={68} />
          : load.status === "error" ? (
            <div className="card card-pad stack" role="alert">
              <span>{load.code === "files_unavailable" ? "ملفات باشت غير متاحة الآن." : "تعذّر تحميل ملفات باشت."}</span>
              <button type="button" className="btn btn-sm" style={{ justifySelf: "start" }} onClick={() => setNonce((n) => n + 1)}><Icon name="repeat" size={16} />إعادة المحاولة</button>
            </div>
          ) : shown.length ? (
            <ul className="stack">
              {shown.map((f) => {
                const pv = f.available ? previewOf(f.kind) : null;
                return (
                  <li key={f.id} className="file" data-available={f.available ? undefined : "false"}>
                    <KindTile kind={f.kind} />
                    <span className="file-main">
                      <bdi className="name" dir="auto">{f.name}</bdi>
                      <small className="muted num">{KIND_LABEL[f.kind]} · {formatBytesAr(f.size)} · {formatTime(f.createdAt)} · {DIRECTION_LABEL[f.direction]}{f.available ? "" : " · غير متاح"}</small>
                      {f.staged && <small className="file-staged">لم تُرسل بعد · تُحذف تلقائيًا {f.expiresAt ? <time className="num" dateTime={new Date(f.expiresAt).toISOString()}>{formatTime(f.expiresAt)}</time> : "بعد 24 ساعة"}
                        <button type="button" className="btn-link" disabled={busyId === f.id} onClick={() => void remove(f)}>احذفه الآن</button></small>}
                    </span>
                    <span className="file-acts">
                      {pv && <button type="button" className="icon-btn sm" onClick={() => setPreview({ file: f, as: pv })} aria-label={"معاينة " + f.name}><Icon name="search" size={18} /></button>}
                      {f.available && <button type="button" className="icon-btn sm" disabled={busyId === f.id} onClick={() => void act(f, () => downloadServerFile(f.id, f.name), "", "تعذّر تنزيل الملف.")} aria-label={"تنزيل " + f.name}><Icon name="download" size={18} /></button>}
                      {f.available && <button type="button" className="icon-btn sm" disabled={busyId === f.id} onClick={() => void act(f, () => saveServerFile(f.id, f.name), "حُفظ على جهازك (ملفاتي)", "تعذّر الحفظ على جهازك.")} aria-label={"حفظ " + f.name + " على جهازك"}><Icon name="files" size={18} /></button>}
                      {f.thread && <button type="button" className="icon-btn sm" onClick={() => router.push(`/chat?c=${f.thread}`)} aria-label={"فتح المحادثة التي فيها " + f.name}><Icon name="chat" size={18} /></button>}
                      <button type="button" className="icon-btn sm" disabled={busyId === f.id} onClick={() => void remove(f)} aria-label={"حذف " + f.name + " من باشت"}><Icon name="trash" size={18} /></button>
                    </span>
                  </li>
                );
              })}
            </ul>
          ) : <div className="card"><Empty icon="files" title={items.length || q || group !== "all" || dir !== "all" ? "لا ملفات مطابقة" : "لا ملفات مع باشت بعد"}>
              {items.length || q ? "غيّر عبارة البحث أو التصفية." : "أرسل ملفًا إلى باشت من «+» في المحادثة: يظهر هنا."}</Empty></div>}
        {load.status === "ready" && next && (
          <button type="button" className="btn btn-sm files-more" disabled={more} onClick={() => void loadMore()}>{more ? <><span className="spinner" aria-hidden="true" />يحمّل…</> : "تحميل المزيد"}</button>
        )}
      </section>

      {usage && meter && (
        <div className="card card-pad stack" aria-label="مساحة ملفات باشت">
          <div className="row"><strong style={{ flex: 1 }}>مساحة ملفات باشت</strong>
            <small className="muted num">{usage.count.toLocaleString("en-US")} ملف · {formatBytesAr(usage.bytes)} من {formatBytesAr(LIBRARY_SOFT_BYTES)}</small></div>
          <div className="meter" data-tone={meter.tone} role="progressbar" aria-valuenow={meter.pct} aria-valuemin={0} aria-valuemax={100} aria-label="نسبة المساحة المستخدمة على الخادم"><i style={{ width: meter.pct + "%" }} /></div>
          {meter.tone !== "ok" && <small className={meter.tone === "danger" ? "files-warn danger" : "files-warn"} role="note">{meter.tone === "danger" ? "اقتربت مكتبة باشت من حدّها: احذف ملفات لا تحتاجها." : "تجاوزت مكتبة باشت 70% من حدّها المقترح."}</small>}
        </div>
      )}
      {!usage && quota && daily && ( /* the library's size when the status says it (files.usage); else the rolling 24 h upload quota */
        <div className="card card-pad stack" aria-label="الرفع اليومي">
          <div className="row"><strong style={{ flex: 1 }}>الرفع خلال 24 ساعة</strong>
            <small className="muted num">{formatBytesAr(quota.usedBytes)} من {formatBytesAr(quota.dailyBytes)}</small></div>
          <div className="meter" data-tone={daily.tone} role="progressbar" aria-valuenow={daily.pct} aria-valuemin={0} aria-valuemax={100} aria-label="نسبة الرفع اليومي المستخدمة"><i style={{ width: daily.pct + "%" }} /></div>
          {daily.tone !== "ok" && <small className={daily.tone === "danger" ? "files-warn danger" : "files-warn"} role="note">{daily.tone === "danger" ? "اقتربت من حد الرفع اليومي." : "استخدمت أكثر من 70% من حد الرفع اليومي."}</small>}
        </div>
      )}
      {preview && <FilePreviews text={preview.as === "text" ? { id: preview.file.id, name: preview.file.name, kind: preview.file.kind } : null}
        pdf={preview.as === "pdf" ? { id: "lib:" + preview.file.id, kind: "pdf", name: preview.file.name, mime: "application/pdf", src: fileHref(preview.file.id) } : null} onClose={() => setPreview(null)} />}
    </div>
  );
}
