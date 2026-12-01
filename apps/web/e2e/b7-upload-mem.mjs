// B7: the BFF's memory while documents stream through it — 3 concurrent 15,000,000-byte uploads through `next start` (the real BFF) to
// the real API (BASHT_FILES on) and the fake engine's store, whose reading is slowed (`fileDelayMs`) so the uploads last several seconds
// and the bytes really travel through the BFF while it is sampled. Samples the BFF process's RSS (/proc/<pid>/status VmRSS) every 50 ms.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> [B7_API_DIR=<checkout with the B7 API>] node e2e/b7-upload-mem.mjs [out.json]
// Prints one JSON object: idle RSS, peak RSS during the uploads, the peak's delta, each upload's status and duration.
import { createHash, randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { startThreadsStack } from "./threads-stack.mjs";

const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
if (!dsn) { console.error("set SAFWAN_TEST_DATABASE_URL"); process.exit(2); }
const SIZE = 15_000_000, N = 3;
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const rss = (pid) => Number(/VmRSS:\s+(\d+) kB/.exec(readFileSync(`/proc/${pid}/status`, "utf8"))[1]) * 1024;
const s = await startThreadsStack({ dsn, rich: true, b6: true, b7: true });
const out = { measuredAt: new Date().toISOString(), size: SIZE, concurrent: N };
try {
  const cookie = await s.login();
  const h = { cookie, origin: s.web, "sec-fetch-site": "same-origin" };
  const pid = s.webPid();
  // warm the route (first compile/load of the handler) with a small upload, then let the process settle
  const small = Buffer.from("%PDF-1.7\nwarm\n");
  await fetch(`${s.web}/api/basht/files`, { method: "POST", headers: { ...h, "content-type": "application/octet-stream", "idempotency-key": randomUUID(), "x-file-name": "warm.pdf", "x-content-sha256": createHash("sha256").update(small).digest("hex") }, body: small });
  await tick(2000);
  const idle = []; for (let i = 0; i < 20; i++) { idle.push(rss(pid)); await tick(50); }
  out.idleRssMB = +(idle.reduce((a, b) => a + b, 0) / idle.length / 1048576).toFixed(1);
  s.engine.state.fileDelayMs = 8; // the store reads ~64 KiB per 8 ms: ~4 s for 15 MB, so all three are in flight together
  const files = Array.from({ length: N }, (_, i) => { const b = Buffer.alloc(SIZE, 0x41 + i); b.write("%PDF-1.7\n"); return b; });
  let peak = 0, sampling = true;
  const sampler = (async () => { while (sampling) { peak = Math.max(peak, rss(pid)); await tick(50); } })();
  const t0 = Date.now();
  const results = await Promise.all(files.map(async (b, i) => {
    const t = Date.now();
    // a streamed body from the client too (half duplex), as a phone's upload arrives in pieces
    let off = 0;
    const body = new ReadableStream({ pull(c) { if (off >= b.length) { c.close(); return; } c.enqueue(b.subarray(off, off + 256 * 1024)); off += 256 * 1024; } });
    const r = await fetch(`${s.web}/api/basht/files`, { method: "POST", duplex: "half", body,
      headers: { ...h, "content-type": "application/octet-stream", "content-length": String(b.length), "idempotency-key": randomUUID(), "x-file-name": `big-${i + 1}.pdf`, "x-content-sha256": createHash("sha256").update(b).digest("hex") } });
    const j = await r.json().catch(() => null);
    return { status: r.status, code: j?.error ?? null, ms: Date.now() - t };
  }));
  sampling = false; await sampler;
  out.wallMs = Date.now() - t0;
  out.peakRssMB = +(peak / 1048576).toFixed(1);
  out.peakDeltaMB = +((peak - idle.reduce((a, b) => a + b, 0) / idle.length) / 1048576).toFixed(1);
  out.uploads = results;
  out.engineUploads = s.engine.state.fileUploads.slice(-N).map((u) => ({ bytes: u.bytes, status: u.status }));
  out.note = "RSS of the BFF process (next start). The API allows 2 uploads at once per process (a third is 429 busy, answered early); retried here once it is free.";
  // the third, refused as busy by the API, again on its own (the client's «إعادة المحاولة»)
  const busy = results.findIndex((r) => r.code === "busy");
  if (busy >= 0) {
    let peak2 = 0, on = true;
    const sm = (async () => { while (on) { peak2 = Math.max(peak2, rss(pid)); await tick(50); } })();
    const b = files[busy];
    const r = await fetch(`${s.web}/api/basht/files`, { method: "POST", body: b, headers: { ...h, "content-type": "application/octet-stream", "idempotency-key": randomUUID(), "x-file-name": "retry.pdf", "x-content-sha256": createHash("sha256").update(b).digest("hex") } });
    on = false; await sm;
    out.retryOfBusy = { status: r.status, peakRssMB: +(peak2 / 1048576).toFixed(1) };
  }
} finally { await s.stop(); }
console.log(JSON.stringify(out, null, 1));
if (process.argv[2]) writeFileSync(process.argv[2], JSON.stringify(out, null, 2));
