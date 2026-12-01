"use client";
/**
 * B6-3: the global search over the owner's conversations (behind the `search_v2` capability): app conversations, BASHT's main session
 * and the owner's own WhatsApp chat — searched on the server, through the BFF (POST body, never a URL).
 *
 * States: idle (under 2 letters) · searching · results · none · indexing («جاري الفهرسة») · truncated («النتائج مقتطعة») · error with retry.
 * Each result: source badge, who wrote it, how long ago, and the snippet with the match marked — React elements only (a snippet is
 * text from a conversation: never HTML). The count is read out politely (aria-live) when a search ends.
 * Arabic RTL, 44 px targets, the app's tokens only. What a hit OPENS is the container's business (`onOpen`): lib/global-search `hitHref`.
 */
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import Icon from "@/components/icon";
import { formatTime } from "@/lib/format";
import { highlightPieces } from "@/lib/arabic-search";
import { hitHref } from "@/lib/search-open";
import { ThreadError, threadsClient, type GlobalHit, type GlobalSearchResult, type ThreadsClient } from "@/lib/basht-threads";
import {
  CHIP_DEBOUNCE_MS, DATE_CHIPS, DEBOUNCE_MS, fromMsOf, MIN_QUERY, relativeTime, resultCountText, retryDelayMs, SEARCH_TEXT, SOURCE_CHIPS, SOURCE_LABEL, sourcesOf, type DateChip, type SourceChip,
  FILES_TEXT, TYPE_CHIPS, typesOf, type TypeChip,
} from "@/lib/global-search";
import { KIND_LABEL, type FileHit } from "@/lib/basht-files";
import "./global-search.css";

/** `text` with the parts that match `query` in <mark> (the same Arabic folding as the API; see lib/arabic-search). */
export function Highlight({ text, query }: { text: string; query: string }) {
  const pieces = highlightPieces(text, query);
  return <>{pieces.map((p, i) => (p.match ? <mark key={i}>{p.text}</mark> : <Fragment key={i}>{p.text}</Fragment>))}</>;
}

export function HitRow({ hit, query, now, onOpen }: { hit: GlobalHit; query: string; now: number; onOpen: (h: GlobalHit, href: string) => void }) {
  const rel = relativeTime(hit.at, now);
  const when = hit.at > 0 ? (rel ?? formatTime(hit.at)) : "";
  return (
    <li className="gs-item">
      <button type="button" className="gs-hit" data-source={hit.source} onClick={() => onOpen(hit, hitHref(hit))}>
        <span className="gs-meta">
          <span className={"badge gs-badge " + (hit.source === "app" ? "accent" : hit.source === "whatsapp_owner" ? "ok" : "info")}>{SOURCE_LABEL[hit.source]}</span>
          <span className="gs-who">{hit.role === "assistant" ? SEARCH_TEXT.basht : SEARCH_TEXT.you}</span>
          {when && <time className="gs-when num" dateTime={new Date(hit.at).toISOString()}>{when}</time>}
        </span>
        <span className="gs-snippet" dir="auto"><Highlight text={hit.snippet} query={query} /></span>
      </button>
    </li>
  );
}

/** B7: one file found by its name (never its content): opens the «مع باشت» library on it. */
export function FileHitRow({ hit, query, now, onOpen }: { hit: FileHit; query: string; now: number; onOpen: (h: FileHit) => void }) {
  const rel = relativeTime(hit.at, now);
  const when = hit.at > 0 ? (rel ?? formatTime(hit.at)) : "";
  return (
    <li className="gs-item">
      <button type="button" className="gs-hit" data-type="file" onClick={() => onOpen(hit)} aria-label={`${hit.name}، ${KIND_LABEL[hit.kind]}. ${FILES_TEXT.openFile}`}>
        <span className="gs-meta">
          <span className="badge gs-badge warn">{FILES_TEXT.files}</span>
          <span className="gs-who">{KIND_LABEL[hit.kind]}</span>
          {when && <time className="gs-when num" dateTime={new Date(hit.at).toISOString()}>{when}</time>}
        </span>
        <span className="gs-snippet" dir="auto"><Icon name="file" size={15} /> <Highlight text={hit.name} query={query} /></span>
      </button>
    </li>
  );
}

type View = { kind: "idle" } | { kind: "searching" } | { kind: "done"; r: GlobalSearchResult; q: string; at: number } | { kind: "error" } | { kind: "limited"; retrying: boolean };

/** `disabled`: the capability went away (an outage of the engine, a flag switched off): the box stays where it is, switched off, and
 *  nothing is asked until it is back. */
type Props = { /** `href`: where the hit opens (lib/search-open hitHref) */
  onOpen: (h: GlobalHit, href: string) => void; client?: Pick<ThreadsClient, "searchAll">; now?: () => number; autoFocus?: boolean; disabled?: boolean;
  /** B7 (files_v1): offer «ملفات» (files by name) and open a file hit with this; absent = the search exactly as before. */
  onOpenFile?: (h: FileHit) => void };
export default function GlobalSearch({ onOpen, client = threadsClient, now = Date.now, autoFocus = false, disabled = false, onOpenFile }: Props) {
  const filesOn = !!onOpenFile;
  const [type, setType] = useState<TypeChip>("all");
  const [q, setQ] = useState("");
  const [source, setSource] = useState<SourceChip>("all");
  const [date, setDate] = useState<DateChip>("all");
  const [view, setView] = useState<View>({ kind: "idle" });
  const [nonce, setNonce] = useState(0);
  const seq = useRef(0);
  const ctl = useRef<AbortController | null>(null);
  const prev = useRef({ q: "", nonce: 0 });
  const retryTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const query = q.trim();

  // At most ONE search in flight: a new one (and a pending automatic retry) replaces the older, whose request is aborted — the abort
  // reaches the API through the BFF, so an abandoned search stops costing engine calls.
  const run = useCallback((text: string, src: SourceChip, dt: DateChip, tp: TypeChip, retried = false) => {
    ctl.current?.abort();
    clearTimeout(retryTimer.current);
    const mine = ++seq.current;
    const c = new AbortController();
    ctl.current = c;
    setView({ kind: "searching" });
    const at = now();
    const from = fromMsOf(dt, at);
    const types = filesOn ? typesOf(tp) : undefined;
    client.searchAll({ q: text, ...(sourcesOf(src) ? { sources: sourcesOf(src) } : {}), ...(from !== undefined ? { fromMs: from } : {}), ...(types ? { types } : {}) }, c.signal).then(
      (r) => { if (mine === seq.current) setView({ kind: "done", r, q: text, at }); },
      (e: unknown) => {
        if (mine !== seq.current || c.signal.aborted) return;
        if (e instanceof ThreadError && e.httpStatus === 429) {
          // too many searches: a quiet note, and ONE automatic retry after the server's Retry-After (60 s at most); then it is the owner's call
          setView({ kind: "limited", retrying: !retried });
          if (!retried) retryTimer.current = setTimeout(() => { if (mine === seq.current) run(text, src, dt, tp, true); }, retryDelayMs(e.retryAfterS));
          return;
        }
        setView({ kind: "error" });
      },
    );
  }, [client, now, filesOn]);

  // typing waits for a pause; a chip waits for a shorter one, and a second tap before it ends REPLACES the first (7 quick taps = 1 request);
  // «أعد المحاولة» searches at once. A newer search always replaces an older one (stale answers are dropped).
  useEffect(() => {
    const typing = prev.current.q !== query, retry = prev.current.nonce !== nonce;
    prev.current = { q: query, nonce };
    if (disabled || query.length < MIN_QUERY) { ctl.current?.abort(); clearTimeout(retryTimer.current); seq.current++; setView({ kind: "idle" }); return; }
    const t = setTimeout(() => run(query, source, date, type), retry ? 0 : typing ? DEBOUNCE_MS : CHIP_DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [query, source, date, type, nonce, run, disabled]);
  useEffect(() => () => { ctl.current?.abort(); clearTimeout(retryTimer.current); }, []);

  const done = view.kind === "done" ? view : null;
  const hits = done?.r.results ?? [];
  const fileHits = done?.r.files ?? [];
  const total = hits.length + fileHits.length;
  const announce = view.kind === "searching" ? SEARCH_TEXT.searching : view.kind === "error" ? SEARCH_TEXT.error : view.kind === "limited" ? SEARCH_TEXT.limited
    : done ? (done.r.indexing && !total ? SEARCH_TEXT.indexing : total ? resultCountText(total, done.r.truncated) : SEARCH_TEXT.empty) : "";

  return (
    <div className="gs">
      <div className="search">
        <Icon name="search" size={20} />
        <input className="input gs-input" type="search" enterKeyHint="search" autoComplete="off" autoCorrect="off" spellCheck={false} autoFocus={autoFocus}
          aria-label={SEARCH_TEXT.input} placeholder={SEARCH_TEXT.input} value={q} disabled={disabled} onChange={(e) => setQ(e.target.value)} />
      </div>
      <div className="chips gs-chips" role="group" aria-label={SEARCH_TEXT.sources}>
        {SOURCE_CHIPS.map((c) => <button key={c.id} type="button" className="chip gs-chip" aria-pressed={source === c.id} disabled={disabled} onClick={() => setSource(c.id)}>{c.label}</button>)}
      </div>
      {filesOn && (
        <div className="chips gs-chips" role="group" aria-label={FILES_TEXT.types}>
          {TYPE_CHIPS.map((c) => <button key={c.id} type="button" className="chip gs-chip" aria-pressed={type === c.id} disabled={disabled} onClick={() => setType(c.id)}>{c.label}</button>)}
        </div>
      )}
      <div className="chips gs-chips" role="group" aria-label={SEARCH_TEXT.dates}>
        {DATE_CHIPS.map((c) => <button key={c.id} type="button" className="chip gs-chip" aria-pressed={date === c.id} disabled={disabled} onClick={() => setDate(c.id)}>{c.label}</button>)}
      </div>

      {/* the one polite status line: the count when a search ends, «يبحث…», the error (never read twice) */}
      <p className="sr-only" role="status" aria-live="polite" data-testid="gs-status">{announce}</p>

      {disabled && <p className="muted gs-note" data-state="disabled">البحث غير متاح الآن؛ يعود تلقائيًا.</p>}
      {view.kind === "idle" && !disabled && <p className="muted gs-note">{SEARCH_TEXT.idle}</p>}
      {view.kind === "limited" && (
        <div className="gs-state" data-state="limited" role="note">
          <strong>{SEARCH_TEXT.limited}</strong>
          {view.retrying && <p className="muted">{SEARCH_TEXT.limitedRetrying}</p>}
          <button type="button" className="btn btn-sm" onClick={() => setNonce((n) => n + 1)}><Icon name="repeat" size={16} />{SEARCH_TEXT.retry}</button>
        </div>
      )}
      {view.kind === "searching" && <p className="muted gs-note" aria-hidden="true"><span className="spinner" /> {SEARCH_TEXT.searching}</p>}
      {view.kind === "error" && (
        <div className="gs-state" data-state="error">
          <p>{SEARCH_TEXT.error}</p>
          <button type="button" className="btn btn-sm" onClick={() => setNonce((n) => n + 1)}><Icon name="repeat" size={16} />{SEARCH_TEXT.retry}</button>
        </div>
      )}
      {done && (
        <div className="gs-results" aria-busy={false}>
          {done.r.indexing && (
            <div className="gs-state" data-state="indexing" role="note">
              <strong>{SEARCH_TEXT.indexing}</strong>
              <p className="muted">{SEARCH_TEXT.indexingHint}</p>
              <button type="button" className="btn btn-sm" onClick={() => setNonce((n) => n + 1)}><Icon name="repeat" size={16} />{SEARCH_TEXT.retry}</button>
            </div>
          )}
          {!total && !done.r.indexing && (
            <div className="gs-state" data-state="empty"><strong>{SEARCH_TEXT.empty}</strong><p className="muted">{SEARCH_TEXT.emptyHint}</p></div>
          )}
          {fileHits.length > 0 && onOpenFile && (
            <ul className="gs-list" aria-label={FILES_TEXT.files}>
              {fileHits.map((h) => <FileHitRow key={"f" + h.fileId} hit={h} query={done.q} now={done.at} onOpen={onOpenFile} />)}
            </ul>
          )}
          {hits.length > 0 && (
            <>
              <p className="gs-count muted num" aria-hidden="true">{resultCountText(total, done.r.truncated)}</p>
              <ul className="gs-list" aria-label={SEARCH_TEXT.results}>
                {hits.map((h) => <HitRow key={h.source + (h.tid ?? "") + h.messageId} hit={h} query={done.q} now={done.at} onOpen={onOpen} />)}
              </ul>
            </>
          )}
          {done.r.truncated && (
            <div className="gs-state" data-state="truncated" role="note"><strong>{SEARCH_TEXT.truncated}</strong><p className="muted">{SEARCH_TEXT.truncatedHint}</p></div>
          )}
        </div>
      )}
      <small className="muted gs-scope">{SEARCH_TEXT.scope}</small>
    </div>
  );
}
