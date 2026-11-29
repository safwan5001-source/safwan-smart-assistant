"use client";
/**
 * B5 (P2-B5-1) «إجراءات هذه المحادثة» — the sheet behind the header's title: refresh the conversation; with independent conversations
 * (B4) rename, pin and archive it, or reset the legacy conversation's context (its own menu item, after a confirmation, as in the list);
 * and, because the app's top bar is hidden on a phone in the conversation (D-B5-2), the app's search, notifications and settings.
 * Every change goes through B4's list API (features/chat/use-thread-list), with its own messages.
 */
import { useRouter } from "next/navigation";
import Icon, { type IconName } from "@/components/icon";
import BottomSheet from "@/components/bottom-sheet";
import { useDialogs } from "@/components/dialogs";
import { OPEN_SEARCH_EVENT } from "@/lib/search-event";
import { LEGACY_TID, MAX_PINS, PIN_LIMIT_TEXT, threadErrorText, type BashtThread } from "@/lib/basht-threads";
import { THREAD_TEXT } from "./thread-list";
import type { ThreadListApi } from "./use-thread-list";

type Item = { label: string; icon: IconName; run?: () => unknown; href?: string; danger?: boolean };

export default function ThreadActions({ open, onClose, title, refresh, thread, list, onOpen, onResetLegacy }: {
  open: boolean; onClose: () => void; title: string;
  /** «تحديث المحادثة»: re-check BASHT and re-read this conversation. */
  refresh: () => void;
  /** The open conversation (B4), when independent conversations are on. */
  thread?: BashtThread | null; list?: ThreadListApi | null;
  onOpen?: (tid: string) => void;
  onResetLegacy?: () => Promise<string | null>;
}) {
  const { confirm, prompt, toast } = useDialogs();
  const router = useRouter();
  const fail = (e: unknown) => toast(e instanceof Error ? e.message : threadErrorText("unavailable"), "error");
  const items: Item[] = [{ label: "تحديث المحادثة", icon: "repeat", run: refresh }];
  if (thread && list) {
    const t = thread;
    items.push({ label: "إعادة تسمية", icon: "edit", run: async () => {
      const name = await prompt({ title: "إعادة تسمية المحادثة", label: "الاسم", initial: t.title, maxLength: 80 });
      if (name && name.trim() && name.trim() !== t.title) { try { await list.rename(t, name.trim()); } catch (e) { fail(e); } }
    } });
    if (!t.archived) items.push({ label: t.pinned ? "إلغاء التثبيت" : "تثبيت", icon: "pin", run: async () => {
      if (!t.pinned && list.pinnedCount >= MAX_PINS) { toast(PIN_LIMIT_TEXT, "error"); return; }
      try { await list.pin(t, !t.pinned); toast(t.pinned ? "أُلغي التثبيت" : "ثُبّتت المحادثة"); } catch (e) { fail(e); }
    } });
    items.push({ label: t.archived ? THREAD_TEXT.unarchive : "أرشفة", icon: "archive", run: async () => {
      try { await list.archive(t, !t.archived); toast(t.archived ? "أُلغيت الأرشفة" : "أُرشفت المحادثة"); if (!t.archived) onOpen?.(LEGACY_TID); } catch (e) { fail(e); }
    } });
    if (t.legacy && onResetLegacy) items.push({ label: THREAD_TEXT.resetContext, icon: "repeat", run: async () => {
      if (!(await confirm({ title: "إعادة ضبط سياق المحادثة الأساسية؟", message: "يبدأ باشت سياقًا جديدًا في المحادثة الأساسية. لا يُحذف شيء: الرسائل السابقة تبقى قابلة للقراءة أعلى الخط الفاصل.", confirmLabel: THREAD_TEXT.resetContext }))) return;
      const e = await onResetLegacy();
      toast(e ?? "بدأ سياق جديد في المحادثة الأساسية", e ? "error" : "ok");
    } });
  }
  const app: Item[] = [
    { label: "البحث في التطبيق", icon: "search", run: () => window.dispatchEvent(new Event(OPEN_SEARCH_EVENT)) },
    { label: "الإشعارات", icon: "bell", href: "/notifications" },
    { label: "الإعدادات", icon: "settings", href: "/settings" },
  ];
  const row = (it: Item) => it.href
    ? <li key={it.label}><a className="sheet-row" href={it.href} onClick={(e) => { e.preventDefault(); onClose(); router.push(it.href!); }}><Icon name={it.icon} size={19} /><span>{it.label}</span></a></li>
    : <li key={it.label}><button type="button" className={"sheet-row" + (it.danger ? " danger" : "")} onClick={() => { onClose(); void it.run?.(); }}><Icon name={it.icon} size={19} /><span>{it.label}</span></button></li>;
  return (
    <BottomSheet open={open} onClose={onClose} label="إجراءات هذه المحادثة" title="هذه المحادثة" subtitle={<bdi>{title}</bdi>}>
      <ul className="sheet-rows" aria-label="إجراءات المحادثة">{items.map(row)}</ul>
      <ul className="sheet-rows" aria-label="في التطبيق">{app.map(row)}</ul>
    </BottomSheet>
  );
}
