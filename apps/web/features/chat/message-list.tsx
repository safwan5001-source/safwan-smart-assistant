"use client";
/**
 * B5 (P2-B5-6) the conversation's log and how it scrolls:
 * - follows new content (a streaming reply, a bubble, a picture) while the reader is at the bottom — a ResizeObserver, one write per
 *   change, no effect tied to the streaming text;
 * - keeps the reading position when older messages land above it or anything above it changes size (an anchor: the first message on
 *   screen and its offset; corrected before paint) — loading older messages never jumps (A12); no reliance on overflow-anchor;
 * - remembers where each conversation was read (memory) and returns there;
 * - loads older messages by itself near the top (D-B5-8), the button stays for the keyboard and VoiceOver;
 * - «أحدث الرسائل» at the start side with a count of new rows;
 * - the log is role=log WITHOUT live announcements (the streaming text is never read out); one hidden status region says what matters.
 * A search hit (B1) still scrolls to its message once (lib/chat-scroll nextScroll).
 */
import { forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import Icon from "@/components/icon";
import { anchorCorrection, countNew, prependedCount, focusKey, focusTarget, isAtBottom, jumpBehavior, jumpVisible, newFocusScroll, nextScroll, pickAnchor, positions, type Anchor } from "@/lib/chat-scroll";
import { EarlierButton, LaterButton } from "./chat-extras";

export type MessageListHandle = { toBottom: () => void };
export type MessageListProps = {
  /** The conversation on screen (its position is remembered under this key). */
  listKey: string;
  /** How many rows are drawn (new ones while the reader is away are counted). */
  rows: number;
  /** The conversation's messages are on screen (not the loading skeleton). */
  ready: boolean;
  /** A search hit to scroll to once (B1). */
  focusId: string | null; focusReq: number;
  hasEarlier: boolean; loadingOlder: boolean; onLoadEarlier: () => void;
  /** E2: a search window with rows BELOW it still to read (`later`): they load by themselves near the bottom (no jump to the end, no
   *  «new» count), a failure stops the automatic reads and the button below the log tries again; «أحدث الرسائل» then leaves the window. */
  hasLater?: boolean; loadingLater?: boolean; laterFailed?: boolean; onLoadLater?: () => void; onLatest?: () => void;
  /** A search window is on screen: rows landing at its end are not «new» (they were always there). */
  windowed?: boolean;
  /** What the hidden status region says (a reply started / ended …). */
  announce: string;
  children: ReactNode;
};

const reduced = () => typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;

const MessageList = forwardRef<MessageListHandle, MessageListProps>(function MessageList({ listKey, rows, ready, focusId, focusReq, hasEarlier, loadingOlder, onLoadEarlier, hasLater = false, loadingLater = false, laterFailed = false, onLoadLater, onLatest, windowed = false, announce, children }, ref) {
  const log = useRef<HTMLDivElement>(null);
  const inner = useRef<HTMLDivElement>(null);
  const top = useRef<HTMLDivElement>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const hasLaterRef = useRef(hasLater);
  hasLaterRef.current = hasLater;
  const windowedRef = useRef(windowed);
  windowedRef.current = windowed;
  const stick = useRef(true);
  const anchor = useRef<Anchor | null>(null);
  const keyRef = useRef(listKey);
  const restore = useRef<{ key: string; sawLoading: boolean; at: number } | null>(null);
  const userUp = useRef(false);
  /** The top sentinel is within the observer's margin now (its last report): read when upward scrolling becomes eligible (Codex P2). */
  const nearTop = useRef(false);
  const [jump, setJump] = useState(false);
  const [newRows, setNewRows] = useState(0);
  /** What the status region says now: the LATEST thing to say — a new announcement when the screen gives one, the jump's count
   *  when it is tapped. It empties after 4 s and nothing said before is put back (review I-5, m-1: «اكتمل رد باشت» was repeated). */
  const [said, setSaid] = useState("");
  const heard = useRef(announce); // the announcement already on screen when the list mounted is not said again
  useEffect(() => { if (announce === heard.current) return; heard.current = announce; setSaid(announce); }, [announce]);
  useEffect(() => { if (!said) return; const t = setTimeout(() => setSaid(""), 4000); return () => clearTimeout(t); }, [said]);
  const rowsRef = useRef(rows);
  const firstId = useRef<string | null>(null);

  const capture = useCallback(() => {
    const el = log.current; if (!el) return;
    const t = el.getBoundingClientRect().top;
    // perf: rows are in reading order — measure them only until the first one on screen (not all 300)
    const list: { id: string; top: number; bottom: number }[] = [];
    for (const a of el.querySelectorAll<HTMLElement>("article[id]")) { const r = a.getBoundingClientRect(); list.push({ id: a.id, top: r.top, bottom: r.bottom }); if (r.bottom > t + 1) break; }
    anchor.current = pickAnchor(list, t);
    positions.set(keyRef.current, { atBottom: stick.current, anchor: anchor.current });
  }, []);
  // one settle per frame (see below): every commit and every «go to the end» asks for it; it runs before that frame's paint
  const settleRef = useRef<() => void>(() => {});
  const frame = useRef(0);
  const schedule = useCallback(() => { if (!frame.current) frame.current = requestAnimationFrame(() => { frame.current = 0; settleRef.current(); }); }, []);
  const toBottom = useCallback((behavior: "instant" | "smooth" = "instant") => {
    const el = log.current; if (!el) return;
    stick.current = true; setNewRows((n) => (n ? 0 : n)); setJump((j) => (j ? false : j));
    if (behavior === "smooth") el.scrollTo({ top: el.scrollHeight, behavior }); else schedule(); // no forced layout inside a click
  }, [schedule]);
  useImperativeHandle(ref, () => ({ toBottom: () => toBottom() }), [toBottom]);

  /** After any change of the content: at the bottom → follow; otherwise → keep the anchor where it was. Runs before paint. */
  const settle = useCallback(() => {
    const el = log.current; if (!el) return;
    const r = restore.current;
    if (r && r.key === keyRef.current) {
      const want = positions.get(r.key);
      const a = want?.anchor ? document.getElementById(want.anchor.id) : null;
      if (want && !want.atBottom && a && el.contains(a)) {
        el.scrollTop += a.getBoundingClientRect().top - el.getBoundingClientRect().top - want.anchor!.offset;
        stick.current = false; restore.current = null; capture(); return;
      }
      if (!ready) r.sawLoading = true;
      else if (r.sawLoading || Date.now() - r.at > 3000 || !want || want.atBottom) { restore.current = null; stick.current = true; }
      else return; // the old conversation's rows may still be drawn for a moment: wait for this one's
    }
    if (stick.current) { el.scrollTop = el.scrollHeight; return; }
    const a = anchor.current;
    const node = a ? document.getElementById(a.id) : null;
    const d = anchorCorrection(a, node && el.contains(node) ? node.getBoundingClientRect().top : null, el.getBoundingClientRect().top);
    if (d) el.scrollTop += d;
  }, [ready, capture]);

  // a conversation switch: back to where it was read (or the end)
  useLayoutEffect(() => {
    keyRef.current = listKey;
    const p = positions.get(listKey);
    stick.current = !p || p.atBottom;
    anchor.current = p?.anchor ?? null;
    restore.current = { key: listKey, sawLoading: false, at: Date.now() };
    firstId.current = null;
    userUp.current = false; setNewRows(0); setJump(false); setSaid("");
    // never pending for long: past 3 s the reader's own scrolling counts again (a conversation that never shows its anchor)
    const t = setTimeout(() => { if (restore.current?.key === listKey) restore.current = null; }, 3000);
    return () => clearTimeout(t);
  }, [listKey]);
  // every commit (rows, a bubble, the live reply) — coalesced to ONE settle per frame, in requestAnimationFrame: still before that
  // frame's paint (no visible jump), but several commits of one frame (a poll, the model, the list) force layout once, not each time
  settleRef.current = settle;
  useLayoutEffect(() => { schedule(); });
  useEffect(() => () => { if (frame.current) cancelAnimationFrame(frame.current); }, []);
  useEffect(() => {
    const el = inner.current; if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => settle());
    ro.observe(el);
    if (log.current) ro.observe(log.current); // the log itself shrinks when the keyboard opens: the end stays in view
    return () => ro.disconnect();
  }, [settle]);
  // new rows while away: counted for «أحدث الرسائل»
  useEffect(() => {
    // engine rows only (verifier I-1): a device-local row («l-…», a quick command's reply) older than every loaded engine row would
    // stay first while an older ENGINE page lands below it, and that page was then counted as «new»
    const ids = [...(log.current?.querySelectorAll<HTMLElement>('article[id^="m-"]') ?? [])].map((a) => a.id);
    const before = prependedCount(ids, firstId.current); // an older page landed above: not «new»
    setNewRows((n) => (windowedRef.current ? 0 : countNew(n, rowsRef.current, rows, stick.current, before)));
    rowsRef.current = rows;
    firstId.current = ids[0] ?? null;
  }, [rows]);

  // B1: a search hit is scrolled to ONCE, as soon as its message is on screen (lib/chat-scroll)
  const focusScroll = useRef(newFocusScroll());
  useEffect(() => {
    const next = nextScroll(focusScroll.current, focusKey(focusId ?? null, focusReq), (k) => !!document.getElementById("m-" + focusTarget(k)), stick.current);
    if (next?.to === "focus") { stick.current = false; restore.current = null; document.getElementById("m-" + focusTarget(next.id))?.scrollIntoView({ block: "center" }); capture(); }
    // a cleared focus («العودة إلى الأحدث», a send) returns to the end; a reader already following needs nothing here — the frame's
    // settle keeps the end in view (perf: no forced layout and no extra render on every new row)
    else if (next?.to === "bottom" && !restore.current && !stick.current) toBottom();
  }, [rows, listKey, focusId, focusReq]); // eslint-disable-line react-hooks/exhaustive-deps

  // D-B5-8: older messages load by themselves near the top, once the reader has scrolled up there
  useEffect(() => {
    const el = top.current, root = log.current;
    if (!el || !root || typeof IntersectionObserver === "undefined" || !hasEarlier) return;
    const io = new IntersectionObserver((es) => { nearTop.current = es.some((e) => e.isIntersecting); if (nearTop.current && userUp.current && ready && !loadingOlder) onLoadEarlier(); },
      { root, rootMargin: "600px 0px 0px 0px" });
    io.observe(el);
    return () => io.disconnect();
  }, [hasEarlier, ready, loadingOlder, onLoadEarlier]);

  // E2: rows below a search window load by themselves near the bottom (the same margin as the top). The log never FOLLOWS them (stick is
  // off while some are still to come), so the reading position stays put; a failed read is not retried by itself (laterFailed)
  useEffect(() => {
    const el = bottom.current, root = log.current;
    if (!el || !root || typeof IntersectionObserver === "undefined" || !hasLater || laterFailed || !onLoadLater) return;
    const io = new IntersectionObserver((es) => { if (es.some((e) => e.isIntersecting) && ready && !loadingLater && !restore.current) onLoadLater(); },
      { root, rootMargin: "0px 0px 600px 0px" });
    io.observe(el);
    return () => io.disconnect();
  }, [hasLater, laterFailed, ready, loadingLater, onLoadLater, rows]);

  const onScroll = () => {
    const el = log.current; if (!el) return;
    // while a conversation is being put back where it was read, scroll events come from the switch itself (rows swapping, the
    // browser clamping): they must not overwrite the remembered position
    if (restore.current) return;
    const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
    stick.current = isAtBottom(el.scrollHeight, el.scrollTop, el.clientHeight) && !hasLaterRef.current; // not «at the end» while rows below are still to come
    const wasUp = userUp.current;
    if (!stick.current) userUp.current = true;
    // Codex P2: a conversation that opened with the top already within the margin (a position restored near the top) got its only
    // observer report before scrolling up made loading eligible; the sentinel's state is read now instead of waiting for a change
    if (!wasUp && userUp.current && nearTop.current && hasEarlier && ready && !loadingOlder) onLoadEarlier();
    if (stick.current && newRows) setNewRows(0);
    setJump(jumpVisible(gap, el.clientHeight, stick.current ? 0 : newRows));
    capture();
  };
  useEffect(() => { const el = log.current; if (el && !stick.current) setJump(jumpVisible(el.scrollHeight - el.scrollTop - el.clientHeight, el.clientHeight, newRows)); }, [newRows]);

  const goLatest = () => {
    const el = log.current; if (!el) return;
    if (hasLaterRef.current && onLatest) { onLatest(); return; } // a search window with rows below: the newest message is not in it — leave it
    const n = newRows;
    toBottom(jumpBehavior(el.scrollHeight - el.scrollTop - el.clientHeight, el.clientHeight, reduced()));
    if (n) setSaid(n === 1 ? "رسالة جديدة واحدة" : `${n} رسائل جديدة`);
  };

  return (
    <>
      <div className="chat-log" ref={log} onScroll={onScroll} role="log" aria-live="off" aria-label="رسائل المحادثة">
        <div ref={top} className="log-top" aria-hidden="true" />
        {hasEarlier && ready && <EarlierButton onClick={onLoadEarlier} busy={loadingOlder} />}
        <div ref={inner} className="log-inner">{children}</div>
        {hasLater && ready && <LaterButton onClick={() => onLoadLater?.()} busy={loadingLater} failed={laterFailed} />}
        <div ref={bottom} className="log-bottom" aria-hidden="true" />
      </div>
      <div className="jump-dock">
        {jump && (
          <button type="button" className="chat-jump" onClick={goLatest} aria-label={newRows ? `أحدث الرسائل، ${newRows} جديدة` : "أحدث الرسائل"}>
            <Icon name="arrow-down" size={20} />{newRows > 0 && <span className="jump-count num" aria-hidden="true">{newRows > 99 ? "99+" : newRows}</span>}
          </button>
        )}
      </div>
      <div className="sr-only" role="status">{said}</div>
    </>
  );
});
export default MessageList;
