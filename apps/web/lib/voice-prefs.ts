"use client";
/**
 * Web-side switches of the B8-2 voice experience. Both live in this device's storage (no server setting, no engine call).
 *
 *  - fast start (default ON): BASHT's voice starts on the FIRST SENTENCE (a short first chunk; in the live loop, while the reply is
 *    still being written). Rollback = off: the pre-B8-2 behaviour (the whole reply, chunks of ≤ 1500 characters, spoken at its end).
 *    `NEXT_PUBLIC_BASHT_VOICE_FAST_START=0` at build time forces it off everywhere.
 *  - barge-in (default OFF): talking over BASHT stops it. Needs a headset to be reliable; see docs/verification/b8/B8-2-NOTES.md.
 *    `NEXT_PUBLIC_BASHT_VOICE_BARGE_IN=0` at build time removes the switch from the screen.
 */
import { createStore } from "./storage";

export const voiceFastStartStore = createStore<boolean>({ key: "safwan-voice-fast", fallback: true, decode: (r) => r !== "false", encode: String });
export const voiceBargeStore = createStore<boolean>({ key: "safwan-voice-barge", fallback: false, decode: (r) => r === "true", encode: String });

export const fastStartEnabled = (): boolean => process.env.NEXT_PUBLIC_BASHT_VOICE_FAST_START !== "0" && voiceFastStartStore.getSnapshot();
/** the barge-in switch exists on screen at all */
export const bargeInOffered = (): boolean => process.env.NEXT_PUBLIC_BASHT_VOICE_BARGE_IN !== "0";
export const bargeInEnabled = (): boolean => bargeInOffered() && voiceBargeStore.getSnapshot();
