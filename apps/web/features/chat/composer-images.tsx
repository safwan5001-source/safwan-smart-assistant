"use client";
/**
 * B2 photos in: the composer's attach button (the same clip button and picker — on iPhone it offers Photo Library, Take Photo and
 * Files). With BASHT on, pictures are prepared here (downscaled, re-encoded: no EXIF/location) and wait as thumbnails until send;
 * other files keep the existing on-device behaviour (Files library) with an honest «قريبًا» note — documents do not reach BASHT yet.
 */
import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import Icon from "@/components/icon";
import { IMAGE_LIMITS, type PreparedImage } from "@/lib/image-prep";
import { createComposerPhotos, type ComposerPhotos } from "@/lib/composer-photos";
import { formatBytes } from "./message-media";

/** The composer's photos (lib/composer-photos: serialized preparation reconciled with the latest state; previews revoked). */
/** One composer per conversation (B4, review I1): photos picked in one conversation stay with it — they never follow the owner into
 *  another conversation, and a photo still being sent keeps belonging to the conversation it was sent from. */
export function createComposerSet(make: () => ComposerPhotos = () => createComposerPhotos()) {
  const stores = new Map<string, ComposerPhotos>();
  return {
    of(key: string): ComposerPhotos { let s = stores.get(key); if (!s) { s = make(); stores.set(key, s); } return s; },
    activate() { for (const s of stores.values()) s.activate(); },
    dispose() { for (const s of stores.values()) s.dispose(); },
  };
}

/** `key`: the conversation the composer belongs to (one key = the legacy app: exactly the old single composer). */
export function useComposerImages(key = "main") {
  const [set] = useState(() => createComposerSet());
  const store = set.of(key);
  const state = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
  useEffect(() => { set.activate(); return () => set.dispose(); }, [set]); // setup re-activates after a replayed cleanup
  /** Splits picked files: photos are queued for BASHT, the rest is returned to the caller (kept on the device as before). */
  const take = useCallback(async (files: File[]): Promise<File[]> => store.take(files).rest as File[], [store]);
  const remove = useCallback((id: string) => store.remove(id), [store]);
  /** After a send: the photos sent with it (`ids`) now belong to the turn (use-basht adopts their previews for the live bubble and
   *  a retry); photos attached meanwhile stay. */
  const clear = useCallback((ids?: string[]) => { store.handOff(ids); }, [store]);
  const setError = useCallback((e: string) => store.setError(e), [store]);
  const lock = useCallback((ids: string[]) => store.lock(ids), [store]);
  const unlock = useCallback((ids: string[]) => store.unlock(ids), [store]);
  return { images: state.images, preparing: state.preparing > 0, error: state.error, submitting: state.submitting, take, remove, clear, setError, lock, unlock };
}

export function ComposerImages({ images, preparing, onRemove, modelReads, modelName, submitting = [] }: {
  images: PreparedImage[]; preparing: boolean; onRemove: (id: string) => void; modelReads: boolean | null; modelName: string; submitting?: string[];
}) {
  if (!images.length && !preparing) return null;
  const total = images.reduce((n, i) => n + i.bytes, 0);
  return (
    <div className="composer-images">
      <div className="row-wrap">
        {images.map((i) => (
          <span key={i.id} className="composer-thumb">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={i.previewUrl} alt={i.name} />
            <button type="button" className="icon-btn sm" aria-label={"إزالة الصورة " + i.name} disabled={submitting.includes(i.id)} onClick={() => onRemove(i.id)}><Icon name="close" size={14} /></button>
          </span>
        ))}
        {preparing && <span className="composer-thumb pending" aria-live="polite"><span className="spinner" aria-hidden="true" />تجهيز…</span>}
      </div>
      <small className="muted num">{images.length}/{IMAGE_LIMITS.maxImages} · {formatBytes(total)} · تُضغط على جهازك وتُزال منها بيانات الموقع</small>
      {modelReads === false && (
        <small role="alert" className="model-note">النموذج الحالي ({modelName || "غير معروف"}) لا يقرأ الصور، فلن يراها باشت. اختر نموذجًا يقرأ الصور من زر النموذج، أو أرسلها على أي حال.</small>
      )}
    </div>
  );
}
