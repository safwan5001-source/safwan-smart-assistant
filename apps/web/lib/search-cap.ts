/**
 * B6-3: reads the `search_v2` capability for the app's search dialog WITHOUT putting the engine-status store, the BASHT client or the
 * capability parser in the shell's first-load bundle: they are imported here, on demand, and only when the dialog opens on a server whose
 * BASHT chat is configured (the caller decides that). With BASHT off nothing is imported and no request is made.
 * Calls `onChange` with the current value now and whenever the shared store learns a new one (the chat screen re-reads it on focus).
 */
export function watchSearchV2(onChange: (on: boolean) => void): () => void {
  let dead = false, unsub = () => {};
  void Promise.all([import("./engine-status-store"), import("./engine-status")]).then(async ([{ engineStatusStore: store }, { b6Caps }]) => {
    if (dead) return;
    const push = () => { if (!dead) onChange(b6Caps(store.get().status).searchV2); };
    unsub = store.subscribe(push);
    push();
    await store.refresh(); // throttled (30 s) and shared with the chat screen
    push();
  });
  return () => { dead = true; unsub(); };
}
