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
import { canSendNow, LEGACY_TID, LEGACY_TITLE, MAX_PINS, PIN_LIMIT_TEXT, RESUMED_TAG, SEND_BUBBLE_TEXT, threadErrorText, type BashtThread, type PendingSend, type ThreadTab } from "@/lib/basht-threads";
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
};

export default function ThreadList({ list, openTid, onOpen, onResetLegacy, runningIn, disabled, heading = true }: Props) {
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
      {msg && (
        <div className="thread-msg" role="alert">
          <Notice tone="warn">{msg}</Notice>
          <button type="button" className="icon-btn sm" onClick={() => setMsg("")} aria-label="إخفاء الرسالة"><Icon name="close" size={16} /></button>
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
            const sub = t.hidden ? `حُذفت ${t.hiddenAt ? formatTime(t.hiddenAt) : ""}` : autoArchived ? "مؤرشفة تلقائيًا" : running ? "باشت يرد الآن…" : t.lastActivityAt ? formatTime(t.lastActivityAt) : "";
            return (
              <li key={t.tid} className={"thread-item" + (t.pinned ? " pinned" : "")} aria-current={!t.hidden && t.tid === openTid ? "true" : undefined} data-tid={t.tid}>
                <button type="button" className="thread-open" disabled={t.hidden} onClick={() => { setMenu(null); onOpen(t.tid); }}>
                  <strong><bdi>{t.title}</bdi></strong>
                  <small className="thread-sub">
                    {t.pinned && <span className="thread-pin" aria-label="مثبّتة"><Icon name="pin" size={13} /></span>}
                    {t.legacy && t.title !== LEGACY_TITLE && <span className="thread-tag">{THREAD_TEXT.legacyTag}</span>}
                    {running && <span className="thread-live" aria-hidden="true" />}
                    <span className="num">{sub}</span>
                  </small>
                </button>
                {t.hidden ? (
                  <button type="button" className="btn btn-sm" onClick={() => void unhide(t)} aria-label={`استعادة ${t.title}`}>{THREAD_TEXT.restore}</button>
                ) : (
                  <span className="thread-menu-wrap">
                    <button type="button" className="icon-btn sm" aria-haspopup="menu" aria-expanded={menu === t.tid} aria-label={`خيارات ${t.title}`} onClick={() => { setMsg(""); setMenu((m) => (m === t.tid ? null : t.tid)); }}><Icon name="more" size={18} /></button>
                    {menu === t.tid && (
                      <ThreadMenu onClose={() => setMenu(null)} items={[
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
function ThreadMenu({ items, onClose }: { items: MenuItem[]; onClose: () => void }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    box.current?.querySelector<HTMLButtonElement>("button")?.focus();
    const out = (e: PointerEvent) => { if (box.current && !box.current.contains(e.target as Node) && !(e.target as HTMLElement).closest?.("[aria-haspopup=menu]")) onClose(); };
    // Escape closes the menu only (not the sheet around the list)
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); onClose(); } };
    document.addEventListener("pointerdown", out);
    document.addEventListener("keydown", key, true);
    return () => { document.removeEventListener("pointerdown", out); document.removeEventListener("keydown", key, true); };
  }, [onClose]);
  return (
    <div ref={box} className="thread-menu" role="menu">
      {items.map((it) => (
        <button key={it.label} type="button" role="menuitem" className={it.danger ? "danger" : undefined} onClick={() => { onClose(); void it.run(); }}>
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
export function PendingSendBubble({ p, now, onView, onSendNow, onIgnore, onCopy, busy }: { p: PendingSend; now: number; onView: () => void; onSendNow: () => void; onIgnore: () => void; onCopy: () => void; busy?: boolean }) {
  // a send the API never recorded (`never_reserved`) can go again with the same id; an interrupted run never offers «أرسل الآن»
  const sendable = p.reason === "never_reserved" || canSendNow(p, now);
  const text = p.state === "interrupted" ? SEND_BUBBLE_TEXT.interrupted : p.state === "rejected" ? SEND_BUBBLE_TEXT.rejected : SEND_BUBBLE_TEXT.unknown;
  return (
    <article className={"bubble user send-pending " + p.state} data-send={p.clientMsgId} aria-label={text}>
      <span className="send-pending-text">{p.text}{p.images.length ? <small className="muted"> · {p.images.length} صورة</small> : null}</span>
      <div className="send-state" role="status">
        <Icon name={p.state === "interrupted" ? "alert" : "info"} size={15} />
        <span>{text}{p.state === "rejected" && p.reason && p.reason !== "never_reserved" ? ` (${threadErrorText(p.reason)})` : ""}</span>
      </div>
      <div className="send-actions">
        <button type="button" className="btn btn-sm" onClick={onView}>{SEND_BUBBLE_TEXT.view}</button>
        {sendable && <button type="button" className="btn btn-sm btn-primary" disabled={busy} onClick={onSendNow}>{SEND_BUBBLE_TEXT.sendNow}</button>}
        {!sendable && <button type="button" className="btn btn-sm" onClick={onCopy}>{SEND_BUBBLE_TEXT.copy}</button>}
        <button type="button" className="btn btn-sm" onClick={onIgnore}>{SEND_BUBBLE_TEXT.ignore}</button>
      </div>
      <div className="meta"><time className="num" dateTime={new Date(p.createdAt).toISOString()}>{formatTime(p.createdAt)}</time></div>
    </article>
  );
}
