/** The event that opens the app's search dialog (components/app-shell listens for it). Its own module: importing it never pulls the shell. */
export const OPEN_SEARCH_EVENT = "safwan:open-search";
/** B6-3: the same event with `detail: { mode: "chats" }` opens it on the conversations search (when the `search_v2` capability is on). */
export const openChatsSearch = () => window.dispatchEvent(new CustomEvent(OPEN_SEARCH_EVENT, { detail: { mode: "chats" } }));
