"use client";
/**
 * THE conversation of the app (U1): the app is BASHT, so /chat is one continuous conversation with BASHT.
 *
 * - Brain: BASHT (the engine, `app:owner`) by default. Direct Claude (CHAT-AI-1) only backs this same conversation when no engine
 *   is configured on the server; it is never a second, parallel conversation.
 * - One timeline: the engine's messages (server, every device) merged by time with this device's own events in ONE local thread
 *   (`main`): quick commands, reminders, browser cards, attachments. Quick commands stay local and are never sent to a model.
 * - Honest delivery: when BASHT is unreachable or locked, nothing is "sent" — the draft stays and the state is shown. No silent
 *   fallback to notes.
 * - Read-only: the owner's WhatsApp / main engine conversations, and the local archive (the old on-device threads, kept as they were).
 * - Voice lives here too (?voice=1, the mic in the composer); /calls and /chat/basht redirect to this screen. With the engine's voice:
 *   «استمع» on every BASHT reply (BASHT's own voice), voice notes from the composer mic (transcribed by the engine, sent as the
 *   owner's message), and the live voice session in the voice panel. Without it: browser dictation, one mic button either way.
 */
import { useRouter, useSearchParams } from "next/navigation";
import { startTransition, useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import Icon from "@/components/icon";
import Modal from "@/components/modal";
import { BrandMark, ChatSkeleton, Empty, ListSkeleton, Notice } from "@/components/ui";
import { useDialogs } from "@/components/dialogs";
import { aiReady, useAssistant } from "@/components/assistant-context";
import { useHydrated, useMediaQuery, useStore, useStoreError } from "@/lib/hooks";
import { threadsStore } from "@/lib/stores";
import { runCommand, runQuickCommand, type QuickReply, type ReminderOffer } from "@/lib/commands";
import ReminderDialog from "@/components/reminder-dialog";
import BrowserCard from "./browser-card";
import BrowserSessionCard, { dispatchSessionAction } from "./browser-session-card";
import VoicePanel from "@/features/calls/calls-screen";
import ModelPanel from "./model-panel";
import MessageBody from "./message-body";
import ListenButton from "./listen-button";
import { useBashtModel } from "./use-basht-model";
import { chipModel, replyModelName, reasonLabel, headerModel } from "@/lib/basht-model";
import ModelChip from "./model-chip";
import BottomSheet from "@/components/bottom-sheet";
import { APP_SESSION_KEY, useBashtConversation, useBashtThread } from "./use-basht";
import ThreadList, { ArchivedBanner, BusyElsewhere, PendingSendBubble, ResumedTag, THREAD_TEXT } from "./thread-list";
import { useThreadList } from "./use-thread-list";
import { useEngineStatus } from "@/lib/engine-status-store";
import { b6Caps, b7Caps, b8Caps, threadsSupported } from "@/lib/engine-status";
import { useBashtSync } from "./use-basht-sync";
import { isReadonlySource } from "@/lib/search-open";
import { openChatsSearch } from "@/lib/search-event";
import type { SyncEvent } from "@/lib/basht-sync";
import { isTid, LEGACY_TID, LEGACY_TITLE, ThreadError, threadMediaKey, threadsClient } from "@/lib/basht-threads";
import ApprovalInlineCard from "./approval-inline-card";
import MessageMedia, { LiveImages } from "./message-media";
import MediaViewer from "@/components/media-viewer";
import { localRowKey, useLocalAttachments, type PendingLocal } from "./use-local-attachments";
import { viewerItems, type ViewerItem } from "@/lib/viewer-items";
import { engineRowView } from "@/lib/engine-row";
import { rowKeys } from "@/lib/row-keys";
import { buildTimeline, type TimelineItem } from "@/lib/timeline-items";
import { ComposerImages, useComposerImages } from "./composer-images";
import { useComposerFiles } from "./use-composer-files";
import { FILE_DEFAULTS, MAX_MESSAGE_WITH_FILES, PICKER_ACCEPT } from "@/lib/files-lite";
import Composer from "./composer";
import PlusSheet from "./plus-sheet";
import { useDraftLifecycle } from "./use-draft";
import { drafts } from "@/lib/drafts";
import { BashtSearchResults, ResetDivider, RetryBar, RunSteps, WindowBanner } from "./chat-extras";
import { modelReadsImages } from "@/lib/image-prep";
import { AssistantRequestError, assistantService } from "@/lib/assistant";
import { ensureClaudeSession } from "@/lib/claude-session";
import { useOwnerGate } from "@/components/owner-gate";
import { authClient, type AuthStatus } from "@/lib/owner-auth";
import { useDictation } from "@/lib/speech";
import { downloadBlob, getFile, putFiles, tooLarge, toLocalFiles } from "@/lib/files-db";
import { formatTime } from "@/lib/format";
import { matches } from "@/lib/search";
import type { Attachment, Message, Thread } from "@/lib/domain";
import { bashtClient, BashtError, type BashtMessage } from "@/lib/basht-client";
import { createVoiceNotes, MAX_NOTE_MS, parseVoiceNote, usePlayer, useVoiceAvailability, useVoiceRecorder, voiceAvailability, voicePlayer } from "@/lib/basht-voice";
import { isDurableVoiceFailure, useVoiceStatus } from "@/lib/voice-status";
import { stripMediaMarkers } from "@/lib/speakable";
import { OPEN_VOICE_EVENT, primeVoiceFromGesture } from "@/lib/voice-launch";
import { overlayHistory } from "@/lib/overlay-history";
import { AGENT_STATE_TEXT, agentState, phaseForBrowser, phaseForQuick, setAgentPhase, useAgentActivity } from "@/lib/agent-activity";
import type { BrowserRef } from "@/lib/domain";
import MessageList, { type MessageListHandle } from "./message-list";
import { pickBanner } from "@/lib/chat-banner";
import { useNavHeight, useVisualViewport } from "@/lib/visual-viewport";
import ChatHeader from "./chat-header";
import BannerSlot from "./banner-slot";
import ThreadActions from "./thread-actions";
import "./chat.css";

/** Tap-to-fill starters: they only put text in the composer; nothing is sent until the user presses send. */
const STARTERS: { label: string; hint: string; text: string; icon: "spark" | "tasks" | "clock" | "integrations" }[] = [
  { label: "رتّب أولويات اليوم", hint: "من مهامك وتذكيراتك", text: "رتّب أولويات اليوم من مهامي وتذكيراتي", icon: "spark" },
  { label: "أضف مهمة", hint: "«/مهمة» ثم النص", text: "/مهمة ", icon: "tasks" },
  { label: "ذكّرني غدًا", hint: "تذكير على جهازك", text: "ذكرني بكرة الساعة 9 ", icon: "clock" },
  { label: "تصفح تجريبي", hint: "قراءة فقط، بموافقتك", text: "/متصفح", icon: "integrations" },
];

type Preview = { name: string; url: string; kind: "image" | "pdf" };
type View = { kind: "main" } | { kind: "engine"; key: string } | { kind: "archive"; id: string };
type Item = TimelineItem<Message, BashtMessage, PendingLocal>;

/** B5: a hidden heading per message («باشت، 10:42» / «أنت، 10:41») so VoiceOver's headings rotor walks the conversation message by
 *  message (h2 under the conversation's h1). */
function MsgHeading({ who, at }: { who: string; at: number }) {
  return <h2 className="sr-only">{who}{at > 0 ? `، ${formatTime(at)}` : ""}</h2>;
}

/** Is the page visible right now? (false while the phone is locked or the app is in the background). */
function usePageVisible(): boolean {
  const [v, setV] = useState(true);
  useEffect(() => {
    const on = () => setV(document.visibilityState !== "hidden");
    on();
    document.addEventListener("visibilitychange", on);
    return () => document.removeEventListener("visibilitychange", on);
  }, []);
  return v;
}

export default function ChatScreen() {
  const hydrated = useHydrated();
  const threads = useStore(threadsStore);
  const storageError = useStoreError(threadsStore);
  const { confirm, prompt, toast } = useDialogs();
  const { status, refresh: refreshHealth } = useAssistant();
  const desktop = useMediaQuery("(min-width: 900px)");
  const root = useRef<HTMLDivElement>(null);
  // B5: on a phone the conversation follows the visual viewport (the iOS keyboard); nothing changes without visualViewport
  useVisualViewport(root, { enabled: hydrated && !desktop });
  useNavHeight(root, hydrated && !desktop);
  const params = useSearchParams();
  const router = useRouter();

  const [view, setView] = useState<View>({ kind: "main" });
  const [sheet, setSheet] = useState(false);
  const [actionsOpen, setActionsOpen] = useState(false); // B5: «إجراءات هذه المحادثة» (the header's title)
  const [voice, setVoice] = useState(false);
  const [voiceAuto, setVoiceAuto] = useState(false); // opened by a press that may start listening at once (lib/voice-launch)
  const [modelOpen, setModelOpen] = useState(false);
  const [offer, setOffer] = useState<ReminderOffer | null>(null);
  const [search, setSearch] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [code, setCode] = useState("");
  // one sign-in for the whole app (A1) when the server has it on; otherwise the legacy per-door code form
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  useEffect(() => { let alive = true; void authClient.status().then((s) => { if (alive) setAuth(s); }); return () => { alive = false; }; }, []);
  // login gate: a lapsed owner session goes back to the login page (and returns to this conversation), never to a form in the chat
  const ownerGate = useOwnerGate();
  useDraftLifecycle(useCallback((m: string) => toast(m, "error"), [toast])); // B5: drafts on this device (written on hide/leave; another tab)
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  // B4 (review I2): «يُرسل…» belongs to the conversation the send was made from; another conversation stays usable meanwhile
  const [busyKeys, setBusyKeys] = useState<ReadonlySet<string>>(() => new Set());
  const setBusyFor = (k: string, on: boolean) => setBusyKeys((s) => { const n = new Set(s); if (on) n.add(k); else n.delete(k); return n; });
  const [streaming, setStreaming] = useState<{ threadId: string; text: string } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  /** B5: «يوقف…» from the tap until the run has really ended (F1: the button answers at once). */
  const [stopping, setStopping] = useState(false);
  const stopTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  /** «إيقاف الرد»: a refused stop request (review I-2: a 503) gives the button back at once, with the hook's error shown; a stop the
   *  engine took but that does not end the run within STOP_WAIT_MS gives it back too, so the owner can try again. */
  const STOP_WAIT_MS = 8000;
  const stopReply = async () => {
    setStopping(true);
    clearTimeout(stopTimer.current);
    stopTimer.current = setTimeout(() => setStopping(false), STOP_WAIT_MS);
    if (!basht.live) { abortRef.current?.abort(); return; }
    if (!(await basht.stop())) { clearTimeout(stopTimer.current); setStopping(false); }
  };
  useEffect(() => () => clearTimeout(stopTimer.current), []);
  const [notice, setNotice] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const picker = useRef<HTMLInputElement>(null);
  const photoPicker = useRef<HTMLInputElement>(null); // B5 «+»: the photo library (images only)
  const cameraPicker = useRef<HTMLInputElement>(null); // B5 «+»: the camera
  const filePicker = useRef<HTMLInputElement>(null); // B5 «+»: «ملف» — kept on this device only, pictures included
  const bashtFilePicker = useRef<HTMLInputElement>(null); // B7 «+»: «إلى باشت» — documents BASHT reads (files_v1 only)
  const [dropping, setDropping] = useState(false);
  const [plusOpen, setPlusOpen] = useState(false);
  const dictation = useDictation();
  const recorder = useVoiceRecorder();
  const voiceAvail = useVoiceAvailability();
  const player = usePlayer();
  const [noteBusy, setNoteBusy] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const activity = useAgentActivity();

  // Which brain backs the conversation. BASHT whenever the server has it configured; Claude only without an engine.
  // A health re-check passes through "checking": keep the last known configuration meanwhile, so nothing flickers or resets.
  const lastBashtOn = useRef(false);
  if (status.server === "online") lastBashtOn.current = status.bashtChat;
  const bashtOn = status.server === "online" ? status.bashtChat : status.server === "checking" && lastBashtOn.current;
  const claudeOn = !bashtOn && aiReady(status);
  const engineUp = bashtOn && status.server === "online" && status.basht === "connected";
  // B4: independent conversations, ONLY when the engine (through the API) offers them; otherwise everything below is the legacy app.
  const engineSnap = useEngineStatus(bashtOn);
  const threadsCap = bashtOn && threadsSupported(engineSnap.status);
  // review m10: until the engine status was read once, nobody knows which screen is right: a neutral skeleton, never a legacy flash
  const capKnown = !bashtOn || engineSnap.at > 0;
  const [tid, setTid] = useState<string>(LEGACY_TID); // the conversation open in the writable view
  // B6: capabilities of the API (its /status; absent = off, and the screen is exactly what it was): sync_v1 (live sync across
  // devices), read_state (unread dots), search_v2 (the global search over app / main / WhatsApp conversations), history_around (E2:
  // a search hit opens in ONE request however old it is)
  const caps = b6Caps(engineSnap.status);
  // the search box and its «بحث في كل المحادثات» button stay where they are while search_v2 flaps (an outage): disabled, never swapped
  const [searchV2Seen, setSearchV2Seen] = useState(false);
  useEffect(() => { if (caps.searchV2) setSearchV2Seen(true); }, [caps.searchV2]);
  const globalSearch = caps.searchV2 || searchV2Seen;
  const threadHook = useBashtThread(threadsCap, threadsCap && view.kind === "main" ? tid : null, { historyAround: caps.historyAround });
  const threadList = useThreadList(threadsCap && threadHook.gate === "open", threadsClient, threadsCap && caps.readState);
  const threadsOn = threadsCap && threadList.available !== false; // no owner session / an engine without threads: the legacy UI
  const engineKey = view.kind === "main" ? (threadsOn ? threadMediaKey(tid) : APP_SESSION_KEY) : view.kind === "engine" ? view.key : null;
  const legacyHook = useBashtConversation(bashtOn, bashtOn && capKnown ? (threadsOn ? (view.kind === "engine" ? view.key : null) : engineKey) : null);
  const basht = threadsOn && view.kind !== "engine" ? threadHook : legacyHook;
  const openThread = threadList.byTid(tid);
  const listRef = useRef(threadList);
  listRef.current = threadList;
  // B6-2 (sync_v1): while the page is visible and online, other devices' changes arrive by a long poll. A conversation event refreshes the
  // list; one for the OPEN conversation re-reads its newest page (merged by message id, the reading position kept by the message list's
  // anchor); a new engine run (epoch) or a gap re-reads both; coming back to the page re-reads the open conversation.
  const syncOn = threadsOn && caps.syncV1 && threadHook.gate === "open";
  const viewRef = useRef(view); viewRef.current = view;
  const tidNow = useRef(tid); tidNow.current = tid;
  useBashtSync(syncOn, {
    onEvents: (events: SyncEvent[]) => {
      // a conversation changed: a turn ended (chat.final / chat.error), or a conversation event. A streaming delta is not a change to re-read
      // (the turn's own device follows it; other devices see the whole answer when it ends)
      const mine = events.filter((e) => (e.type.startsWith("chat.") && e.type !== "chat.delta") || e.type.startsWith("thread."));
      if (!mine.length) return;
      void listRef.current.reload("active");
      if (viewRef.current.kind === "main" && mine.some((e) => e.thread === tidNow.current)) void threadHook.syncLatest();
    },
    // another tab of this device polls and learned of events: this tab (visible, not polling) re-reads the same way
    onNudge: () => { void listRef.current.reload("active"); if (viewRef.current.kind === "main") void threadHook.syncLatest(); },
    onResync: (reason) => {
      if (reason !== "visible") void listRef.current.reload("active"); // (coming back also re-reads the list by its own focus handler)
      if (viewRef.current.kind === "main") void threadHook.syncLatest();
    },
  });
  // B6-4 (read_state): the conversation that is open on a visible page is being read: its unread mark clears at once (optimistic) and
  // `threads/read` confirms. A reply that lands meanwhile is read the same way; a hidden page marks nothing.
  const pageVisible = usePageVisible();
  useEffect(() => {
    if (!threadList.unreadOn || view.kind !== "main" || !pageVisible || !openThread || threadHook.gate !== "open") return;
    threadList.markReadNow(openThread);
  }, [threadList.unreadOn, view.kind, pageVisible, openThread, threadHook.gate]); // eslint-disable-line react-hooks/exhaustive-deps -- markReadNow is stable per capability

  const threadEngine = threadsOn ? threadList.engine[tid] : undefined;
  const autoArchived = threadsOn && !!threadEngine && !threadEngine.unknown && threadEngine.archived;
  const ownerArchived = threadsOn && !!openThread?.archived;
  /** The conversation the composer belongs to right now. The legacy conversation has ONE key in both modes (review I-1): before the
   *  engine's capability is known the screen cannot tell the modes apart, and a draft (?draft=, early typing) must not land under a
   *  key the composer stops reading once it is. */
  const convKey = threadsOn ? tid : LEGACY_TID;
  const convKeyRef = useRef(convKey);
  convKeyRef.current = convKey;
  const busy = busyKeys.has(convKey);
  // review I6: the shared agent phase («يفكّر…», «تعذّر…») speaks for the conversation it was set in; another one reads neutral
  const agent = agentState(status, threadsOn && view.kind === "main" && threadHook.phaseTid !== null && threadHook.phaseTid !== tid ? { phase: "idle", at: 0 } : activity);
  const pics = useComposerImages(convKey); // B2: photos waiting to go to BASHT with the next message — B4: per conversation (review I1)
  // B7 (files_v1, independent conversations only): documents to BASHT, uploaded when picked (their warnings show before the send)
  const caps7 = b7Caps(engineSnap.status);
  // only in an independent conversation (never the legacy one), and only with files_v1
  const filesOn = threadsOn && caps7.filesV1 && tid !== LEGACY_TID;
  const fileLimits = useMemo(() => ({ ...FILE_DEFAULTS, ...engineSnap.status?.fileLimits }), [engineSnap.status?.fileLimits]);
  // the files kit (chips, upload queue, checks) is a separate chunk, loaded once the capability says files_v1
  const [kit, setKit] = useState<typeof import("./files-kit") | null>(null);
  useEffect(() => { if (filesOn && !kit) void import("./files-kit").then(setKit, () => {}); }, [filesOn, kit]);
  const docs = useComposerFiles(convKey, filesOn && kit ? kit.uploadQueueFor : null);
  const [jump, setJump] = useState<{ key: string; id: string } | null>(null);
  const [listNotice, setListNotice] = useState(""); // B4: a note shown inside the conversation list (it is a modal sheet on a phone) // B1: a search hit to open once its conversation is loaded
  useEffect(() => { if ((ownerGate.on || auth?.owner_auth) && basht.gate === "locked") ownerGate.signInAgain(); }, [ownerGate, auth, basht.gate]);
  // Voice with BASHT's engine (its own voice and transcription): only inside an open BASHT conversation, never pretended.
  const voiceOn = bashtOn && basht.gate === "open";
  useVoiceStatus(voiceOn); // what the engine says about BASHT's voice: once on open, then on focus at most every 60 s
  const noteMode = voiceOn && recorder.supported && voiceAvail.transcribe !== "no"; // the ONE mic: voice note, else dictation
  const lapsed = (e: unknown) => { if (e instanceof BashtError && e.code === "unauthorized" && (ownerGate.on || auth?.owner_auth)) ownerGate.signInAgain(); };
  // a voice error is shown where it happened («استمع» shows it with «أعد المحاولة»; the voice screen shows its own) — only a
  // lapsed owner session is handled here
  useEffect(() => {
    if (player.phase !== "error" || player.code !== "unauthorized") return;
    if (ownerGate.on || auth?.owner_auth) ownerGate.signInAgain();
    else toast(player.error, "error");
    voicePlayer().clearError();
  }, [player.phase, player.code]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => { voicePlayer().stop(); }, []);

  const mainThread = threads.find((t) => t.main);
  const archive = useMemo(
    () => threads.filter((t) => !t.main && Boolean(t.archived) === showArchived && matches(t.title + " " + t.messages.map((m) => m.text).join(" "), search))
      .sort((a, b) => (b.updated ?? b.created) - (a.updated ?? a.created)),
    [threads, showArchived, search]);
  const archived = view.kind === "archive" ? threads.find((t) => t.id === view.id && !t.main) : undefined;
  const ready = bashtOn ? basht.gate === "open" && engineUp : claudeOn;

  // ?t=<id> (global search, old links) opens that local thread: the archive, or the conversation itself for its own thread.
  const fromUrl = params.get("t");
  useEffect(() => {
    if (!fromUrl || !hydrated) return;
    const t = threads.find((x) => x.id === fromUrl);
    setView(t && !t.main ? { kind: "archive", id: t.id } : { kind: "main" });
    setSheet(false);
  }, [fromUrl, hydrated]); // eslint-disable-line react-hooks/exhaustive-deps
  // B4 «?c=<tid>» (a push for a reply, a link): the API says whether it is one of the owner's visible conversations; a deleted one
  // opens the list on «المحذوفة مؤخرًا» with a note, anything else unknown stays on the current conversation with a note.
  const cParam = params.get("c");
  useEffect(() => {
    if (!cParam || !threadsOn || threadHook.gate !== "open") return;
    router.replace("/chat", { scroll: false });
    if (!isTid(cParam)) { setNotice("المحادثة غير متاحة."); return; }
    // B6-3: «&m=<message id>» (a search hit): open the conversation and then scroll to that message (the `around` window)
    const hit = /^[A-Za-z0-9_-]{6,100}$/.test(params.get("m") ?? "") ? params.get("m")! : null;
    const open = (t: string) => { goThread(t); if (hit) setJump({ key: threadMediaKey(t), id: hit }); };
    // review I3: the same switch as a tap in the list (draft, photos, voice note and voice session stay with their conversation)
    if (cParam === LEGACY_TID) { open(LEGACY_TID); return; }
    threadsClient.get(cParam).then(() => open(cParam),
      (e: unknown) => {
        // a deleted conversation: «المحذوفة مؤخرًا» is opened (on a phone, the list sheet) and says why (§12, review m8)
        if (e instanceof ThreadError && e.extra.hidden) { threadList.setTab("hidden"); setListNotice(THREAD_TEXT.hiddenOpened); setNotice(THREAD_TEXT.hiddenOpened); if (!desktop) setSheet(true); }
        else setNotice(e instanceof Error ? e.message : "المحادثة غير متاحة.");
      });
  }, [cParam, threadsOn, threadHook.gate]); // eslint-disable-line react-hooks/exhaustive-deps
  // B6-3 «?r=main|whatsapp_owner&m=<message id>» (a global search hit in the owner's main session or own WhatsApp chat): a READ-ONLY viewer of
  // that conversation through the readable-key history route (the `around` window). The SERVER picks the key (GET /api/basht/viewer?source=,
  // search_v2 only), never the address or the browser; with no such conversation nothing opens and the screen says so. There is no composer there.
  const rParam = params.get("r"), mParam = params.get("m");
  useEffect(() => {
    if (rParam && !isReadonlySource(rParam)) { router.replace("/chat", { scroll: false }); return; } // anything but the two sources opens nothing
    if (!rParam || !isReadonlySource(rParam) || !bashtOn || (threadsOn ? threadHook.gate : basht.gate) !== "open") return;
    const hit = /^[A-Za-z0-9_-]{6,100}$/.test(mParam ?? "") ? mParam : null;
    router.replace("/chat", { scroll: false });
    // (no cleanup that cancels: the address is replaced just above, which re-runs this effect before the list answers)
    void bashtClient.viewerKey(rParam).then((key) => {
      go({ kind: "engine", key });
      if (hit) setJump({ key, id: hit });
    }, () => setNotice("تعذّر فتح هذه المحادثة للقراءة."));
  }, [rParam, mParam, bashtOn, threadsOn, threadHook.gate]); // eslint-disable-line react-hooks/exhaustive-deps
  // «?draft=» from the Command Center / voice: prefill only (the user still presses send), then drop it from the URL.
  const draftParam = params.get("draft");
  useEffect(() => {
    if (draftParam === null) return;
    // B5: added after the draft that is there, never replacing it (A8)
    setView({ kind: "main" }); drafts().append(convKeyRef.current, draftParam.slice(0, 2000)); router.replace("/chat", { scroll: false });
    requestAnimationFrame(() => input.current?.focus());
  }, [draftParam]); // eslint-disable-line react-hooks/exhaustive-deps
  // «?voice=1» (the old /calls address, the voice entry points): the voice panel opens inside the conversation.
  const voiceParam = params.get("voice");
  // «&autostart=1» (a long-press on the BASHT tab) may start listening at once — only with a fresh press (lib/voice-launch).
  const autostartParam = params.get("autostart") === "1";
  useEffect(() => { if (voiceParam === "1") { setView({ kind: "main" }); openVoice(autostartParam); router.replace("/chat", { scroll: false }); } }, [voiceParam]); // eslint-disable-line react-hooks/exhaustive-deps
  // a long-press on the BASHT tab while already here
  useEffect(() => {
    const on = (e: Event) => { setView({ kind: "main" }); openVoice(!!(e as CustomEvent<{ autostart?: boolean }>).detail?.autostart); };
    window.addEventListener(OPEN_VOICE_EVENT, on);
    return () => window.removeEventListener(OPEN_VOICE_EVENT, on);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  // the phone's back gesture/button closes the voice screen (and so ends the session) instead of leaving the conversation
  // (not pushed when the screen was opened by its address: that entry is being replaced; back then returns where the owner was)
  useEffect(() => {
    if (!voice) return;
    return overlayHistory().open(() => setVoice(false), { push: !location.search.includes("voice=1") });
  }, [voice]);

  // R5: the owner's own photos kept on this device — shown on their row when the engine's row has none, and as the owner's own
  // bubble while no row stands for a sent photo message (it never vanishes)
  const localMedia = useLocalAttachments(view.kind === "main" ? basht.messages : null,
    { enabled: bashtOn && view.kind === "main" && basht.gate === "open", liveRunId: basht.live?.runId ?? null, windowed: basht.windowed, thread: threadsOn ? tid : undefined });
  // One timeline: engine messages (server) + this device's events (local), ordered by time.
  const items: Item[] = useMemo(() => {
    if (view.kind !== "main") return [];
    // B4: this device's local events belong to the conversation they were made in (untagged = the legacy one)
    const local = (mainThread?.messages ?? []).filter((m) => !threadsOn || (m.tid ?? LEGACY_TID) === tid);
    return buildTimeline({ local, engine: bashtOn ? basht.messages ?? [] : [], pending: bashtOn ? localMedia.pending : [] });
  }, [view.kind, mainThread, bashtOn, basht.messages, localMedia.pending, threadsOn, tid]);

  // The full-screen viewer walks through every picture of the conversation on screen (a live photo opens alone).
  const [viewer, setViewer] = useState<{ items: ViewerItem[]; index: number } | null>(null);
  const gallery = useMemo((): ViewerItem[] => {
    if (view.kind === "engine") return (basht.messages ?? []).flatMap((m) => viewerItems({ sessionKey: view.key, messageId: m.id, media: m.media }));
    return items.flatMap((it) => it.kind === "engine" ? viewerItems({ sessionKey: engineKey, messageId: it.m.id, media: it.m.media, local: localMedia.byRow.get(localRowKey(it.m, it.i)) })
      : it.kind === "pending" ? viewerItems({ sessionKey: null, messageId: null, media: [], local: it.p.images }) : []);
  }, [view, items, basht.messages, engineKey, localMedia.byRow]);
  // «إعادة المحاولة» on an unavailable picture: re-read the failed device photos AND refresh that message's media wherever it lives (a server copy may be available now)
  const retryMedia = useCallback((messageId?: string | null) => { localMedia.retry(); void basht.refreshMedia(messageId); }, [localMedia.retry, basht.refreshMedia]); // eslint-disable-line react-hooks/exhaustive-deps
  const galleryRef = useRef(gallery);
  galleryRef.current = gallery;
  const openViewer = useCallback((item: ViewerItem) => {
    const g = galleryRef.current; const i = g.findIndex((x) => x.id === item.id);
    setViewer(i >= 0 ? { items: g, index: i } : { items: [item], index: 0 });
  }, []);

  // B5 (P2-B5-6): following, the reading position, the search-hit scroll and «أحدث الرسائل» live in features/chat/message-list
  const listApi = useRef<MessageListHandle>(null);
  const loadRef = useRef(basht.loadEarlier);
  loadRef.current = basht.loadEarlier;
  const loadEarlier = useCallback(() => { void loadRef.current(); }, []);
  const loadLaterRef = useRef(basht.loadLater);
  loadLaterRef.current = basht.loadLater;
  const loadLater = useCallback(() => { void loadLaterRef.current(); }, []);
  const latestRef = useRef(basht.backToLatest);
  latestRef.current = basht.backToLatest;
  const backToLatest = useCallback(() => { void latestRef.current(); }, []);
  // one hidden status region (message-list): «باشت يكتب الرد» once when a reply starts, how it ended — never the streaming text (A15)
  const [announce, setAnnounce] = useState("");
  /** Says `text` in the status region; the same words again are said again (an invisible mark toggles, so the region changes). */
  const say = useCallback((text: string) => setAnnounce((a) => (a.replace(/\u200b$/, "") === text && !a.endsWith("\u200b") ? text + "\u200b" : text)), []);
  const liveRun = view.kind === "main" ? basht.live?.runId ?? null : null;
  // Codex P2: the direct-Claude fallback (no BASHT engine) streams through `streaming`, not basht.live: its replies are announced the
  // same way (start once, then how it ended), the streaming text itself never
  const claudeRun = !bashtOn && streaming ? "claude:" + streaming.threadId : null;
  const replyRun = liveRun ?? claudeRun;
  const lastRun = useRef<{ id: string; conv: string } | null>(null);
  useEffect(() => {
    const conv = view.kind === "main" ? convKey : "";
    if (replyRun && replyRun !== lastRun.current?.id) say("باشت يكتب الرد");
    // only a reply that ended HERE is announced; leaving the conversation is not «اكتمل» (review M-3)
    else if (!replyRun && lastRun.current && lastRun.current.conv === conv) say(activity.phase === "stopped" ? "أُوقف الرد" : activity.phase === "reply_failed" ? "تعذّر رد باشت" : "اكتمل رد باشت");
    lastRun.current = replyRun ? { id: replyRun, conv } : null;
  }, [replyRun, activity.phase]); // eslint-disable-line react-hooks/exhaustive-deps -- conv is read with the run, not a trigger
  // review I-6: the log is silent, so a new approval request is announced here (the resume-guard card included)
  // m-2: by REQUEST id (ids are unique across conversations): a request is said once on this page, so returning to a conversation
  // whose request still waits says nothing again; a new one there (or anywhere) is said
  const announcedApprovals = useRef(new Set<string>());
  const onApprovals = useCallback((ids: string[]) => {
    const fresh = ids.filter((id) => !announcedApprovals.current.has(id));
    fresh.forEach((id) => announcedApprovals.current.add(id));
    if (fresh.length) say("طلب ينتظر موافقتك");
  }, [say]);
  // B1: a picked search hit opens once its conversation is on screen
  useEffect(() => {
    if (!jump || basht.messages === null || engineKey !== jump.key) return;
    setJump(null); void basht.jumpTo(jump.id);
  }, [jump, basht.messages, engineKey]); // eslint-disable-line react-hooks/exhaustive-deps
  // While BASHT is unreachable, re-check health every 20 s so sending unlocks by itself when it is back.
  useEffect(() => {
    if (!bashtOn || engineUp) return;
    const t = setInterval(refreshHealth, 20_000);
    return () => clearInterval(t);
  }, [bashtOn, engineUp, refreshHealth]);
  useEffect(() => () => abortRef.current?.abort(), []);
  useEffect(() => () => { if (preview) URL.revokeObjectURL(preview.url); }, [preview]);

  /** The voice panel takes the microphone: a composer voice note still recording is cancelled (never kept running behind it). */
  /** The conversation a voice session was opened in: its turns go there even if another one is opened meanwhile (review I3, §3.6). */
  const voiceKey = useRef<string>(LEGACY_TID);
  const openVoice = (autostart = false) => { recorder.cancel(); voiceKey.current = convKeyRef.current; setVoiceAuto(autostart); setVoice(true); };
  const closeVoice = () => { setVoice(false); setVoiceAuto(false); };
  // B5: the draft stays with its conversation (lib/drafts); a switch writes it to the device at once
  const resetComposer = () => { dictation.abort(); recorder.cancel(); notes.current?.cancel(); drafts().flush(); setAttachments([]); setNotice(""); };
  /** B4: open one of the owner's conversations in the writable view. */
  const goThread = (t: string) => {
    resetComposer(); setListNotice("");
    if (voice && convKeyRef.current !== t) closeVoice(); // a voice session never follows the owner into another conversation
    setTid(t); setView({ kind: "main" }); setSheet(false); if (params.get("t")) router.replace("/chat", { scroll: false });
  };
  const go = (v: View) => {
    resetComposer(); setView(v); setSheet(false);
    const t = v.kind === "archive" ? v.id : null;
    if ((params.get("t") ?? null) !== t) router.replace(t ? `/chat?t=${t}` : "/chat", { scroll: false });
  };

  /** A suggestion or quick command fills the composer only (never sends): into an empty draft as is, after an existing one. */
  const fillDraft = (t: string) => { const d = drafts(); if (d.get(convKeyRef.current).trim()) d.append(convKeyRef.current, t); else d.set(convKeyRef.current, t); };
  /** Records a local event in the conversation's own on-device thread (created on first use). */
  const local = async (text: string, extra: { role?: Message["role"]; attachments?: Attachment[]; browser?: BrowserRef } = {}) => {
    const r = await runCommand("chat.send", { threadId: null, main: true, text, ...extra, ...(threadsOn && tid !== LEGACY_TID ? { tid } : {}) });
    return r.status === "executed" ? r.data : null;
  };

  /** Conversations with a send in flight — set at the tap itself, before the screen re-renders (a second tap never sends twice). */
  const sendingIn = useRef(new Set<string>());
  const send = async () => {
    const raw = drafts().get(convKey); // B5: the conversation's own draft (lib/drafts)
    const text = raw.trim();
    const photos = bashtOn ? pics.images : [];
    // same barrier as the send button (Enter submits here too): never send while photos are still being prepared
    if (bashtOn && pics.preparing) { setNotice("انتظر حتى تُجهَّز الصور، ثم أرسل."); return; }
    // B7: documents ride with the message once uploaded (and read); the send waits for the ones still on their way
    const docFiles = filesOn && docs.queue ? docs.queue.ready() : [];
    const docsOpt = docFiles.length ? { files: docFiles } : {};
    if (filesOn && docs.summary.busy) { setNotice("انتظر حتى يكتمل رفع الملفات، ثم أرسل."); return; }
    if (filesOn && docs.summary.blocked) { setNotice("ملف لم يكتمل رفعه: أكمل رفعه أو أزله، ثم أرسل."); return; }
    if (docFiles.length && raw.length > MAX_MESSAGE_WITH_FILES) { setNotice("مع الملفات يمكن أن تكون رسالتك 7,000 حرف على الأكثر: اختصرها أو أرسلها دون الملفات."); return; }
    if ((!text && !attachments.length && !photos.length && !docFiles.length) || busy || view.kind !== "main") return;
    // review I2: this send belongs to the conversation it was made from, whatever is open when its answer comes back
    const sendKey = convKey;
    if (sendingIn.current.has(sendKey)) return;
    sendingIn.current.add(sendKey);
    // The documents are committed to this send NOW (before the tap's task yields, a quick command runs or a confirmation is asked): until the send's
    // outcome is known they cannot be removed (nor deleted on the server). Released in the outer `finally` on every exit; a handed-off one is gone by then.
    const docIds = docFiles.map((f) => f.id);
    docs.queue?.lock(docIds);
    // perf (verifier round 2): the tap's own task ends here — the send's work and the screen's re-render run in the next task, so a
    // phone never shows one long task at the tap (the text sent is the draft as it was at the tap: `raw`)
    await new Promise<void>((r) => setTimeout(r, 0));
    const stillHere = () => convKeyRef.current === sendKey;
    /** The text became a send record (or a quick command ran): it leaves THIS conversation's draft at once, whatever is open now —
     *  it lives in the sent bubble (or the «غير مؤكدة» one) from here, so it can never go a second time with a new id. */
    const clearSent = () => drafts().consume(sendKey, raw);
    // the busy look is a transition: React renders it in slices, never as one long task (the ref above already blocks a second send)
    startTransition(() => setBusyFor(sendKey, true)); dictation.abort(); listApi.current?.toBottom(); // a send goes to the end at once
    try {
      const quick: QuickReply = text ? await runQuickCommand(text) : { handled: false };
      // Free text needs a brain that is really reachable: otherwise nothing is recorded as sent and the draft stays.
      // B4: an archived conversation (by the engine after 30 days idle, or by the owner) takes nothing until it is restored
      if (!quick.handled && (text || photos.length || docFiles.length) && (autoArchived || ownerArchived)) { setNotice(autoArchived ? THREAD_TEXT.autoArchived + " استعدها أولًا." : THREAD_TEXT.ownerArchived); return; }
      if (!quick.handled && (text || photos.length || docFiles.length) && !ready) {
        if (bashtOn && !engineUp) refreshHealth(); // re-check now: the engine may be back
        setNotice(bashtOn ? (basht.gate === "locked" ? "افتح جلسة باشت أولًا برمز المالك؛ لم تُرسل رسالتك." : "باشت غير متصل الآن؛ لم تُرسل رسالتك. ستبقى في مربع الكتابة.")
          : "لم يُفعَّل محرك باشت على الخادم بعد؛ لم تُرسل رسالتك.");
        return;
      }
      const executed = phaseForQuick(quick); // a local command that really ran (or failed) — distinct from a model reply
      if (executed) setAgentPhase(executed);
      if (quick.reminderOffer) setOffer(quick.reminderOffer);
      // On this device: a quick command and its result, attachments, and (with direct Claude) the message itself.
      const keepLocally = quick.handled || claudeOn;
      const id = keepLocally ? await local(text, { attachments }) : attachments.length ? await local("", { attachments }) : mainThread?.id ?? null;
      if (keepLocally && !id) {
        // a quick command has ALREADY run: clear it so a retry can never repeat its effect (no duplicate task/reminder)
        if (quick.handled) { clearSent(); setAttachments([]); setNotice("نُفّذ الأمر، لكن تعذر حفظه في المحادثة على هذا الجهاز."); }
        else setNotice("تعذر حفظ الرسالة على هذا الجهاز.");
        return;
      }
      setAttachments([]); setNotice("");
      // «/متصفح»: only a card is added. The page is opened when (and only if) the user presses «السماح وتشغيل» on it.
      if (quick.browserOffer) {
        const interactive = quick.browserOffer.mode === "interactive";
        await local(interactive ? "طلب جلسة متصفح تفاعلية (اختبار)" : "طلب تصفح تجريبي (قراءة فقط): " + quick.browserOffer.url,
          { role: "system", browser: interactive ? { url: "", mode: "interactive", state: "offer" } : { url: quick.browserOffer.url, state: "offer" } });
      }
      // «/انقر …» «/اكتب …» «/افتح …» «/اقرأ»: handed to the newest ACTIVE session card, which submits it like its own form does.
      if (quick.browserAction) {
        const card = [...(threadsStore.getSnapshot().find((t) => t.main)?.messages ?? [])].reverse().find((m) => m.browser?.mode === "interactive" && m.browser.state === "started");
        if (card) dispatchSessionAction({ messageId: card.id, action: quick.browserAction });
        else await local("لا توجد جلسة متصفح تفاعلية نشطة. ابدأ واحدة بالأمر: /متصفح تفاعلي", { role: "system" });
      }
      // a handled quick command (incl. the browser card) is final: it is never forwarded to a model (review F4)
      if (quick.handled) { if (quick.reply) await local(quick.reply, { role: "system" }); clearSent(); }
      else if (ready && (text || photos.length || docFiles.length)) {
        if (bashtOn) {
          // B2: a model that does not read images would never see them — say so before sending
          if (photos.length && modelReadsImages(model.state?.model.id, model.models) === false
            && !(await confirm({ title: "النموذج الحالي لا يقرأ الصور", message: "لن يرى باشت الصور مع هذا النموذج. يمكنك اختيار نموذج يقرأ الصور من زر النموذج، أو الإرسال على أي حال.", confirmLabel: "إرسال على أي حال" }))) return;
          pics.lock(photos.map((p) => p.id)); // until accepted, the sent photos cannot be removed or revoked (ownership in transit)
          try { await basht.send(text, photos, threadsOn ? { tid: sendKey, ...docsOpt } : {}); clearSent(); pics.clear(photos.map((p) => p.id)); // the draft is cleared only once BASHT accepted the turn (B4: or recorded it as unknown/interrupted)
            if (docFiles.length) docs.queue?.handOff(docFiles.map((f) => f.id)); } // the documents now belong to the message
          catch (e) { pics.unlock(photos.map((p) => p.id)); docs.queue?.unlock(docFiles.map((f) => f.id)); if (stillHere() && !(e instanceof ThreadError && e.code === "busy")) setAgentPhase("reply_failed");
            // B7: a staged document the API can no longer use (expired, already sent) is uploaded again; the reason is said in clear Arabic
            const fileReason = docFiles.length && kit && e instanceof ThreadError ? kit.sendFileRefusal(e.code, e.extra.reason) : undefined;
            if (fileReason) { if (fileReason.restage) docs.queue?.restage(docFiles.map((f) => f.id)); if (stillHere()) setNotice(fileReason.text); return; }
            // B4: the busy line names the other conversation itself (BusyElsewhere); an engine archive shows its banner
            if (e instanceof ThreadError && e.code === "archived") void threadList.reload("active");
            if (stillHere()) setNotice(e instanceof ThreadError && e.code === "busy" ? "" : e instanceof Error ? e.message : "تعذّر الإرسال إلى باشت.");
          }
        } else if (id) {
          // Direct Claude (CHAT-AI-1) backing the same conversation: the server owns its context, keyed by this thread's id.
          clearSent();
          const ctl = new AbortController();
          abortRef.current = ctl;
          const keep = async (reply: string) => { if (reply.trim()) await runCommand("chat.send", { threadId: id, text: reply, role: "assistant" }, { origin: "assistant", mode: "execute" }); };
          let first = true;
          try {
            await ensureClaudeSession(prompt);
            setAgentPhase("thinking");
            setStreaming({ threadId: id, text: "" });
            const onDelta = (_d: string, all: string) => { if (first) { first = false; setAgentPhase("responding"); } setStreaming({ threadId: id, text: all }); };
            // the server keeps Claude's context per conversation (capped): when it is full, continue in a fresh one, once
            let cid = threadsStore.getSnapshot().find((t) => t.id === id)?.claudeId ?? id;
            const out = await assistantService.chat(cid, text, { signal: ctl.signal, onDelta }).catch(async (e: unknown) => {
              if (!(e instanceof AssistantRequestError && e.code === "conversation_full")) throw e;
              const r = await runCommand("chat.claude.rotate", { id });
              if (r.status !== "executed") throw e;
              cid = r.data;
              await runCommand("chat.send", { threadId: id, text: "بدأ سياق جديد للمحادثة لدى Claude؛ الرسائل السابقة باقية هنا.", role: "system" });
              return assistantService.chat(cid, text, { signal: ctl.signal, onDelta });
            });
            await keep(out.text);
            setAgentPhase(out.stopped ? "stopped" : "replied");
            if (out.stopped) await runCommand("chat.send", { threadId: id, text: "أُوقف الرد بناءً على طلبك.", role: "system" });
          } catch (e) {
            setAgentPhase("reply_failed");
            await keep((e as { partial?: string }).partial ?? "");
            await runCommand("chat.send", { threadId: id, text: e instanceof AssistantRequestError ? e.message : e instanceof Error ? e.message : "تعذر الحصول على رد.", role: "system" });
          } finally { setStreaming(null); abortRef.current = null; }
        }
      } else clearSent();
    } finally { docs.queue?.unlock(docIds); setBusyFor(sendKey, false); sendingIn.current.delete(sendKey); }
  };

  /** A voice note: recorded here, transcribed by the engine, then sent to BASHT as the owner's message (marked as a voice note).
   *  Nothing is claimed as sent unless BASHT accepted it; if sending fails the transcript stays in the composer. Switching
   *  conversations or leaving the screen cancels it (createVoiceNotes): a late transcript is then never sent or written anywhere. */
  const sendable = useRef(false);
  sendable.current = ready && !basht.live; // read when the transcript is back, not when the note started
  const notes = useRef<ReturnType<typeof createVoiceNotes> | null>(null);
  const noteDeps = useRef({ basht, lapsed, toast });
  noteDeps.current = { basht, lapsed, toast };
  notes.current ??= createVoiceNotes({
    transcribe: async (audio, signal) => {
      try { const t = await bashtClient.transcribe(audio, signal); voiceAvailability.set("transcribe", "yes"); return t; }
      catch (e) { if (e instanceof BashtError && e.code === "voice_unavailable" && isDurableVoiceFailure(e.reason, e.reasonGiven)) voiceAvailability.set("transcribe", "no", e.reason); throw e; }
    },
    canSend: () => sendable.current,
    send: async (text) => { try { await noteDeps.current.basht.send(text); } catch (e) { setAgentPhase("reply_failed"); throw e; } },
    setDraft: (t) => drafts().append(convKeyRef.current, t), // B5: a transcript that could not go is added to the draft, never replacing it
    setNotice, setBusy: setNoteBusy,
    onError: (e) => noteDeps.current.lapsed(e),
    onLimit: () => noteDeps.current.toast("بلغ التسجيل حده (3 دقائق)، فأُرسل حتى هنا."),
  });
  useEffect(() => () => notes.current?.cancel(), []);
  const recordNote = async () => {
    if (recorder.recording || noteBusy) return;
    setNotice(""); dictation.abort();
    const r = await recorder.record({ maxMs: MAX_NOTE_MS });
    if (!r.audio) return; // cancelled, or the mic could not start (recorder.error says why)
    await notes.current?.run(r.audio, r.ended);
  };
  /**
   * The live voice session: one owner turn (a voice note) and BASHT's finished reply, in this same conversation.
   * B8-2: `askStream` also forwards the reply as it is being written (the poller's live bubble text, cumulative) so BASHT's voice
   * can start on the first sentence. Partials arrive only while the voice conversation is the one on screen; otherwise the whole
   * reply arrives at the end and is spoken then (still with the short first chunk).
   */
  const liveRef = useRef(basht.live);
  liveRef.current = basht.live;
  const partialSink = useRef<{ id: string | null; cb: (text: string) => void } | null>(null);
  const deliverPartial = () => {
    const s = partialSink.current, l = liveRef.current;
    if (s?.id && l && l.runId === s.id && l.text) s.cb(l.text);
  };
  useEffect(deliverPartial, [basht.live?.text, basht.live?.runId]);
  const askVoice = async (text: string, sink: { id: string | null; cb: (text: string) => void } | null) => {
    if (basht.live) throw new Error("باشت ينفّذ طلبًا سابقًا الآن؛ انتظر حتى يكتمل.");
    if (sink) partialSink.current = sink;
    try {
      const id = await basht.send(text, [], threadsOn ? { tid: voiceKey.current } : {});
      if (sink) { sink.id = id; deliverPartial(); }
      const end = await basht.waitRun(id);
      if (end.status === "done" && end.text.trim()) return end.text;
      throw new Error(end.status === "stopped" ? "أُوقف الرد." : "تعذّر الحصول على رد باشت.");
    } finally { if (sink && partialSink.current === sink) partialSink.current = null; }
  };
  const liveVoice = {
    ready: voiceOn && engineUp,
    ask: (text: string) => askVoice(text, null),
    askStream: (text: string, onPartial: (cumulative: string) => void) => askVoice(text, { id: null, cb: onPartial }),
  };

  const unlock = async (e: FormEvent) => {
    e.preventDefault();
    if (!code.trim()) return;
    if (await basht.unlock(code.trim())) { setCode(""); setNotice(""); } else setNotice("رمز الوصول غير صحيح أو تجاوزت عدد المحاولات.");
  };

  /** `localOnly` (review I-3): the «+» sheet's «ملف · يُحفظ على جهازك فقط» — whatever is picked, a picture included, is kept on this
   *  device (Files library) and never goes to BASHT. */
  const addFiles = async (list: FileList | File[] | null, { localOnly = false }: { localOnly?: boolean } = {}) => {
    if (!list?.length) return;
    let files = Array.from(list);
    // B2: with BASHT on, photos go to BASHT (prepared on this device); other files stay on the device as before
    const docsSoon = bashtOn && files.some((f) => !f.type.startsWith("image/"));
    if (bashtOn && !localOnly) { files = await pics.take(files); if (!files.length) { for (const r of [picker, photoPicker, cameraPicker, filePicker]) if (r.current) r.current.value = ""; return; } }
    if (tooLarge(files)) { setNotice("الحد الأقصى لكل ملف 25 ميجابايت."); return; }
    try {
      const items = toLocalFiles(files);
      await putFiles(items);
      setAttachments((old) => [...old, ...items.map(({ id, name }) => ({ id, name }))]);
      setNotice(localOnly ? "حُفظ على جهازك فقط (ملفاتي)؛ لا يُرسل إلى باشت." : docsSoon ? "إرسال المستندات إلى باشت قريبًا؛ حُفظ الملف على جهازك فقط (ملفاتي). الصور تُرسل." : "");
    } catch { setNotice("تعذر حفظ المرفق محلياً. قد تكون مساحة المتصفح ممتلئة."); }
    finally { for (const r of [picker, photoPicker, cameraPicker, filePicker]) if (r.current) r.current.value = ""; }
  };
  /** B7 «إلى باشت» (files_v1): documents are checked here and uploaded at once; photos go the photo way; Office files without the
   *  extractor stay on this device («محلي فقط», said plainly); anything refused says why, by name. */
  const addToBasht = async (list: FileList | File[] | null) => {
    const picked = list ? Array.from(list) : [];
    if (bashtFilePicker.current) bashtFilePicker.current.value = "";
    if (!picked.length || !docs.queue || !kit) return;
    const officeLocal = caps7.filesOffice ? [] : picked.filter((f) => { const k = kit.kindByName(f.name, f.type); return "kind" in k && kit.isOfficeKind(k.kind); });
    const r = await docs.queue.add(picked.filter((f) => !officeLocal.includes(f)), { limits: fileLimits, office: caps7.filesOffice });
    if (r.images.length) await addFiles(r.images);
    const notes = r.refused.map((x) => `«${x.name}»: ${x.text}`);
    if (officeLocal.length) { await addFiles(officeLocal, { localOnly: true }); notes.push("ملفات Word وExcel وPowerPoint: محلي فقط الآن — حُفظت على جهازك (ملفاتي) ولا يقرؤها باشت بعد."); }
    setNotice(notes.join(" · "));
  };
  const openAttachment = async (a: Attachment) => {
    try {
      const f = await getFile(a.id);
      if (!f) { setNotice("المرفق غير موجود في مكتبة الجهاز؛ ربما حُذفت بيانات الموقع."); return; }
      const kind = f.type.startsWith("image/") ? "image" : f.type === "application/pdf" ? "pdf" : null;
      if (!kind) { downloadBlob(f.file, f.name); return; }
      setPreview({ name: f.name, url: URL.createObjectURL(f.file), kind });
    } catch { setNotice("تعذر فتح المرفق. حاول إعادة فتح الصفحة."); }
  };

  /** B5 the header's «محادثة جديدة»: with independent conversations (B4) a new conversation (never a reset); otherwise B1's reset. */
  const newThread = async () => {
    if (!threadsOn) { await startNew(); return; }
    try { const t = await threadList.create(); goThread(t.tid); toast("بدأت محادثة جديدة"); } catch (e) { toast(e instanceof Error ? e.message : "تعذّر إنشاء المحادثة", "error"); }
  };
  /** B1 «محادثة جديدة»: a fresh context for the app conversation; nothing is deleted and earlier messages stay readable above the divider. */
  const startNew = async () => {
    if (!(await confirm({ title: "بدء محادثة جديدة؟", message: "يبدأ باشت سياقًا جديدًا لمحادثة التطبيق. لا يُحذف شيء: الرسائل السابقة تبقى قابلة للقراءة أعلى الخط الفاصل.", confirmLabel: "محادثة جديدة" }))) return;
    const e = await basht.newConversation();
    toast(e ?? "بدأت محادثة جديدة", e ? "error" : "ok");
  };
  const onRename = async (t: Thread) => {
    const title = await prompt({ title: "إعادة تسمية المحادثة", label: "الاسم", initial: t.title, maxLength: 80 });
    if (title) await runCommand("chat.rename", { id: t.id, title });
  };
  const onDelete = async (t: Thread) => {
    if (!(await confirm({ title: "حذف المحادثة؟", message: `سيتم حذف «${t.title}» ورسائلها نهائياً من هذا الجهاز. لن تُحذف المرفقات من مكتبة الملفات.`, confirmLabel: "حذف", tone: "danger" }))) return;
    await runCommand("chat.remove", { id: t.id }); if (view.kind === "archive" && view.id === t.id) go({ kind: "main" });
    // the Claude copy of this conversation lives on the server: remove it too (best effort; a 404 just means it never reached Claude)
    const gone = await assistantService.removeConversation(t.id).then(() => true, (e: unknown) => e instanceof AssistantRequestError && (e.code === "not_found" || e.code === "unauthorized" || e.code === "disabled"));
    toast(gone ? "حُذفت المحادثة" : "حُذفت محليًا، لكن تعذر حذف نسختها على الخادم. أعد المحاولة لاحقًا.", gone ? "ok" : "error");
  };
  // browser task cards: persist the patch as before; a real started → done transition is an executed-task outcome
  const updateBrowser = (threadId: string, m: Message, patch: Partial<BrowserRef>) => {
    const phase = phaseForBrowser(m.browser, patch);
    if (phase) setAgentPhase(phase);
    void runCommand("chat.browser.update", { threadId, id: m.id, patch });
  };
  const copy = async (text: string) => {
    try { await navigator.clipboard.writeText(text); toast("تم النسخ"); } catch { toast("تعذر النسخ. حدّد النص وانسخه يدوياً.", "error"); }
  };
  const editMsg = async (threadId: string, m: Message) => {
    const text = await prompt({ title: "تعديل الرسالة", label: "النص", initial: m.text, multiline: true });
    if (text) await runCommand("chat.message.edit", { threadId, id: m.id, text });
  };
  const deleteMsg = async (threadId: string, m: Message) => {
    if (!(await confirm({ title: "حذف الرسالة؟", confirmLabel: "حذف", tone: "danger" }))) return;
    await runCommand("chat.message.remove", { threadId, id: m.id });
  };

  /** A message kept on this device (the conversation's local events, or an archived thread). */
  const localBubble = (threadId: string, m: Message) => (
    // Codex P2: an id, so the reading-position anchor (message-list: article[id]) covers the device-local conversations too (the
    // direct-Claude fallback, the archive); «l-» never meets an engine row's «m-»
    <article key={m.id} id={m.id ? "l-" + m.id : undefined} className={"bubble " + (m.role ?? "user")}>
      <MsgHeading who={(m.role ?? "user") === "user" ? "أنت" : m.role === "system" ? "النظام" : "باشت"} at={m.created} />
      {m.role && m.role !== "user" && <span className="who">{m.role === "system" ? <><Icon name="info" size={14} />النظام</> : <><BrandMark size="xs" />باشت</>}</span>}
      {m.browser
        ? (m.browser.mode === "interactive"
          ? <BrowserSessionCard browser={m.browser} messageId={m.id} onChange={(patch) => updateBrowser(threadId, m, patch)} />
          : <BrowserCard browser={m.browser} onChange={(patch) => updateBrowser(threadId, m, patch)} />)
        : m.role === "assistant" ? <MessageBody text={m.text} /> : m.text}
      {m.attachments?.map((a) => (
        <div key={a.id} style={{ marginBlockStart: 6 }}>
          <button className="attach-chip" onClick={() => void openAttachment(a)} aria-label={"فتح المرفق " + a.name}><Icon name="clip" size={16} /><span>{a.name}</span></button>
          <small className="muted" style={{ display: "block" }}>على هذا الجهاز فقط</small>
        </div>
      ))}
      <div className="meta">
        <time className="num" dateTime={new Date(m.created).toISOString()}>{formatTime(m.created)}{m.edited ? " · معدّلة" : ""}</time>
        {m.text && <button className="icon-btn sm" onClick={() => void copy(m.text)} aria-label="نسخ الرسالة"><Icon name="copy" size={16} /></button>}
        {(m.role ?? "user") === "user" && <button className="icon-btn sm" onClick={() => void editMsg(threadId, m)} aria-label="تعديل الرسالة"><Icon name="edit" size={16} /></button>}
        <button className="icon-btn sm" onClick={() => void deleteMsg(threadId, m)} aria-label="حذف الرسالة"><Icon name="trash" size={16} /></button>
      </div>
    </article>
  );
  /** A sent photo message whose row is not in the history (yet): the owner's own bubble from this device, never silently dropped. */
  const pendingBubble = (p: PendingLocal) => {
    const parsed = parseVoiceNote(p.text);
    return (
      <article key={"p-" + p.clientMsgId} className="bubble user">
        <MsgHeading who="أنت" at={p.sentAt} />
        {parsed.text}
        {p.status === "loading" && <span className="media-thumb loading" aria-busy="true" aria-label="جارٍ تحميل الصورة" />}
        <MessageMedia sessionKey={null} messageId={null} media={[]} local={p.images} localFailed={p.status === "failed"} onOpen={openViewer} onRetry={retryMedia} localOnly />
        <div className="meta"><time className="num" dateTime={new Date(p.sentAt).toISOString()}>{formatTime(p.sentAt)}</time></div>
      </article>
    );
  };
  /** A message from BASHT's own record (the engine): read here, kept there. */
  const engineBubble = (m: BashtMessage, key: string, sk: string | null = engineKey, idx = -1) => {
    if (m.kind === "reset") return <ResetDivider key={key} at={m.at} />;
    const lk = idx >= 0 ? localRowKey(m, idx) : null;
    const localState = lk && localMedia.loadingRows.has(lk) ? "loading" : lk && localMedia.failedRows.has(lk) ? "failed" : lk && localMedia.byRow.has(lk) ? "ready" : "none";
    const view = engineRowView(m, parseVoiceNote, localState); // placeholder-only text is no caption; the provider's quota notice reads in clear Arabic
    const note = { voice: view.voice, text: view.text };
    const noText = view.noText;
    const localImgs = idx >= 0 ? localMedia.byRow.get(localRowKey(m, idx)) : undefined;
    return (
    <article key={key} id={m.id ? "m-" + m.id : undefined} className={"bubble " + m.role + (m.id && m.id === basht.focusId ? " focused" : "")}>
      <MsgHeading who={m.role === "assistant" ? "باشت" : m.role === "system" ? "النظام" : "أنت"} at={m.at} />
      {m.role === "assistant" && <span className="who"><BrandMark size="xs" />باشت</span>}
      {m.role === "assistant" && m.resumed && <ResumedTag />}
      {note.voice && <span className="voice-tag"><Icon name="mic" size={13} />رسالة صوتية</span>}
      {m.role === "assistant" ? <MessageBody text={view.assistantText} /> : note.text}
      {sk && <MessageMedia sessionKey={sk} messageId={m.id} media={m.media} local={localImgs} ownerNoText={noText} localFailed={view.localFailed} onOpen={openViewer} onRetry={retryMedia} />}
      {m.role === "assistant" && m.fallback?.to && (
        <small className="model-fallback" role="note">↪ نموذج احتياطي: <bdi>{replyModelName(null, m.fallback.to, model.models)}</bdi>{m.fallback.reason ? ` (${reasonLabel(m.fallback.reason)})` : ""}</small>
      )}
      <div className="meta">
        {m.at > 0 && <time className="num" dateTime={new Date(m.at).toISOString()}>{formatTime(m.at)}</time>}
        {m.role === "assistant" && m.model && m.provider !== "openclaw" && <small className="model-tag" title={m.provider ? `${m.provider}/${m.model}` : m.model}>{replyModelName(m.provider, m.model, model.models)}</small>}
        {m.role === "assistant" && <ListenButton id={m.id || key} text={m.text} />}
        {note.text && <button className="icon-btn sm" onClick={() => void copy(note.text)} aria-label="نسخ الرسالة"><Icon name="copy" size={16} /></button>}
      </div>
    </article>
    );
  };

  // M: the app conversation's model, read from the engine (refreshed after each reply and each change; never polled)
  const model = useBashtModel(bashtOn && basht.gate === "open", !!basht.live, threadsOn ? tid : undefined);
  // B04: the model that really executed the last reply, next to the selected one. Unknown stays unknown (nothing is claimed).
  const lastReplyRow = useMemo(() => [...(basht.messages ?? [])].reverse().find((m) => m.role === "assistant" && m.model && m.provider !== "openclaw") ?? null, [basht.messages]);
  const head = useMemo(() => headerModel(model.supported ? model.state : null, model.models, lastReplyRow), [model.supported, model.state, model.models, lastReplyRow]);
  // B5 (D-B5-1): the header's chip — this conversation's model as the engine reports it; the fallback shows here as a warning
  // (it replaced the «آخر رد نفّذه» strip), under the reply («↪ نموذج احتياطي») and in the sheet
  const chip = view.kind === "main" && bashtOn && basht.gate === "open" ? chipModel(model.state, model.models, head, { supported: model.supported, offline: !engineUp,
    fellBack: !!(lastReplyRow?.fallback?.to || model.state?.fallback?.to || model.state?.model.source === "fallback") }) : null;
  // Perf: the timeline's bubbles are rebuilt only when the messages (or the model names they show) change. A keystroke, a poll of
  // the live reply or a status update reuses the same elements, so React skips every existing bubble (measured, iPhone emulation:
  // 90 → 15 component renders per keystroke with a 50-message page, 465 → 15 with 300). A bubble that reads other state must add it here.
  // engine rows are keyed by their engine id (stable when earlier rows load above them: a reply being played keeps its «إيقاف»);
  // index + time only for a row without an id
  /** The rows' React keys (lib/row-keys): BASHT's reply by its RUN — only the run's LAST assistant row, and not while that run is
   *  live — so the live bubble (`r-<run>`) and the row that replaces it share one key and the finished reply keeps its DOM (perf, B5);
   *  a tool-use preamble of the same run keeps its engine id (verifier B-1: no duplicate keys). Stable when earlier rows load above. */
  const liveRunKey = view.kind === "main" ? basht.live?.runId ?? null : null;
  const timeline = useMemo(() => {
    const engineRows = items.flatMap((it) => (it.kind === "engine" ? [it] : []));
    const ks = rowKeys(engineRows, liveRunKey);
    const keys = new Map(engineRows.map((it, n) => [it, ks[n]] as const));
    return items.map((it) => (it.kind === "local" ? localBubble(mainThread!.id, it.m)
      : it.kind === "pending" ? pendingBubble(it.p) : engineBubble(it.m, keys.get(it)!, engineKey, it.i)));
  },
    // engineBubble also reads basht.focusId (the focused search hit), engineKey (whose media it fetches) and the local photo copies
    [items, liveRunKey, model.models, basht.focusId, engineKey, localMedia.byRow, localMedia.loadingRows]); // eslint-disable-line react-hooks/exhaustive-deps -- the bubble builders only read stable callbacks besides these

  const others = (threadsOn ? threadHook : basht).sessions.filter((s) => s.key !== APP_SESSION_KEY);
  // B4: a turn ended: the list order (last activity) and the engine's view of the conversation may have changed
  const wasLive = useRef(false);
  useEffect(() => { if (threadsOn && wasLive.current && !threadHook.live) void threadList.reload("active"); wasLive.current = !!threadHook.live; }, [threadsOn, threadHook.live]); // eslint-disable-line react-hooks/exhaustive-deps
  // (stable: the search box re-runs its query only when the text changes)
  const threadSearch = useCallback(async (q: string) => (await threadsClient.search(q)).map((h) => ({ key: threadMediaKey(h.tid), label: listRef.current.byTid(h.tid)?.title ?? (h.tid === LEGACY_TID ? LEGACY_TITLE : "محادثة"),
    message_id: h.messageId, role: h.role, at: h.at, snippet: h.snippet })), []);
  const list = (
    <>
      <div className="stack" style={{ padding: sheet && !desktop ? 12 : 0 }}>
        {threadsOn ? (
          <>
            <ThreadList list={threadList} openTid={view.kind === "main" ? tid : ""} onOpen={goThread} onResetLegacy={threadHook.resetLegacy} runningIn={threadHook.runningIn} disabled={threadHook.gate !== "open"} heading={desktop} notice={listNotice} onDismissNotice={() => setListNotice("")} />
            {others.length > 0 && (
              <ul className="threads" aria-label="محادثات للقراءة فقط">
                {others.map((s) => (
                  <li key={s.key} className="thread-item" aria-current={view.kind === "engine" && view.key === s.key ? "true" : undefined}>
                    <button className="thread-open" onClick={() => go({ kind: "engine", key: s.key })}><strong>{s.label}</strong><small>للقراءة فقط</small></button>
                  </li>
                ))}
              </ul>
            )}
          </>
        ) : <>
        <ul className="threads" aria-label="محادثات باشت">
          <li className="thread-item" aria-current={view.kind === "main" ? "true" : undefined}>
            <button className="thread-open" onClick={() => go({ kind: "main" })}><strong>باشت</strong><small>المحادثة الرئيسية</small></button>
          </li>
          {others.map((s) => (
            <li key={s.key} className="thread-item" aria-current={view.kind === "engine" && view.key === s.key ? "true" : undefined}>
              <button className="thread-open" onClick={() => go({ kind: "engine", key: s.key })}><strong>{s.label}</strong><small>للقراءة فقط</small></button>
            </li>
          ))}
        </ul>
        {bashtOn && basht.gate === "open" && (
          <button type="button" className="btn btn-sm" style={{ justifySelf: "start" }} disabled={basht.resetting || !!basht.live}
            onClick={() => { setSheet(false); void startNew(); }}><Icon name="plus" size={16} />محادثة جديدة</button>
        )}
        </>}
        <h2 className="muted" style={{ fontSize: "var(--fs-sm, .85rem)", margin: "8px 4px 0" }}>الأرشيف المحلي</h2>
        {/* B6-3 (search_v2): the global search over all of the owner's conversations lives in its own dialog; this box then searches the
            local archive only (and says so) */}
        <div className="search"><Icon name="search" size={18} /><input className="input" type="search" aria-label="البحث في المحادثات" placeholder={globalSearch ? "بحث في الأرشيف المحلي" : bashtOn ? "بحث في محادثات باشت والأرشيف" : "بحث في الأرشيف"} value={search} onChange={(e) => setSearch(e.target.value)} /></div>
        {globalSearch && bashtOn && basht.gate === "open" && (
          <button type="button" className="btn btn-sm gs-open" style={{ justifySelf: "start", minHeight: 44 }} disabled={!caps.searchV2} onClick={() => { setSheet(false); openChatsSearch(); }}>
            <Icon name="search" size={16} />بحث في كل المحادثات
          </button>
        )}
        {globalSearch ? null : threadsOn
          ? <BashtSearchResults query={search} enabled={threadHook.gate === "open"} search={threadSearch} onPick={(h) => { goThread(h.key.slice("thread:".length)); setJump({ key: h.key, id: h.message_id }); }} />
          : <BashtSearchResults query={search} enabled={bashtOn && basht.gate === "open"} onPick={(h) => { go(h.key === APP_SESSION_KEY ? { kind: "main" } : { kind: "engine", key: h.key }); setJump({ key: h.key, id: h.message_id }); }} />}
        <div className="seg" role="group" aria-label="نوع القائمة">
          <button aria-pressed={!showArchived} onClick={() => setShowArchived(false)}>المحفوظة</button>
          <button aria-pressed={showArchived} onClick={() => setShowArchived(true)}>المؤرشفة</button>
        </div>
      </div>
      <ul className="threads" aria-label="الأرشيف المحلي">
        {archive.map((t) => (
          <li key={t.id} className="thread-item" aria-current={view.kind === "archive" && view.id === t.id ? "true" : undefined}>
            <button className="thread-open" onClick={() => go({ kind: "archive", id: t.id })}><strong>{t.title}</strong><small className="num">{t.messages.length} رسالة · {formatTime(t.updated ?? t.created)}</small></button>
            <span className="row" style={{ gap: 0 }}>
              <button className="icon-btn sm" onClick={() => void onRename(t)} aria-label={"إعادة تسمية " + t.title}><Icon name="edit" size={17} /></button>
              <button className="icon-btn sm" onClick={() => void runCommand("chat.archive", { id: t.id })} aria-label={(t.archived ? "استعادة " : "أرشفة ") + t.title}><Icon name="archive" size={17} /></button>
              <button className="icon-btn sm" onClick={() => void onDelete(t)} aria-label={"حذف " + t.title}><Icon name="trash" size={17} /></button>
            </span>
          </li>
        ))}
        {hydrated && !archive.length && <li className="empty"><p>{search ? "لا نتائج مطابقة." : "لا محادثات محلية سابقة."}</p></li>}
      </ul>
    </>
  );

  if (!hydrated) return <div className="page"><h1 className="sr-only">باشت</h1><ListSkeleton rows={4} h={56} /></div>;

  const live = view.kind === "main" ? basht.live : null;
  if (stopping && !live && !(streaming && mainThread && streaming.threadId === mainThread.id)) setStopping(false); // the run ended: the button is itself again
  const liveText = live ? stripMediaMarkers(live.text, { streaming: true }) : ""; // no «MEDIA: /path» marker while it streams
  const claudeLive = streaming && mainThread && streaming.threadId === mainThread.id ? streaming : null;
  const title = view.kind === "main" ? (threadsOn ? openThread?.title ?? (tid === LEGACY_TID ? LEGACY_TITLE : "محادثة") : "باشت") : view.kind === "engine" ? others.find((s) => s.key === view.key)?.label ?? "محادثة" : archived?.title ?? "الأرشيف";
  const busyTitle = threadsOn && threadHook.busyIn && threadHook.busyIn !== "other" ? threadList.byTid(threadHook.busyIn)?.title ?? (threadHook.busyIn === LEGACY_TID ? LEGACY_TITLE : null) : null;
  const sub = live ? (live.text ? "يكتب الرد…" : "يفكّر…") : view.kind === "main" ? AGENT_STATE_TEXT[agent].label : view.kind === "engine" ? "للقراءة فقط" : "أرشيف محلي · للقراءة";

  // B5: ONE banner under the header, by a fixed priority (lib/chat-banner)
  const lockedForm = view.kind === "main" && bashtOn && basht.gate === "locked" && auth && !auth.owner_auth;
  const banner = view.kind === "main" ? pickBanner({
    locked: !!lockedForm,
    offline: bashtOn && basht.gate !== "locked" && !engineUp && status.server !== "checking",
    notConfigured: !bashtOn && !claudeOn && status.server !== "checking",
    autoArchived, ownerArchived,
    busyElsewhere: threadsOn && !!threadHook.busyIn,
    searchWindow: bashtOn && basht.windowed,
    // review M-5 / I-C: the conversation's HISTORY could not be read (nothing on screen): one retry. Only the history load sets
    // loadError — a refused stop, send or poll in an empty conversation is the composer's error line, not this banner
    loadFailed: bashtOn && basht.gate === "open" && basht.messages !== null && basht.messages.length === 0 && basht.loadError,
  }) : view.kind === "engine" && bashtOn && basht.windowed ? "searchWindow" : null;
  const bannerNode = banner === "locked" ? (
    <form className="card card-pad stack" onSubmit={unlock} style={{ gap: 10 }}>
      <div className="row"><BrandMark size="sm" /><strong>افتح جلسة باشت</strong></div>
      <small className="muted">محادثة باشت بصلاحيات المالك: أدخل رمز وصول المالك مرة واحدة على هذا الجهاز.</small>
      <div className="row"><input className="input" type="password" autoComplete="current-password" aria-label="رمز وصول المالك" placeholder="رمز وصول المالك" value={code} onChange={(e) => setCode(e.target.value)} style={{ flex: 1 }} />
        <button className="btn btn-primary" type="submit">فتح</button></div>
    </form>
  ) : banner === "offline" ? <Notice tone="warn" role="status">باشت غير متصل الآن. لن تُرسل الرسائل حتى يعود الاتصال؛ الأوامر السريعة تعمل على جهازك.</Notice>
    : banner === "notConfigured" ? <Notice tone="info" role="status">لم يُفعَّل محرك باشت على الخادم بعد. الأوامر السريعة تعمل على جهازك، ولن تُرسل الرسائل الأخرى.</Notice>
    : banner === "autoArchived" || banner === "ownerArchived" ? (
      <ArchivedBanner kind={autoArchived ? "auto" : "owner"} busy={threadList.busy} onRestore={() => {
        const t = openThread;
        const p = autoArchived ? threadList.restoreEngine(tid) : t ? threadList.archive(t, false) : Promise.resolve(null);
        void p.then(() => { setNotice(""); toast("استُعيدت المحادثة"); }, (e: unknown) => toast(e instanceof Error ? e.message : "تعذّرت الاستعادة", "error"));
      }} />
    ) : banner === "busyElsewhere" ? <BusyElsewhere title={busyTitle} onOpen={threadHook.busyIn !== "other" && threadHook.busyIn !== tid ? () => goThread(threadHook.busyIn!) : undefined} onDismiss={threadHook.clearBusy} />
    : banner === "searchWindow" ? <WindowBanner onBack={basht.backToLatest} />
    : banner === "loadFailed" ? (
      <div className="load-failed" role="alert"><span>تعذّر تحميل المحادثة.</span>
        <button type="button" className="btn btn-sm" onClick={() => { refreshHealth(); basht.refresh(); }}>أعد المحاولة</button></div>
    ) : null;

  return (
    <div className="page chat-page" ref={root}>
      {storageError && <Notice tone="warn" role="alert">{storageError}</Notice>}
      {/* B7 (owner decision 2026-12-02): a conversation that received a document stays protected for acting tools after the first minutes too:
          reading, the extractor and plain chat are free; execution/writing/sending ask. A new conversation is free of it (documents never cross). */}
      {filesOn && view.kind === "main" && basht.messages?.some((m) => m.media?.some((x) => x.fileId)) &&
        <Notice tone="info" role="status" data-doc-guard>هذه المحادثة تحوي مستندًا: القراءة والتحليل مفتوحان، وأي تنفيذ أو كتابة أو إرسال يحتاج موافقتك. للعمل بحرية ابدأ محادثة جديدة.</Notice>}
      <div className="chat">
        <aside className="chat-side" aria-label="المحادثات">{desktop && list}</aside>
        <section className="chat-main" aria-label="المحادثة الحالية" {...(filesOn && view.kind === "main" ? {
          // B7: drag and drop on a computer (documents to BASHT, photos the photo way)
          "data-drop": dropping ? "true" : undefined,
          onDragOver: (e: React.DragEvent) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setDropping(true); } },
          onDragLeave: (e: React.DragEvent) => { if (e.currentTarget === e.target) setDropping(false); },
          onDrop: (e: React.DragEvent) => { e.preventDefault(); setDropping(false); void addToBasht(Array.from(e.dataTransfer.files)); },
        } : {})}>
          <ChatHeader title={title} status={sub} tone={live ? "live" : view.kind === "main" ? AGENT_STATE_TEXT[agent].tone : "muted"}
            onOpenThreads={desktop ? undefined : () => setSheet(true)}
            onOpenActions={view.kind !== "archive" && bashtOn ? () => setActionsOpen(true) : undefined}
            chip={chip && <ModelChip chip={chip} onOpen={() => { setModelOpen(true); void model.reload(); }} />}
            onNewThread={view.kind === "main" && bashtOn && basht.gate === "open" ? () => void newThread() : undefined} newDisabled={threadsOn ? threadList.busy : basht.resetting || !!basht.live} />
          <BannerSlot kind={banner}>{bannerNode}</BannerSlot>

          <MessageList ref={listApi} listKey={view.kind === "main" ? "c:" + convKey : view.kind === "engine" ? "e:" + view.key : "a:" + view.id}
            rows={view.kind === "main" ? items.length + (threadsOn ? threadHook.pending.length : 0) + (live || claudeLive ? 1 : 0) /* the reply counts once it lands */ : view.kind === "engine" ? basht.messages?.length ?? 0 : archived?.messages.length ?? 0}
            ready={view.kind === "archive" || !bashtOn || basht.messages !== null} focusId={view.kind === "archive" ? null : basht.focusId ?? null} focusReq={basht.focusReq}
            hasEarlier={view.kind !== "archive" && bashtOn && basht.hasEarlier && basht.messages !== null} loadingOlder={basht.loadingOlder} onLoadEarlier={loadEarlier}
            hasLater={view.kind !== "archive" && bashtOn && basht.hasLater} loadingLater={basht.loadingLater} laterFailed={basht.laterFailed} onLoadLater={loadLater}
            onLatest={backToLatest} windowed={view.kind !== "archive" && bashtOn && basht.windowed}
            announce={announce}>
            {view.kind === "main" && (
              <>
                {bashtOn && basht.gate === "open" && basht.messages === null && <ChatSkeleton />}
                {!items.length && !live && !claudeLive && (bashtOn ? basht.messages !== null || basht.gate !== "open" : true) && (
                  <div className="chat-empty">
                    <BrandMark size="lg" className="chat-empty-mark" />
                    <h2 className="chat-empty-title">مرحبًا، بماذا نبدأ؟</h2>
                    <p className="muted">{threadsOn && tid !== LEGACY_TID ? "محادثة جديدة بسياقها الخاص. شخصية باشت وذاكرته المعتمدة مشتركة."
                      : "اكتب ما تريد إنجازه؛ ينفّذه باشت بصلاحياتك وذاكرته المشتركة، وتبقى الموافقات الحساسة في مساراتها."}</p>
                    {/* tap-to-fill: a suggestion only puts text in the composer; nothing is sent until «إرسال» */}
                    <div className="suggest-grid" role="group" aria-label="اقتراحات للبدء">{STARTERS.map((s) => (
                      <button key={s.label} type="button" className="suggest-card" onClick={() => { fillDraft(s.text); input.current?.focus(); }}>
                        <span><Icon name={s.icon} size={16} />{s.label}</span><small>{s.hint}</small></button>))}</div>
                  </div>
                )}
                {/* ONE keyed list: the history, the unsettled sends and the live turn. The live reply is keyed by its run like the reply row
                    that replaces it, with its body in the same slot, so the finished reply keeps its DOM (no second layout of the text) */}
                {[...timeline,
                  ...(threadsOn ? threadHook.pending.map((p) => (
                  <PendingSendBubble key={"s-" + p.clientMsgId} p={p} now={Date.now()} busy={busy || !!live} acting={threadHook.acting.has(p.clientMsgId)}
                    onView={() => threadHook.refresh()} onSendNow={() => void threadHook.sendNow(p.clientMsgId)} onIgnore={() => void threadHook.ignore(p.clientMsgId)}
                    onCopy={() => { drafts().append(convKey, p.text); toast("أُضيف النص إلى المسودة"); requestAnimationFrame(() => input.current?.focus()); }} />
                  )) : []),
                  ...(live ? [
                    <article key={"lu-" + live.runId} className="bubble user"><MsgHeading who="أنت" at={live.at} />{parseVoiceNote(live.prompt).voice && <span className="voice-tag"><Icon name="mic" size={13} />رسالة صوتية</span>}{parseVoiceNote(live.prompt).text}<LiveImages images={live.images} onOpen={(its, i) => setViewer({ items: its, index: i })} />{live.files && kit && <kit.SentFiles files={live.files} />}</article>,
                    <article key={"r-" + live.runId} className="bubble assistant streaming" aria-busy="true">
                      <MsgHeading who="باشت" at={0} />
                      <span className="who"><BrandMark size="xs" />باشت</span>
                      {false}{false /* the reply row's «resumed» and voice slots: the body stays in the same place */}
                      {liveText ? <MessageBody text={liveText} /> : <span className="muted"><span className="typing" aria-hidden="true"><i /><i /><i /></span> باشت يفكّر…</span>}
                      <RunSteps steps={live.steps} />
                    </article>,
                  ] : [])]}
                {bashtOn && basht.gate === "open" && <ApprovalInlineCard active={!!live} thread={threadsOn ? tid : undefined} onPending={onApprovals} />}
                {claudeLive && (
                  <article className="bubble assistant streaming" aria-busy="true">
                    <span className="who"><BrandMark size="xs" />باشت</span>
                    {claudeLive.text ? <MessageBody text={claudeLive.text} /> : <span className="muted"><span className="typing" aria-hidden="true"><i /><i /><i /></span> باشت يفكّر…</span>}
                  </article>
                )}
              </>
            )}
            {view.kind === "engine" && (basht.messages === null ? <ListSkeleton rows={3} h={48} />
              : basht.messages.length ? basht.messages.map((m, i) => engineBubble(m, `r-${i}-${m.at}`, view.key)) : <Empty icon="chat" title="لا رسائل في هذه المحادثة" />)}
            {view.kind === "archive" && (archived ? archived.messages.map((m) => localBubble(archived.id, m)) : <Empty icon="archive" title="المحادثة غير موجودة" />)}
          </MessageList>

          {view.kind === "main" ? (
            <>
              <input ref={picker} type="file" multiple hidden aria-label="إضافة مرفقات من الجهاز" onChange={(e) => void addFiles(e.target.files)} />
              <input ref={photoPicker} type="file" accept="image/*" multiple hidden aria-label="اختيار صور" onChange={(e) => void addFiles(e.target.files)} />
              <input ref={cameraPicker} type="file" accept="image/*" capture="environment" hidden aria-label="التقاط صورة" onChange={(e) => void addFiles(e.target.files)} />
              <input ref={filePicker} type="file" multiple hidden aria-label="ملف يُحفظ على جهازك فقط" onChange={(e) => void addFiles(e.target.files, { localOnly: true })} />
              {filesOn && <input ref={bashtFilePicker} type="file" multiple hidden accept={PICKER_ACCEPT} aria-label="ملفات إلى باشت" onChange={(e) => void addToBasht(e.target.files)} />}
              <Composer conv={convKey} inputRef={input} onSend={() => void send()}
                onStop={() => void stopReply()}
                running={!!(live || claudeLive)} stopping={stopping} blocked={busy || autoArchived || ownerArchived}
                hasAttachments={attachments.length > 0 || pics.images.length > 0 || (filesOn && docs.summary.count > 0)} preparing={pics.preparing} {...(filesOn && docs.summary.busy ? { uploading: true } : {})}
                {...(filesOn && docs.summary.count > 0 ? { limit: MAX_MESSAGE_WITH_FILES } : {})}
                voice onVoice={() => { primeVoiceFromGesture(); openVoice(true); }}
                attach={<button type="button" className="icon-btn bordered plus-btn" onClick={() => setPlusOpen(true)} aria-label="إضافة إلى الرسالة" aria-haspopup="dialog" title="إضافة إلى الرسالة"><Icon name="plus" size={22} /></button>}
                mic={{ noteMode, recorder, dictation, noteBusy, live: !!live, recordNote: () => void recordNote() }}
                error={notice || pics.error || basht.error || dictation.error || recorder.error}>
                {bashtOn && basht.failedTurn && !live && <RetryBar text={basht.failedTurn.text} images={basht.failedTurn.images} disabled={busy || !ready} onRetry={() => void basht.retry()}
                  {...("files" in basht.failedTurn && basht.failedTurn.files ? { files: basht.failedTurn.files } : {})} />}
                {filesOn && kit && <kit.ComposerFiles queue={docs.queue} maxFiles={fileLimits.maxFiles} />}
                <ComposerImages images={pics.images} preparing={pics.preparing} onRemove={pics.remove} submitting={pics.submitting}
                  modelReads={modelReadsImages(model.state?.model.id, model.models)} modelName={model.state?.model.id ? replyModelName(null, model.state.model.id, model.models) : ""} />
                {attachments.length > 0 && (
                  <div className="row-wrap">
                    {attachments.map((a) => (
                      <span key={a.id} className="attach-chip"><Icon name="clip" size={16} /><span>{a.name}</span>
                        <button className="icon-btn sm" style={{ width: 28, height: 28 }} aria-label={"إزالة المرفق " + a.name} onClick={() => setAttachments((o) => o.filter((x) => x.id !== a.id))}><Icon name="close" size={15} /></button></span>
                    ))}
                  </div>
                )}
              </Composer>
            </>
          ) : (
            <Notice tone="info">{view.kind === "engine" ? "هذه المحادثة للقراءة فقط من التطبيق." : "أرشيف محلي على هذا الجهاز للقراءة؛ الرسائل الجديدة تُكتب في محادثة باشت."}
              {" "}<button className="btn-link" onClick={() => go({ kind: "main" })}>العودة إلى باشت</button></Notice>
          )}
        </section>
      </div>

      <Modal open={sheet && !desktop} onClose={() => setSheet(false)} label="المحادثات والأرشيف" variant="sheet">
        <div className="sheet-card">
          <div className="row" style={{ padding: "10px 12px 0" }}><h2 style={{ flex: 1 }}>المحادثات</h2><button className="icon-btn" onClick={() => setSheet(false)} aria-label="إغلاق"><Icon name="close" size={20} /></button></div>
          <div style={{ overflowY: "auto", display: "grid", alignContent: "start", gap: 8 }}>{list}</div>
        </div>
      </Modal>

      <PlusSheet open={plusOpen && view.kind === "main"} onClose={() => setPlusOpen(false)} photos={photoPicker} camera={cameraPicker} file={filePicker}
        photoCount={pics.images.length} modelReadsImages={bashtOn ? modelReadsImages(model.state?.model.id, model.models) : null}
        onFill={(t) => { fillDraft(t); requestAnimationFrame(() => input.current?.focus()); }}
        {...(filesOn ? { toBasht: { picker: bashtFilePicker, count: docs.summary.count, max: fileLimits.maxFiles, office: caps7.filesOffice } } : {})} />
      <ThreadActions open={actionsOpen} onClose={() => setActionsOpen(false)} title={title} refresh={() => { refreshHealth(); basht.refresh(); }}
        thread={threadsOn && view.kind === "main" ? openThread ?? null : null} list={threadsOn ? threadList : null} onOpen={goThread} onResetLegacy={threadHook.resetLegacy} />

      <BottomSheet open={modelOpen && view.kind === "main"} onClose={() => setModelOpen(false)} label="النموذج والقدرات" title="النموذج" size="large"
        subtitle={threadsOn ? <>لهذه المحادثة فقط · <bdi>{title}</bdi></> : "لمحادثة التطبيق"}>
        <ModelPanel models={model.models} state={model.state} busy={model.busy} error={model.error} conversation={threadsOn ? title : null} replying={!!basht.live}
          onApply={(c) => { void model.apply(c).then((e) => { if (!e) toast(threadsOn ? "تم التطبيق على هذه المحادثة" : "تم التطبيق على محادثة باشت"); }); }} />
      </BottomSheet>

      <Modal open={voice} onClose={closeVoice} label="محادثة صوتية مع باشت" variant="voice">
        <VoicePanel live={liveVoice} autostart={voiceAuto} onClose={closeVoice}
          // a FULL document load (not router.push): only a document request to /chat/call gets its page-scoped CSP (connect-src api.openai.com)
          onCall={voiceOn && b8Caps(engineSnap.status).voiceCall ? () => { closeVoice(); window.location.assign("/chat/call"); } : undefined}
          onUse={(t) => { closeVoice(); setView({ kind: "main" }); drafts().append(convKeyRef.current, t); requestAnimationFrame(() => input.current?.focus()); }} />
      </Modal>

      <Modal open={!!preview} onClose={() => setPreview(null)} label={preview ? "معاينة " + preview.name : "معاينة"}>
        {preview && (
          <div className="dialog-card wide">
            <div className="row"><strong style={{ flex: 1, overflowWrap: "anywhere" }}>{preview.name}</strong><button className="icon-btn" onClick={() => setPreview(null)} aria-label="إغلاق المعاينة"><Icon name="close" size={20} /></button></div>
            {preview.kind === "image"
              // eslint-disable-next-line @next/next/no-img-element
              ? <img className="preview-img" src={preview.url} alt={preview.name} />
              : <iframe className="preview-frame" src={preview.url} title={preview.name} />}
            <a className="btn" href={preview.url} download={preview.name}><Icon name="download" size={18} />تنزيل</a>
          </div>
        )}
      </Modal>
      <MediaViewer items={viewer?.items ?? []} index={viewer?.index ?? null} onIndex={(i) => setViewer((v) => (v ? { ...v, index: i } : v))} onClose={() => setViewer(null)} />
      <ReminderDialog open={!!offer} onClose={() => setOffer(null)} seed={offer?.draft} clarification={offer?.clarification} notes={offer?.notes} />
    </div>
  );
}
