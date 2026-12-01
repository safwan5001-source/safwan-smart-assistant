/**
 * B7: everything the conversation screen needs for documents, in ONE chunk loaded only when the files capability is on (the screen's
 * first-load bundle stays as it was with the flag off): the composer chips, the upload queue, the checks, the sent-files chips.
 */
export { ComposerFiles } from "./composer-files";
export { SentFiles } from "./message-file";
export { uploadQueueFor } from "@/lib/file-upload";
export { isOfficeKind, kindByName, SEND_FILE_REASONS } from "@/lib/basht-files";
