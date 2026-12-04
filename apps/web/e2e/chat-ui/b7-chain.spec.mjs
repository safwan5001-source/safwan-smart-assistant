// B7 on the REAL chain: the real BFF -> the real API (BASHT_FILES) -> the engine's REAL bridge (src/files-wiring.js: store, staging, taint marker,
// outbox) over a fake gateway. Needs BASHT_ENGINE_DIR (a basht-engine checkout with node_modules) — skipped otherwise. No browser: raw HTTP.
import { createHash, randomUUID } from "node:crypto";
import { test, expect } from "./fixtures.mjs";
import { apiHasFiles } from "../threads-stack.mjs";
import { engineDirFromEnv } from "../chain-engine.mjs";

test.use({ stackOptions: { b6: true, b7: true, chain: true, engineDir: engineDirFromEnv() } });
test.skip(!engineDirFromEnv() || !apiHasFiles(), "needs BASHT_ENGINE_DIR (a basht-engine checkout) and an API with the B7 routes");

const sha = (b) => createHash("sha256").update(b).digest("hex");
const csvOf = (n) => { const line = Buffer.from("account,name,amount\n"); const out = Buffer.alloc(n); for (let i = 0; i < n; i += line.length) line.copy(out, i, 0, Math.min(line.length, n - i)); return out; };
const cp1256Csv = () => Buffer.concat(Array.from({ length: 3 }, () => Buffer.from([0xC7, 0xE1, 0xC7, 0xD3, 0xE3, 0x2C, 0x31, 0x32, 0x0A]))); // «الاسم,12» in Windows-1256
const H = (web) => ({ origin: web, "sec-fetch-site": "same-origin" });
const upload = (ctx, web, bytes, name, idem = randomUUID()) => ctx.post(`${web}/api/basht/files`, { headers: { ...H(web), "content-type": "application/octet-stream", "idempotency-key": idem, "x-file-name": encodeURIComponent(name), "x-content-sha256": sha(bytes) }, data: bytes, timeout: 120_000 });

test("upload at the edges, idempotency, transcoding, send with documents, download, delete — through every layer", async ({ owner, page }) => {
  test.setTimeout(300_000);
  const ctx = page.context().request, web = owner.web;
  const st = await owner.api.get("engine-status");
  expect(st.capabilities.files_v1).toBe(true);

  // 15,000,000 B is accepted end to end (BFF streaming -> API stream+hash -> the engine's store), 15,000,001 is refused before the engine
  const big = csvOf(15_000_000), idem = randomUUID();
  const r1 = await upload(ctx, web, big, "دفتر الأستاذ.csv", idem);
  expect(r1.status(), await r1.text()).toBe(201);
  const j1 = await r1.json(), f1 = j1.file;
  expect(f1).toMatchObject({ kind: "csv", size: 15_000_000, name: "دفتر الأستاذ.csv" });
  expect(j1.extract).toMatchObject({ truncated: true, warnings: ["text_truncated"], charsRead: 60_000 }); // a cut is never silent: it reaches the browser
  const over = await upload(ctx, web, csvOf(15_000_001), "كبير.csv");
  expect(over.status()).toBe(413);
  // the same key and bytes: the same file, the engine stores nothing twice
  const again = await upload(ctx, web, big, "دفتر الأستاذ.csv", idem);
  expect([200, 201]).toContain(again.status());
  expect((await again.json()).file.id).toBe(f1.id);

  // an Arabic CSV saved by Excel as Windows-1256: accepted, transcoded for the model, the original bytes kept for download
  const ar = cp1256Csv();
  const r2 = await upload(ctx, web, ar, "الأسماء.csv");
  expect(r2.status(), await r2.text()).toBe(201);
  const j2 = await r2.json(), f2 = j2.file;
  expect(j2.extract.warnings).toContain("transcoded");

  // send both in one message: the engine's REAL write-link builds the chat.send attachments
  const tid = await owner.api.thread("مستندات");
  const msg = randomUUID();
  const sent = await ctx.post(`${web}/api/basht/threads/${tid}/send`, { headers: { ...H(web), "content-type": "application/json" }, data: { message: "لخّص الملفين", clientMsgId: msg, files: [f1.id, f2.id] } });
  const sentText = await sent.text();
  expect([200, 202], sentText).toContain(sent.status());
  const gw = owner.engine.gw.requests.filter((r) => r.method === "chat.send").at(-1).params;
  expect(gw.attachments.map((a) => [a.type, a.fileName])).toEqual([["file", "doc-1.csv"], ["file", "doc-2.csv"]]);
  expect(gw.message).not.toMatch(/دفتر الأستاذ|الأسماء/); // the owner's file names never reach the engine
  expect(Buffer.from(gw.attachments[1].content, "base64").toString("utf8")).toContain("الاسم,12"); // the model gets UTF-8

  // the stored originals download byte-identical (the Windows-1256 one is NOT the transcoded copy)
  const d1 = await ctx.get(`${web}/api/basht/files/${f1.id}`, { headers: H(web) });
  expect(d1.status()).toBe(200); expect(sha(await d1.body())).toBe(sha(big));
  const d2 = await ctx.get(`${web}/api/basht/files/${f2.id}`, { headers: H(web) });
  expect(sha(await d2.body())).toBe(sha(ar));

  // delete: gone for the owner, and the engine deleted its copy
  const del = await ctx.post(`${web}/api/basht/files/delete`, { headers: { ...H(web), "content-type": "application/json" }, data: { id: f1.id } });
  expect(del.status()).toBe(200);
  expect((await ctx.get(`${web}/api/basht/files/${f1.id}`, { headers: H(web) })).status()).toBe(404);
});
