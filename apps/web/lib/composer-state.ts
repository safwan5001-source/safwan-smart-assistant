/**
 * B5 (P2-B5-2) the composer's decisions, as pure functions (tested as tables).
 *
 * composerPrimary — the ONE main button (plan §4.3): «إيقاف الرد» while THIS conversation's reply runs, «يوقف…» right after the tap,
 * «إرسال» when there is something to send, «انتظر تجهيز الصور» while photos are prepared, and — when the composer is empty — the voice
 * conversation (D-B5-7: the voice entry moved here from the header; the long-press on the BASHT tab stays). Empty without a voice
 * entry: a disabled «إرسال».
 *
 * enterPolicy — Return on a touch keyboard is a new line (the button sends); with a fine pointer and a hardware keyboard Enter sends
 * and Shift+Enter is a new line. NEVER while an input method is composing (Arabic/Japanese/Chinese IMEs, iOS dictation): `isComposing`
 * or keyCode 229.
 */
export type PrimaryInput = {
  /** A reply of THIS conversation is running (the engine's run, or direct Claude's stream). */
  running: boolean;
  /** «إيقاف» was tapped and the run has not ended yet. */
  stopping?: boolean;
  /** Text, photos or files waiting to go. */
  hasContent: boolean;
  /** Photos are still being prepared on this device. */
  preparing?: boolean;
  /** B7: documents are still uploading / being read (the send waits for them). */
  uploading?: boolean;
  /** Sending is not possible now (a send in flight here, the conversation archived): the button shows «إرسال», disabled. */
  blocked?: boolean;
  /** The voice conversation can be opened from here (an empty composer offers it instead of a dead send button). */
  voice?: boolean;
};
export type PrimaryKind = "stop" | "stopping" | "send" | "preparing" | "voice";
export type Primary = { kind: PrimaryKind; label: string; disabled: boolean };

export const PRIMARY_LABEL: Record<PrimaryKind, string> = {
  stop: "إيقاف الرد", stopping: "يوقف…", send: "إرسال", preparing: "انتظر تجهيز الصور",
  voice: "محادثة صوتية بالتناوب مع باشت — يبدأ الاستماع فورًا",
};

/** B7: the main button while documents are still on their way (a separate constant: PRIMARY_LABEL is unchanged). */
export const UPLOADING_LABEL = "انتظر اكتمال رفع الملفات";

export function composerPrimary(i: PrimaryInput): Primary {
  if (i.running) return i.stopping ? { kind: "stopping", label: PRIMARY_LABEL.stopping, disabled: true } : { kind: "stop", label: PRIMARY_LABEL.stop, disabled: false };
  if (i.preparing) return { kind: "preparing", label: PRIMARY_LABEL.preparing, disabled: true };
  if (i.uploading) return { kind: "preparing", label: UPLOADING_LABEL, disabled: true };
  if (i.hasContent) return { kind: "send", label: PRIMARY_LABEL.send, disabled: !!i.blocked };
  if (i.voice) return { kind: "voice", label: PRIMARY_LABEL.voice, disabled: false };
  return { kind: "send", label: PRIMARY_LABEL.send, disabled: true };
}

export type KeyLike = { key: string; shiftKey?: boolean; isComposing?: boolean; keyCode?: number; altKey?: boolean; ctrlKey?: boolean; metaKey?: boolean };
/** "send": prevent the newline and send · "newline": let the textarea add a line · "ignore": not Enter. */
export function enterPolicy(e: KeyLike, finePointer: boolean): "send" | "newline" | "ignore" {
  if (e.key !== "Enter") return "ignore";
  if (e.isComposing || e.keyCode === 229) return "newline"; // an IME is composing: Enter confirms its text, it never sends
  if (!finePointer) return "newline"; // a touch keyboard: the send button sends
  return e.shiftKey || e.altKey ? "newline" : "send";
}
/** The Return key's label on a virtual keyboard: «إرسال» only where Enter really sends. */
export const enterKeyHintFor = (finePointer: boolean): "send" | "enter" => (finePointer ? "send" : "enter");
/** A fine pointer with hover: a mouse/trackpad (and so, normally, a hardware keyboard). Not the screen width. */
export const FINE_POINTER_QUERY = "(hover: hover) and (pointer: fine)";
