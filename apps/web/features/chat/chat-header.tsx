"use client";
/**
 * B5 (P2-B5-1) the conversation's ONE header. On a phone it replaces the app's top bar on /chat (components/app-shell): the list
 * button (B4's conversation list), the conversation's title — the page's h1, a button that opens this conversation's actions — with
 * one status line under it (text AND colour, never colour alone), the model chip (D-B5-1) and «محادثة جديدة».
 * Kept for the B4 tests: `.chat-head`, `.who-name` (the title) and exactly one `small` (the status line).
 */
import { useId, type ReactNode } from "react";
import Icon from "@/components/icon";

export type ChatHeaderProps = {
  title: string;
  /** The status line («جاهز», «يفكّر…», «يكتب الرد…», «غير متصل», «للقراءة فقط»…) and its tone (the dot's colour). */
  status: string;
  tone?: string;
  /** Opens the conversation list (phones only; on a wide screen the list is a column). */
  onOpenThreads?: () => void;
  /** Opens this conversation's actions (rename, pin, archive, refresh…). Without it the title is plain text. */
  onOpenActions?: () => void;
  /** The model chip (features/chat/model-chip), or nothing. */
  chip?: ReactNode;
  /** Extra controls placed before «محادثة جديدة». */
  extra?: ReactNode;
  onNewThread?: () => void;
  newDisabled?: boolean;
};

export default function ChatHeader({ title, status, tone, onOpenThreads, onOpenActions, chip, extra, onNewThread, newDisabled }: ChatHeaderProps) {
  const hint = useId();
  return (
    <header className="chat-head">
      {onOpenThreads && (
        <button type="button" className="icon-btn mobile-only" onClick={onOpenThreads} aria-label="المحادثات والأرشيف" aria-haspopup="dialog"><Icon name="menu" size={21} /></button>
      )}
      <div className="chat-title">
        <h1 className="chat-h1">
          {onOpenActions
            ? <button type="button" className="chat-title-btn" onClick={onOpenActions} aria-haspopup="dialog" aria-describedby={hint}><span className="who-name"><bdi>{title}</bdi></span></button>
            : <span className="who-name"><bdi>{title}</bdi></span>}
        </h1>
        <small className="chat-status" data-tone={tone}><i className="state-dot" aria-hidden="true" />{status}</small>
        {onOpenActions && <span id={hint} hidden>يفتح إجراءات هذه المحادثة</span>}
      </div>
      {chip}
      {extra}
      {onNewThread && (
        <button type="button" className="icon-btn" onClick={onNewThread} disabled={newDisabled} aria-label="محادثة جديدة" title="محادثة جديدة"><Icon name="edit" size={20} /></button>
      )}
    </header>
  );
}
