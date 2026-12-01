/**
 * Which owner is signed in on this device, as an opaque id the server derived (GET /api/auth/status → `owner_scope`). Device-local
 * data that belongs to one owner (the saved photo copies) is kept per scope, so a different owner on the same browser never sees it.
 * `null` = not known (status not loaded yet, signed out, the server could not be asked, or the gate is off): nothing scoped is read
 * or written then — there is NO unscoped fallback.
 */
/** A scope id the server could have sent: exactly 16 lowercase hex characters (anything else is ignored). */
export const parseOwnerScope = (v: unknown): string | null => (typeof v === "string" && /^[0-9a-f]{16}$/.test(v) ? v : null);

let current: string | null = null;
const listeners = new Set<() => void>();
export const getOwnerScope = (): string | null => current;
/** Sets the scope from a server answer (anything that is not a well-formed id means "unknown"). */
export function setOwnerScope(v: unknown): void {
  const next = parseOwnerScope(v);
  if (next === current) return;
  current = next;
  listeners.forEach((l) => l());
}
export const subscribeOwnerScope = (l: () => void): (() => void) => { listeners.add(l); return () => { listeners.delete(l); }; };
/** The server CONFIRMED a signed-in owner just now (every authenticated status answer, even with the same scope). Drafts resume
 *  writing on it after a wipe in another tab (lib/drafts, review I-A). */
const confirmListeners = new Set<() => void>();
export function confirmOwnerScope(v: unknown): void {
  setOwnerScope(v);
  if (current) confirmListeners.forEach((l) => l());
}
export const onOwnerConfirmed = (l: () => void): (() => void) => { confirmListeners.add(l); return () => { confirmListeners.delete(l); }; };
/** The login gate's status check, run on demand (a wipe was seen: who is signed in now?). */
let checker: (() => void) | null = null;
export const setOwnerCheck = (f: () => void): (() => void) => { checker = f; return () => { if (checker === f) checker = null; }; };
export const requestOwnerCheck = (): void => { checker?.(); };
export const resetOwnerScopeForTests = () => { current = null; listeners.clear(); confirmListeners.clear(); checker = null; };
