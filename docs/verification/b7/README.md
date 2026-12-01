# B7 (web) verification — documents to BASHT

Screenshots (iPhone 13 emulation, WebKit, CSS pixels, light), written by `e2e/chat-ui/b7-files.spec.mjs` with `B7_SHOTS=1` on the
real stack (real BFF, the B7 API with `BASHT_FILES=on`, the fake engine's document store):

| File | What it shows |
|---|---|
| `b7-1-uploading.png` | a 9 MB PDF uploading: its chip with real progress, the main button waiting («انتظر اكتمال رفع الملفات») |
| `b7-2-ready-with-warnings.png` | the same file read: «جاهز · مع ملاحظات», 20/30 pages, the extractor's cuts shown BEFORE the send |
| `b7-3-message-document.png` | after the send: the owner's message with the ORIGINAL name, preview / download / «حفظ في ملفاتي», the notes kept |
| `b7-4-files-basht-tab.png` | /files «مع باشت»: tabs, name search, kind and direction filters, sort, rows with their actions, the daily-quota meter |
| `b7-5-csv-preview.png` | the safe text preview of a CSV (a table of text; nothing in a document runs) |

Run (a disposable PostgreSQL; before the merge, the API package's checkout):

    SAFWAN_TEST_DATABASE_URL=<dsn> B7_API_DIR=<checkout with services/api/app/basht_files.py> B7_SHOTS=1 \
      pnpm --filter @safwan/web exec playwright test -c e2e/chat-ui/playwright.config.mjs b7-

Memory of the BFF with three concurrent 15 MB uploads: `node e2e/b7-upload-mem.mjs` (see the final report for the numbers).

Performance (open-50 script time, Chromium iPhone 13 emulation, CPU ×4, `PERF_ONLY=open node e2e/chat-ui/perf-b6.mjs 9`, three rounds
of 9 samples each, interleaved on the same machine): `perf-open50.json`. origin/main 88 ms pooled median (per round 88/86/97),
B7 flag off 97 ms (87/116/94), B7 flag on (`PERF_STACK=b7`, real API with BASHT_FILES) 99 ms (95/91/107). This machine is over the
80 ms budget for origin/main itself; the spread between rounds (load average 0.7–2.4) is larger than the differences.

Rerun (fix round), 3 interleaved rounds × 15 samples, each run started once the 1-minute load was < 1 (other jobs shared the
machine): `perf-open50-15x3.json` — origin/main per-round medians 83 / 88 / 71 ms (pooled 80, n=45), B7 flag off 82 / 87 / 84 ms (pooled 82, n=45).
Flag off is not consistently slower (equal or faster in two of three rounds); on the chat open path the files code is not loaded with
the flag off (the kit, the upload queue and the document chip are separate chunks; only a few constants and the hook's summary are static).
