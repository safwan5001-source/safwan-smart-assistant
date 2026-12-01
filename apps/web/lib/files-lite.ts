/**
 * B7: the few document constants the conversation screen needs BEFORE the files capability is known (its first-load bundle): the
 * contract's limits and what the «إلى باشت» picker offers. Everything else (checks, uploads, chips) is a separate chunk loaded only
 * with files_v1 (features/chat/files-kit). lib/basht-files re-exports these: one source.
 */
export const FILE_DEFAULTS = { maxFiles: 3, maxFileBytes: 15_000_000, maxTotalBytes: 18_874_368 } as const;
/** With documents, the owner's text is at most this many characters (UTF-16 units; the engine adds a note about the files). */
export const MAX_MESSAGE_WITH_FILES = 7000;
/** Extensions AND types (iOS's Files picker honours both); images go the photo way. */
export const PICKER_ACCEPT = ".pdf,.txt,.md,.markdown,.csv,.json,.docx,.xlsx,.pptx,.xls,application/pdf,text/plain,text/markdown,text/csv,application/json,"
  + "application/vnd.openxmlformats-officedocument.wordprocessingml.document,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
  + "application/vnd.openxmlformats-officedocument.presentationml.presentation,application/vnd.ms-excel,image/*";
