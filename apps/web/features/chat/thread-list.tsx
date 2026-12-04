"use client";
/**
 * B4 (P2-B4-4): the independent conversations — the list (create, switch, rename, pin, archive, delete = hide, «المحذوفة مؤخرًا» with
 * restore), and the pieces of the conversation screen that belong to them: the first-time card, the auto-archived banner, the
 * «باشت يرد في محادثة أخرى» line, and the bubbles of a message whose fate needs the owner (unknown / interrupted / not sent).
 * Shown ONLY when the engine offers independent conversations (features/chat/chat-screen decides); the legacy UI is untouched.
 * Wording: plan v2.2 §12. Arabic RTL, mobile first (44 px targets), the app's tokens only.
 */
import { useEffect, useRef, useState } from "react";
import Icon from "@/components/icon";
import { useDialogs } from "@/components/dialogs";
import { Empty, ListSkeleton, Notice } from "@/components/ui";
import { formatTime } from "@/lib/format";
import { canSendNever, canSendNow, LEGACY_TID, LEGACY_TITLE, MAX_PINS, PIN_LIMIT_TEXT, RESUMED_TAG, SEND_BUBBLE_TEXT, threadErrorText, type BashtThread, type PendingSend, type ThreadTab } from "@/lib/basht-threads";
import type { ThreadListApi } from "./use-thread-list";

const TABS: { id: ThreadTab; label: string }[] = [{ id: "active", label: "النشطة" }, { id: "archived", label: "المؤرشفة" }, { id: "hidden", label: "المحذوفة مؤخرًا" }];
export const THREAD_TEXT = {
  intro: "محادثتك السابقة محفوظة كاملة كـ«المحادثة الأساسية». كل محادثة جديدة بسياقها الخاص. شخصية باشت وذاكرته المعتمدة مشتركة، وتعديل الذاكرة يظهر في المحادثات الجديدة. باشت يستطيع قراءة محادثة أخرى إن طلبت منه ذلك صراحة",
  autoArchived: "أُرشفت هذه المحادثة تلقائيًا بعد فترة دون نشاط.",
  ownerArchived: "هذه المحادثة مؤرشفة. الإرسال متوقف حتى تلغي الأرشفة.",
  restore: "استعادة", unarchive: "إلغاء الأرشفة",
  busyIn: (title: string) => `باشت يرد الآن في «${title}»`, busyOther: "باشت يرد في محادثة أخرى", open: "فتحها",
  legacyTag: "الأساسية", newThread: "محادثة جديدة", resetContext: "إعادة ضبط السياق",
  emptyArchived: "لا محادثات مؤرشفة", emptyHidden: "لا محادثات محذوفة مؤخرًا",
  hiddenHint: "المحادثة المحذوفة تبقى هنا ويمكنك استعادتها؛ لا يُحذف شيء من سجل باشت.",
  hiddenOpened: "حُذفت هذه المحادثة. يمكنك استعادتها من «المحذوفة مؤخرًا».",
} as const;
const INTRO_KEY = "basht.threads.intro.v1";
const readIntro = (): boolean => { try { return localStorage.getItem(INTRO_KEY) === "seen"; } catch { return false; } };
const writeIntro = () => { try { localStorage.setItem(INTRO_KEY, "seen"); } catch { /* shown again next time: harmless */ } };

/** The card shown the first time independent conversations appear (once per device). */
export function ThreadIntroCard() {
  const [seen, setSeen] = useState(true);
  useEffect(() => { setSeen(readIntro()); }, []);
  if (seen) return null;
  return (
    <div className="thread-intro" role="note" aria-label="عن المحادثات المستقلة">
      <Icon name="info" size={18} />
      <p>{THREAD_TEXT.intro}</p>
      <button type="button" className="btn btn-sm" onClick={() => { writeIntro(); setSeen(true); }}>فهمت</button>
    </div>
  );
}

type Props = {
  list: ThreadListApi; openTid: string; onOpen: (tid: string) => void;
  /** The legacy conversation's «إعادة ضبط السياق» (after the owner confirmed). Returns an error text or null. */
  onResetLegacy: () => Promise<string | null>;
  runningIn: string | null; disabled?: boolean;
  /** false inside the phone's sheet, which has its own «المحادثات» title. */
  heading?: boolean;
  /** A note from outside the list (e.g. «حُذفت هذه المحادثة…» for a ?c= link to a deleted conversation). */
  notice?: string;
  onDismissNotice?: () => void;
};

export default function ThreadList({ list, openTid, onOpen, onResetLegacy, runningIn, disabled, heading = true, notice = "", onDismissNotice }: Props) {
  const { confirm, prompt, toast } = useDialogs();
  const [menu, setMenu] = useState<string | null>(null);
  // a refusal is shown IN the list too: on a phone the list is a modal sheet, above the page's toasts
  const [msg, setMsg] = useState("");
  const rows = list.lists[list.tab];
  const fail = (e: unknown) => { const t = e instanceof Error ? e.message : threadErrorText("unavailable"); setMsg(t); toast(t, "error"); };

  const create = async () => {
    setMsg("");
    try { const t = await list.create(); onOpen(t.tid); toast("بدأت محادثة جديدة"); } catch (e) { fail(e); }
  };
  const rename = async (t: BashtThread) => {
    const title = await prompt({ title: "إعادة تسمية المحادثة", label: "الاسم", initial: t.title, maxLength: 80 });
    if (title && title.trim() && title.trim() !== t.title) { try { await list.rename(t, title.trim()); } catch (e) { fail(e); } }
  };
  const pin = async (t: BashtThread) => {
    if (!t.pinned && list.pinnedCount >= MAX_PINS) { setMsg(PIN_LIMIT_TEXT); toast(PIN_LIMIT_TEXT, "error"); return; }
    try { await list.pin(t, !t.pinned); toast(t.pinned ? "أُلغي التثبيت" : "ثُبّتت المحادثة"); } catch (e) { fail(e); }
  };
  const archive = async (t: BashtThread) => {
    try { await list.archive(t, !t.archived); toast(t.archived ? "أُلغيت الأرشفة" : "أُرشفت المحادثة"); if (!t.archived && t.tid === openTid) onOpen(LEGACY_TID); } catch (e) { fail(e); }
  };
  const hide = async (t: BashtThread) => {
    if (!(await confirm({ title: "حذف المحادثة؟", message: `تنتقل «${t.title}» إلى «المحذوفة مؤخرًا» ويمكنك استعادتها. لا يُحذف شيء من سجل باشت.`, confirmLabel: "حذف", tone: "danger" }))) return;
    try { await list.hide(t, true); toast("نُقلت إلى «المحذوفة مؤخرًا»"); if (t.tid === openTid) onOpen(LEGACY_TID); } catch (e) { fail(e); }
  };
  const unhide = async (t: BashtThread) => {
    try { await list.hide(t, false); toast("استُعيدت المحادثة"); } catch (e) { fail(e); }
  };
  const reset = async () => {
    if (!(await confirm({ title: "إعادة ضبط سياق المحادثة الأساسية؟", message: "يبدأ باشت سياقًا جديدًا في المحادثة الأساسية. لا يُحذف شيء: الرسائل السابقة تبقى قابلة للقراءة أعلى الخط الفاصل.", confirmLabel: THREAD_TEXT.resetContext }))) return;
    const e = await onResetLegacy();
    toast(e ?? "بدأ سياق جديد في المحادثة الأساسية", e ? "error" : "ok");
  };

  return (
    <div className="thread-list stack">
      <div className="thread-list-head">
        {heading ? <h2>المحادثات</h2> : <span className="grow" />}
        <button type="button" className="btn btn-sm btn-primary" disabled={disabled || list.busy} onClick={() => void create()}><Icon name="plus" size={16} />{THREAD_TEXT.newThread}</button>
      </div>
      <ThreadIntroCard />
      <div className="seg" role="group" aria-label="قوائم المحادثات">
        {TABS.map((t) => <button key={t.id} type="button" aria-pressed={list.tab === t.id} onClick={() => { setMenu(null); list.setTab(t.id); }}>{t.label}</button>)}
      </div>
      {list.error && list.available !== false && <Notice tone="warn" role="status">{list.error}</Notice>}
      {(msg || notice) && (
        <div className="thread-msg" role="alert">
          <Notice tone="warn">{msg || notice}</Notice>
          <button type="button" className="icon-btn sm" onClick={() => { if (msg) setMsg(""); else onDismissNotice?.(); }} aria-label="إخفاء الرسالة"><Icon name="close" size={16} /></button>
        </div>
      )}
      {list.tab === "hidden" && <small className="muted thread-hint">{THREAD_TEXT.hiddenHint}</small>}
      {rows === null ? <ListSkeleton rows={3} h={52} /> : rows.length === 0 ? (
        <Empty icon={list.tab === "hidden" ? "trash" : list.tab === "archived" ? "archive" : "chat"} title={list.tab === "hidden" ? THREAD_TEXT.emptyHidden : list.tab === "archived" ? THREAD_TEXT.emptyArchived : "لا محادثات بعد"} />
      ) : (
        <ul className="threads thread-rows" aria-label={TABS.find((x) => x.id === list.tab)!.label}>
          {rows.map((t) => {
            const eng = list.engine[t.tid];
            const autoArchived = !!eng && !eng.unknown && eng.archived;
            const running = runningIn === t.tid || (!!eng && !eng.unknown && eng.hasActiveRun);
            // B6-4 (read_state): activity the owner has not read — a dot and a bolder title; never on the conversation that is open
            const unread = !t.hidden && t.tid !== openTid && list.isUnread(t);
            const sub = t.hidden ? `حُذفت ${t.hiddenAt ? formatTime(t.hiddenAt) : ""}` : autoArchived ? "مؤرشفة تلقائيًا" : running ? "باشت يرد الآن…" : t.lastActivityAt ? formatTime(t.lastActivityAt) : "";
            return (
              <li key={t.tid} className={"thread-item" + (t.pinned ? " pinned" : "") + (unread ? " unread" : "")} data-unread={unread ? "true" : undefined} aria-current={!t.hidden && t.tid === openTid ? "true" : undefined} data-tid={t.tid}>
                <button type="button" className="thread-open" disabled={t.hidden} onClick={() => { setMenu(null); onOpen(t.tid); }}>
                  <strong>{unread && <i className="thread-dot" aria-hidden="true" />}<bdi>{t.title}</bdi></strong>
                  <small className="thread-sub">
                    {unread && <span className="sr-only">غير مقروءة. </span>}
                    {t.pinned && <span className="thread-pin"><Icon name="pin" size={13} /><span className="sr-only">مثبّتة</span></span>}
                    {t.legacy && t.title !== LEGACY_TITLE && <span className="thread-tag">{THREAD_TEXT.legacyTag}</span>}
                    {running && <span className="thread-live" aria-hidden="true" />}
                    <span className="num">{sub}</span>
                  </small>
                </button>
                {t.hidden ? (
                  <button type="button" className="btn btn-sm" onClick={() => void unhide(t)} aria-label={`استعادة ${t.title}`}>{THREAD_TEXT.restore}</button>
                ) : (
                  <span className="thread-menu-wrap">
                    <button type="button" id={`thread-menu-${t.tid}`} className="icon-btn sm" aria-haspopup="menu" aria-expanded={menu === t.tid} aria-label={`خيارات ${t.title}`} onClick={() => { setMsg(""); setMenu((m) => (m === t.tid ? null : t.tid)); }}><Icon name="more" size={18} /></button>
                    {menu === t.tid && (
                      <ThreadMenu triggerId={`thread-menu-${t.tid}`} onClose={() => setMenu(null)} items={[
                        { label: "إعادة تسمية", icon: "edit", run: () => rename(t) },
                        ...(!t.archived ? [{ label: t.pinned ? "إلغاء التثبيت" : "تثبيت", icon: "pin" as const, run: () => pin(t) }] : []),
                        { label: t.archived ? THREAD_TEXT.unarchive : "أرشفة", icon: "archive", run: () => archive(t) },
                        ...(autoArchived ? [{ label: THREAD_TEXT.restore, icon: "repeat" as const, run: async () => { try { await list.restoreEngine(t.tid); toast("استُعيدت المحادثة"); } catch (e) { fail(e); } } }] : []),
                        // the legacy conversation: never deleted; its context is reset from HERE only, after a confirmation
                        ...(t.legacy ? [{ label: THREAD_TEXT.resetContext, icon: "repeat" as const, run: reset }] : [{ label: "حذف", icon: "trash" as const, danger: true, run: () => hide(t) }]),
                      ]} />
                    )}
                  </span>
                )}
              </li>
            );
          })}
          {list.hasMore(list.tab) && <li><button type="button" className="btn btn-sm" onClick={() => void list.more(list.tab)}>عرض المزيد</button></li>}
        </ul>
      )}
    </div>
  );
}

type MenuItem = { label: string; icon: "edit" | "pin" | "archive" | "trash" | "repeat"; run: () => unknown; danger?: boolean };
/** The row menu (review m6): focus moves into it, ↑/↓/Home/End move between its items, Escape (or Tab) closes it and gives the focus
 *  back to its «⋯» button; a tap outside closes it. Escape never closes the sheet around the list. */
export function ThreadMenu({ items, onClose, triggerId }: { items: MenuItem[]; onClose: () => void; triggerId: string }) {
  const box = useRef<HTMLDivElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => {
    box.current?.querySelector<HTMLButtonElement>("[role=menuitem]")?.focus();
    const back = () => { close.current(); document.getElementById(triggerId)?.focus(); };
    const out = (e: PointerEvent) => { if (box.current && !box.current.contains(e.target as Node) && !(e.target as HTMLElement).closest?.("[aria-haspopup=menu]")) close.current(); };
    const key = (e: KeyboardEvent) => {
      if (!box.current) return;
      const all = [...box.current.querySelectorAll<HTMLButtonElement>("[role=menuitem]")];
      const at = all.indexOf(document.activeElement as HTMLButtonElement);
      const to = (i: number) => { e.preventDefault(); all[(i + all.length) % all.length]?.focus(); };
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); back(); }
      else if (e.key === "Tab") back();
      else if (e.key === "ArrowDown") to(at + 1);
      else if (e.key === "ArrowUp") to(at < 0 ? -1 : at - 1);
      else if (e.key === "Home") to(0);
      else if (e.key === "End") to(-1);
    };
    document.addEventListener("pointerdown", out);
    document.addEventListener("keydown", key, true);
    return () => { document.removeEventListener("pointerdown", out); document.removeEventListener("keydown", key, true); };
  }, [triggerId]);
  return (
    <div ref={box} className="thread-menu" role="menu" aria-labelledby={triggerId}>
      {items.map((it) => (
        <button key={it.label} type="button" role="menuitem" tabIndex={-1} className={it.danger ? "danger" : undefined}
          onClick={() => { close.current(); document.getElementById(triggerId)?.focus(); void it.run(); }}>
          <Icon name={it.icon} size={17} />{it.label}
        </button>
      ))}
    </div>
  );
}

/** «أُرشفت هذه المحادثة تلقائيًا… · استعادة» (the engine archived it after 30 days idle), or the owner's own archive. Sending waits. */
export function ArchivedBanner({ kind, onRestore, busy }: { kind: "auto" | "owner"; onRestore: () => void; busy?: boolean }) {
  return (
    <div className="thread-banner" role="status">
      <Icon name="archive" size={18} />
      <span>{kind === "auto" ? THREAD_TEXT.autoArchived : THREAD_TEXT.ownerArchived}</span>
      <button type="button" className="btn btn-sm" disabled={busy} onClick={onRestore}>{kind === "auto" ? THREAD_TEXT.restore : THREAD_TEXT.unarchive}</button>
    </div>
  );
}

/** «باشت يرد الآن في «…» · فتحها» — or, for a conversation that is not one of the owner's visible ones, «باشت يرد في محادثة أخرى». */
export function BusyElsewhere({ title, onOpen, onDismiss }: { title: string | null; onOpen?: () => void; onDismiss: () => void }) {
  return (
    <div className="thread-busy" role="status">
      <span className="thread-live" aria-hidden="true" />
      <span className="grow">{title ? THREAD_TEXT.busyIn(title) : THREAD_TEXT.busyOther}</span>
      {title && onOpen && <button type="button" className="btn-link" onClick={onOpen}>{THREAD_TEXT.open}</button>}
      <button type="button" className="icon-btn sm" onClick={onDismiss} aria-label="إخفاء"><Icon name="close" size={16} /></button>
    </div>
  );
}

/** The small tag over the reply the engine continued after a restart (plan §4.2). */
export const ResumedTag = () => <span className="resumed-tag"><Icon name="repeat" size={13} />{RESUMED_TAG}</span>;

/**
 * A message whose fate is not settled: «لم نتأكد هل وصلت الرسالة» (unknown), the interrupted run, or one a later read showed was not
 * sent. Buttons: «عرض المحادثة» (re-read), «أرسل الآن» (the API's resend route, only inside its window and rules), «تجاهل», and —
 * whenever «أرسل الآن» is not offered — «انسخ النص إلى المسودة». Nothing here is ever automatic.
 */
export function PendingSendBubble({ p, now, onView, onSendNow, onIgnore, onCopy, busy, acting }: { p: PendingSend; now: number; onView: () => void; onSendNow: () => void; onIgnore: () => void; onCopy: () => void; busy?: boolean;
  /** An owner action on this bubble is in flight: its buttons wait (review m2). */
  acting?: boolean }) {
  // a send the API PROVED it never recorded (404 no_send) can go again with the same id; an interrupted run never offers «أرسل الآن»;
  // a bubble read back after a reload has no text on this device: it cannot be resent or copied, only viewed or ignored
  const sendable = canSendNever(p) || canSendNow(p, now);
  const text = p.state === "interrupted" ? SEND_BUBBLE_TEXT.interrupted : p.state === "rejected" ? SEND_BUBBLE_TEXT.rejected : SEND_BUBBLE_TEXT.unknown;
  return (
    <article className={"bubble user send-pending " + p.state} data-send={p.clientMsgId} aria-label={text}>
      <h2 className="sr-only">أنت، {formatTime(p.createdAt)}</h2>
      <span className="send-pending-text">{p.text || <span className="muted">{SEND_BUBBLE_TEXT.noText}</span>}{p.images.length ? <small className="muted"> · {p.images.length} صورة</small> : null}{p.files?.length ? <small className="muted"> · {p.files.length === 1 ? "ملف" : `${p.files.length} ملفات`}</small> : null}</span>
      <div className="send-state" role="status">
        <Icon name={p.state === "interrupted" ? "alert" : "info"} size={15} />
        <span>{text}{p.state === "rejected" && p.reason && p.reason !== "never_reserved" ? ` (${threadErrorText(p.reason)})` : ""}{acting ? " · …" : ""}</span>
      </div>
      <div className="send-actions">
        <button type="button" className="btn btn-sm" onClick={onView}>{SEND_BUBBLE_TEXT.view}</button>
        {sendable && <button type="button" className="btn btn-sm btn-primary" disabled={busy || acting} onClick={onSendNow}>{SEND_BUBBLE_TEXT.sendNow}</button>}
        {!sendable && p.text && <button type="button" className="btn btn-sm" onClick={onCopy}>{SEND_BUBBLE_TEXT.copy}</button>}
        <button type="button" className="btn btn-sm" disabled={acting} onClick={onIgnore}>{SEND_BUBBLE_TEXT.ignore}</button>
      </div>
      <div className="meta"><time className="num" dateTime={new Date(p.createdAt).toISOString()}>{formatTime(p.createdAt)}</time></div>
    </article>
  );
}
