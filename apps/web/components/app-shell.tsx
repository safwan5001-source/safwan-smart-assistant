"use client";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import Icon from "./icon";
import { AgentOrb, BrandLockup, BrandMark, Ornament } from "./ui";
import SearchDialog from "./search-dialog";
import NotificationBell from "./notification-bell";
import { MORE_PATHS, NAV, TABS, isActive, titleFor } from "@/lib/nav";
import { BRAND } from "@/lib/brand";
import { AGENT_STATE_TEXT, agentState, useAgentActivity } from "@/lib/agent-activity";
import { useAssistant } from "./assistant-context";
import { OwnerGateProvider } from "./owner-gate";
import { LOGIN_PATH } from "@/lib/login-path";
import LongPressLink from "./long-press-link";
import { launchVoice as launch, TAB_VOICE_HINT } from "@/lib/voice-launch";

import { OPEN_SEARCH_EVENT } from "@/lib/search-event";
export { OPEN_SEARCH_EVENT };

/** `/chat/call` (and anything under it). Exported for the test. */
export const isCallPage = (pathname: string | null | undefined) => pathname === "/chat/call" || !!pathname?.startsWith("/chat/call/");

export default function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  // the login page is the app's front door: no navigation, no app chrome, nothing of the app before sign-in
  if (pathname === LOGIN_PATH) return <>{children}</>;
  // B8-3: the realtime call page has a page-scoped CSP (connect-src api.openai.com) that lives as long as its DOCUMENT. Every link of the app chrome is a
  // soft navigation that would keep that document (and its CSP) on another page, so on this route there is no chrome: the page is full screen and its
  // exits are full document loads (features/call/call-screen.tsx).
  if (isCallPage(pathname)) return <OwnerGateProvider>{children}</OwnerGateProvider>;
  return <OwnerGateProvider><Shell pathname={pathname}>{children}</Shell></OwnerGateProvider>;
}

/** Static chrome, made once: an activity change (BASHT sending, replying…) re-renders the orbs and the status line only (perf, B5:
 *  a send re-rendered ~65 components of navigation, icons and the search dialog — a long task on a phone). */
const LOCKUP = <BrandLockup tagline />;
const ORNAMENT = <Ornament />;
const MARK_SM = <BrandMark size="sm" />;
const BELL = <NotificationBell />;

function Shell({ children, pathname }: { children: ReactNode; pathname: string }) {
  const [searchOpen, setSearchOpen] = useState(false);
  /** B6-3: «chats» opens the search on the owner's conversations (the chat screen asks for it); anything else: the app search as before. */
  const [searchMode, setSearchMode] = useState<"app" | "chats">("app");
  const openSearch = useCallback(() => { setSearchMode("app"); setSearchOpen(true); }, []);
  const closeSearch = useCallback(() => setSearchOpen(false), []);
  const router = useRouter();
  const { status, refresh } = useAssistant();
  /** Long-press on the BASHT tab (runs inside the pointerup / keydown gesture): unlock audio + mic there, then open the voice. */
  const launchVoice = () => launch({ pathname, push: (u) => router.push(u), dispatch: (e) => window.dispatchEvent(e) });
  const state = agentState(status, useAgentActivity());
  const st = AGENT_STATE_TEXT[state];

  useEffect(() => {
    const open = (e?: Event) => {
      setSearchMode((e as CustomEvent<{ mode?: string }> | undefined)?.detail?.mode === "chats" ? "chats" : "app");
      setSearchOpen(true);
    };
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      const typing = !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !typing)) { e.preventDefault(); open(); }
    };
    window.addEventListener(OPEN_SEARCH_EVENT, open);
    window.addEventListener("keydown", onKey);
    return () => { window.removeEventListener(OPEN_SEARCH_EVENT, open); window.removeEventListener("keydown", onKey); };
  }, []);

  // the parts that depend on the route only (or on nothing): the same elements until the route changes
  const navLinks = useMemo(() => NAV.map((n) => (
    <Link key={n.href} href={n.href} aria-current={isActive(pathname, n.href) ? "page" : undefined}>
      <Icon name={n.icon} size={20} />{n.label}
    </Link>
  )), [pathname]);
  const tabLinks = useMemo(() => TABS.map((n) => {
    if (n.href === "/chat") return null;
    const active = n.href === "/more" ? MORE_PATHS.some((h) => isActive(pathname, h)) : isActive(pathname, n.href);
    return <Link key={n.href} href={n.href} aria-current={active ? "page" : undefined}><Icon name={n.icon} size={23} /><span>{n.label}</span></Link>;
  }), [pathname]);
  const topActions = useMemo(() => (
    <>
      <button className="icon-btn bordered" onClick={openSearch} aria-label="بحث (اختصار: /)" aria-haspopup="dialog"><Icon name="search" size={20} /></button>
      {BELL}
      <Link href="/settings" className="icon-btn bordered mobile-only" aria-label="الإعدادات"><Icon name="settings" size={20} /></Link>
    </>
  ), [openSearch]);
  const sidebarSearch = useMemo(() => (
    <button className="sidebar-search" onClick={openSearch} aria-haspopup="dialog">
      <Icon name="search" size={18} /><span>بحث شامل</span><span className="kbd kbd-hint">⌘K</span>
    </button>
  ), [openSearch]);
  const search = useMemo(() => <SearchDialog open={searchOpen} onClose={closeSearch} initialMode={searchMode} />, [searchOpen, closeSearch, searchMode]);

  return (
    // B5 (D-B5-2): on a phone the conversation has its own header (features/chat/chat-header); the app's top bar is hidden there by
    // CSS (below 900 px only) — never on any other route. The bottom navigation stays while the keyboard is closed.
    <div className={"shell" + (isActive(pathname, "/chat") ? " route-chat" : "")}>
      <a className="skip-link" href="#main">تخطَّ إلى المحتوى</a>
      <aside className="sidebar" aria-label="القائمة الرئيسية">
        <Link href="/" className="brand" aria-label={BRAND.full + " — الرئيسية"}>
          {LOCKUP}
        </Link>
        {sidebarSearch}
        <nav className="nav" aria-label="الأقسام">{navLinks}</nav>
        <div className="sidebar-foot">
          <section className="agent-card" aria-label="حالة باشت" data-tone={st.tone}>
            <AgentOrb state={state} size="sm" />
            <span className="grow">
              <strong>باشت · <span role="status">{st.label}</span></strong>
              <small>{st.detail}</small>
            </span>
            {(state === "offline" || state === "notes") && (
              <button className="icon-btn sm" onClick={refresh} aria-label="إعادة فحص الاتصال" title="إعادة فحص الاتصال"><Icon name="repeat" size={16} /></button>
            )}
          </section>
          {ORNAMENT}
          <small className="foot-note">نسخة تجريبية · بياناتك على هذا الجهاز</small>
        </div>
      </aside>

      <div className="main-col">
        <header className="topbar">
          <Link href="/" className="brand-mini" aria-label="الرئيسية">{MARK_SM}</Link>
          <h2 className="topbar-title">
            {pathname === "/" ? <span className="topbar-brand">{BRAND.nameAr}<small data-tone={st.tone}><i className="state-dot" aria-hidden="true" />{st.label}</small></span> : titleFor(pathname)}
          </h2>
          {topActions}
        </header>
        <main id="main" tabIndex={-1}>{children}</main>
      </div>

      <nav className="bottom-nav" aria-label="التنقل السفلي">
        {TABS.map((n, i) => n.href !== "/chat" ? tabLinks[i] : (
          <LongPressLink key={n.href} href={n.href} className="tab-agent" aria-current={isActive(pathname, n.href) ? "page" : undefined} aria-label={"تحدّث مع باشت — " + st.label}
            hint={TAB_VOICE_HINT} onLongPress={launchVoice}>
            <AgentOrb state={state} size="md" /><span>باشت</span>
          </LongPressLink>
        ))}
      </nav>
      {search}
    </div>
  );
}
