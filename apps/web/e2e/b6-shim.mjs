// B6 test double for the API's NEW routes (BASHT_SEARCH_V2 / BASHT_SYNC / BASHT_READ_STATE), used by the web e2e until the real API
// carries them. It sits between the BFF (`next start`) and the REAL API of the B4 stack: every request is forwarded untouched
// (same path, same signed body) EXCEPT these, which it answers in the shape of the B6 contract (CONTRACT.md §2):
//   GET  engine-status          -> the real answer + `capabilities` (only the ones switched on here)
//   POST threads/list           -> the real answer + `unread` and `last_read_at` per row (unread = last activity > last read)
//   POST threads/read           -> { tid, last_read_at, unread: false }, MONOTONIC (the mark never moves back)
//   POST threads/search         -> { results: [{ source, tid|null, message_id, role, at, snippet }], truncated, indexing }
//                                  over the fake engine's data: app threads, BASHT's main session, the owner's direct WhatsApp chat —
//                                  never the group the fake also holds. Arabic folding as the API's (alef/ya/tashkeel/tatweel).
// `/events` is NOT faked: the real API relays the fake engine's real long poll. Test data only; nothing here is a service.
//
//   const shim = await startB6Shim({ api, engine });  shim.url · shim.state · shim.stop()
//   shim.state.caps.history_around = false   (E2) the web then never asks `around`: it pages back with `before`
//   shim.state.caps.sync_v1 = false      switch a capability off (re-read by the page on its next engine-status read)
//   shim.state.indexing / .truncate      what the next searches say
//   shim.state.failSearch = n            the next n searches fail (an engine outage: 502)
//   shim.readAll() / shim.markUnread(tid)  put every conversation in a known read state
import { createServer, request } from "node:http";
import { MAIN_KEY, WA_OWNER_KEY } from "./fake-engine.mjs";

const FOLD = (t) => String(t).normalize("NFKC").replace(/[ً-ٰٟـ]/g, "").replace(/[أإآٱ]/g, "ا").replace(/ى/g, "ي").replace(/ة/g, "ه").replace(/\s+/g, " ").trim().toLowerCase();
const LIMIT = 25;

export async function startB6Shim({ api, engine }) {
  const base = new URL(api);
  const state = { caps: { search_v2: true, sync_v1: true, read_state: true, history_around: true }, reads: new Map(), indexing: false, truncate: false, failSearch: 0, searchDelayMs: 0,
    searches: [], readCalls: [], eventCalls: 0 };

  const body = (req) => new Promise((resolve) => { const c = []; req.on("data", (d) => c.push(d)); req.on("end", () => resolve(Buffer.concat(c))); });
  const forward = (req, raw) => new Promise((resolve, reject) => {
    const r = request({ host: base.hostname, port: base.port, path: req.url, method: req.method, headers: { ...req.headers, host: base.host } }, (res) => {
      const c = []; res.on("data", (d) => c.push(d)); res.on("end", () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(c) }));
    });
    r.on("error", reject);
    req.on("close", () => { if (!r.writableEnded) r.destroy(); }); // a browser that went away ends the upstream request too
    r.end(raw);
  });
  const send = (res, status, json) => { res.writeHead(status, { "content-type": "application/json" }); res.end(JSON.stringify(json)); };
  const pass = (res, r) => { const h = { ...r.headers }; delete h["transfer-encoding"]; h["content-length"] = r.body.length; res.writeHead(r.status, h); res.end(r.body); };

  const activityOf = (tid, apiAt) => Math.max(apiAt ?? 0, engine.state.threads.get(tid)?.lastActivityAt ?? 0);
  const unreadOf = (tid, activity) => activity > 0 && activity > (state.reads.get(tid) ?? 0);

  // ── the search corpus: app threads + the owner's readable conversations (the WhatsApp GROUP is never in it) ──
  const corpus = () => {
    const out = [];
    for (const [tid, t] of engine.state.threads) for (const r of t.rows) out.push({ source: "app", tid, message_id: r.id, role: r.role, at: r.at, text: r.text });
    for (const [source, key] of [["main", MAIN_KEY], ["whatsapp_owner", WA_OWNER_KEY]]) for (const r of engine.state.keyRows.get(key) ?? []) out.push({ source, tid: null, message_id: r.id, role: r.role, at: r.at, text: r.text });
    return out;
  };
  const snippet = (text, q) => {
    const i = FOLD(text).indexOf(FOLD(q.split(" ")[0]));
    const start = Math.max(0, i - 40);
    return (start > 0 ? "…" : "") + String(text).slice(start, start + 160);
  };
  const search = async (b) => {
    state.searches.push({ q: b.q, sources: b.sources ?? null, from_ms: b.from_ms ?? null, to_ms: b.to_ms ?? null });
    if (state.searchDelayMs) await new Promise((r) => setTimeout(r, state.searchDelayMs));
    if (state.failSearch > 0) { state.failSearch--; return [502, { detail: { code: "engine_unavailable" } }]; }
    const terms = FOLD(b.q).split(" ").filter(Boolean);
    const sources = Array.isArray(b.sources) ? b.sources : ["app", "main", "whatsapp_owner"];
    const hits = corpus().filter((r) => sources.includes(r.source) && terms.every((t) => FOLD(r.text).includes(t))
      && (b.from_ms == null || r.at >= b.from_ms) && (b.to_ms == null || r.at <= b.to_ms)).sort((a, c) => c.at - a.at);
    return [200, { results: hits.slice(0, Math.min(b.limit ?? LIMIT, LIMIT)).map(({ text, ...h }) => ({ ...h, snippet: snippet(text, b.q) })),
      truncated: state.truncate || hits.length > LIMIT, indexing: state.indexing }];
  };

  const server = createServer(async (req, res) => {
    const raw = await body(req);
    const path = (req.url ?? "").split("?")[0];
    let json = null; try { json = raw.length ? JSON.parse(raw.toString("utf8")) : null; } catch { /* not JSON */ }
    try {
      if (path === "/internal/v1/basht/events") state.eventCalls++;
      if (req.method === "POST" && path === "/internal/v1/basht/threads/read") {
        const now = Date.now(), upto = Math.min(Number.isSafeInteger(json?.upto_ms) ? json.upto_ms : now, now);
        const last = Math.max(state.reads.get(json?.tid) ?? 0, upto);
        state.reads.set(json?.tid, last);
        state.readCalls.push({ tid: json?.tid, upto_ms: json?.upto_ms ?? null, at: now });
        return send(res, 200, { tid: json?.tid, last_read_at: last, unread: false });
      }
      if (req.method === "POST" && path === "/internal/v1/basht/threads/search") { const [s, j] = await search(json ?? {}); return send(res, s, j); }
      const r = await forward(req, raw);
      if (r.status === 200 && req.method === "GET" && path === "/internal/v1/basht/engine-status") {
        const j = JSON.parse(r.body.toString("utf8"));
        const caps = Object.fromEntries(Object.entries(state.caps).filter(([, v]) => v));
        return send(res, 200, { ...j, ...(Object.keys(caps).length ? { capabilities: caps } : {}) });
      }
      if (r.status === 200 && req.method === "POST" && path === "/internal/v1/basht/threads/list") {
        const j = JSON.parse(r.body.toString("utf8"));
        const threads = (j.threads ?? []).map((t) => { const at = activityOf(t.tid, t.last_activity_at); return { ...t, last_activity_at: at || t.last_activity_at, last_read_at: state.reads.get(t.tid) ?? null, unread: unreadOf(t.tid, at) }; });
        return send(res, 200, { ...j, threads });
      }
      return pass(res, r);
    } catch { return send(res, 502, { detail: { code: "shim_error" } }); }
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`, state,
    /** every conversation the fake engine knows is read (a known baseline) */
    readAll: () => { const now = Date.now() + 1; for (const tid of engine.state.threads.keys()) state.reads.set(tid, now); state.reads.set("legacy", now); },
    markRead: (tid) => state.reads.set(tid, Date.now() + 1),
    markUnread: (tid) => state.reads.delete(tid),
    stop: () => new Promise((r) => { server.closeAllConnections(); server.close(() => r()); }),
  };
}
