"use client";
/**
 * B6-3: the conversations half of the app's search dialog: the mode switch («في التطبيق» / «في المحادثات»), the `search_v2` read and the
 * conversations search itself. A separate chunk: the shell loads it only when the dialog opens on a server whose BASHT chat is configured,
 * and the heavy part (GlobalSearch: Arabic folding, results) only when the owner is in «في المحادثات». Renders nothing — and reports
 * `{ chats: false, v2: false }` — until the capability says search_v2 is on.
 */
import { lazy, Suspense, useEffect, useState } from "react";
import { watchSearchV2 } from "@/lib/search-cap";
import { handOffFilesQuery, watchFilesCap } from "@/lib/files-cap";
import type { GlobalHit } from "@/lib/basht-threads";

const GlobalSearch = lazy(() => import("./global-search"));
export type LayerState = { chats: boolean; v2: boolean };

export default function ChatsLayer({ initialMode, onState, onOpen }: { initialMode: "app" | "chats"; onState: (s: LayerState) => void; onOpen: (h: GlobalHit | null, href: string) => void }) {
  const [v2, setV2] = useState(false);
  const [seen, setSeen] = useState(false);
  const [mode, setMode] = useState<"app" | "chats">(initialMode);
  useEffect(() => watchSearchV2((on) => { setV2(on); if (on) setSeen(true); }), []);
  // B7: files by name in the same search (files_v1); a file hit opens «ملفاتي · مع باشت» on it (the name handed over in memory, not a URL)
  const [files, setFiles] = useState(false);
  useEffect(() => watchFilesCap((c) => setFiles(c.on)), []);
  // the switch and the box stay mounted while the capability flaps (an outage of the engine): they are disabled, never swapped
  const shown = v2 || seen;
  const chats = shown && mode === "chats";
  useEffect(() => { onState({ chats, v2: shown }); }, [chats, shown]); // eslint-disable-line react-hooks/exhaustive-deps -- onState is the parent's setter
  if (!shown) return null;
  return (
    <>
      <div className="seg gs-mode" role="group" aria-label="نطاق البحث" style={{ marginBottom: 10 }}>
        <button type="button" aria-pressed={!chats} onClick={() => setMode("app")}>في التطبيق</button>
        <button type="button" aria-pressed={chats} onClick={() => setMode("chats")}>في المحادثات</button>
      </div>
      {chats && <Suspense fallback={null}><GlobalSearch onOpen={onOpen} autoFocus disabled={!v2}
        {...(files ? { onOpenFile: (f: { name: string }) => { handOffFilesQuery(f.name); onOpen(null, "/files?tab=basht"); } } : {})} /></Suspense>}
    </>
  );
}
