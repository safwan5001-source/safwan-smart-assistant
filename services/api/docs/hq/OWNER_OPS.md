# عمليات المالك للتشغيل التجريبي L1 — بلا طرفية عند المالك

الغرض: تنفيذ استدعاءات المالك الموقَّعة على طبقة التحكم (HQ) لتجهيز التجربة (ميزان، ثم رواج وإبداع) والإشراف عليها، من **خدمة Railway مؤقتة** داخل مشروع صفوان تقرأ `SERVICE_AUTH_SECRET` **بالمرجع** ولا تطبعه، وتُحذف بعد الانتهاء.
الشيفرة: `app/hq/owner_call.py` (العميل الموقِّع والأوامر) و`app/hq/owner_ops.py` (القائمة المسموحة، التجهيز، تدريب الإيقاف، `whoami-owner`). الاختبارات: `tests/test_hq_owner_ops.py`.

## 1. الأوامر (بالإنجليزية كما تُكتب)
كلها `python -m app.hq.owner_call <args>` من جذر الـAPI (`services/api`، وهو مجلد العمل في الخدمة). في الخدمة المؤقتة: أمر البدء ثابت `python -m app.hq.owner_call` **بلا وسائط**، والوسائط تأتي من المتغير `OWNER_OPS_ARGS` (تقسيم `shlex`)، فتغيير الخطوة = تغيير متغير واحد ثم إعادة نشر.

| الأمر | ماذا يفعل |
|---|---|
| `whoami-owner` | قراءة فقط من `public.accounts` باتصال `MIGRATION_DATABASE_URL` (دور المالك؛ هذا اسمه في `safwan-db-job` و`hq-migrate`، `app/db/migrate.py:87`) في معاملة `READ ONLY`. يشترط **صفًا واحدًا بالضبط** غير معطَّل ويطبع `{"ok":true,"rows":1,"owner_account_id":"<uuid>"}`؛ 0 أو أكثر من صف ⇒ خروج 3 **بلا تخمين**. لا يطبع عنوان القاعدة ولا رسالة السائق. |
| `pilot-bootstrap --dry-run docs/hq/pilot_plan.json` | يطبع الاستدعاءات المقصودة ويفحص ملفات المعرفة (الحجم، بصمة المانيفست، نموذج المسار) **دون أي إرسال** ودون حاجة لأي سر. |
| `pilot-bootstrap docs/hq/pilot_plan.json` | التجهيز التصريحي المتكرر بأمان (انظر §2) ثم تحقق قراءة فقط وقائمة `PASS/FAIL`. |
| `kill-switch-drill ibdaa` | تدريب الإيقاف (§3). `--tenant basht-internal` (الافتراضي)، `--no-dispatch` لتخطي خطوة الموزّع. |
| `post <route> '<json>'` أو `post <route> <file.json>` | استدعاء مالك واحد من **قائمة مسموحة** فقط (§4). يطبع الحالة وجسمًا محدودًا منقّحًا وأرقام أحداث التدقيق (`seq`) التي كتبها. |
| `get /agents` · `get /tenants` · `get /audit/verify` · `get /oversight/verify` | قراءات GET (قائمة مسموحة). |
| `import-knowledge hq-knowledge/pilot/first_mizan.json …` أو `import-knowledge hq-knowledge/pilot` | استيراد المعرفة؛ المجلد يُرسل بترتيب `manifest.json`. يفحص **كل** الملفات قبل أول إرسال؛ إعادة الإرسال `unchanged`. |

رموز الخروج: `0` نجاح/كل الفحوص PASS · `2` وسائط/إعداد/جسم مرفوض محليًا (لم يُرسل شيء) · `3` رفض من طبقة التحكم، تعذّر الوصول، أو FAIL.
لا يُطبع أبدًا: `SERVICE_AUTH_SECRET`، التوقيع، الترويسات، عنوان قاعدة البيانات. أي مفتاح اسمه يشبه `secret/token/sig/nonce/session_key/password` في الرد يُستبدل بـ`[redacted]`، وأي قيمة تحتوي السر نفسه كذلك، والجسم يُقص عند 4000 حرف.
**القوالب غير المعروضة مرفوضة:** أي نص فيه `${{` أو `}}` أو يبدأ بـ`${` (في الجسم، الخطة، السر، العنوان، `MIGRATION_DATABASE_URL`) ⇒ خروج 2 قبل التوقيع (`auth.looks_unrendered`).

## 2. خطة التجربة `docs/hq/pilot_plan.json`
المستأجر `basht-internal` («باشت — تشغيل داخلي»، `internal`)؛ ميزان/رواج/إبداع: وصول `draft`، جاهزية `restricted`، سقوف اسمية يومية/شهرية 40/300، 25/200، 15/120؛ بلا سقف عام؛ `P3` يجب أن يبقى `allowed=false`؛ ملفات المعرفة الأولى الثلاثة؛ سبعة استعلامات فحص بأدنى عدد نتائج من `pilot_knowledge_subset.md §4` (عمود «بعد الأول»).
**الخطة تُرفض محليًا** إن طلبت `access:"write"` أو `readiness:"active"` أو سقفًا ≤0 أو حقلًا غريبًا أو قالبًا غير معروض. لتشغيل ميزان وحده أولًا: احذف رواج وإبداع من `agents` (نسخة من الملف).

ترتيب التنفيذ (كل خطوة تقرأ أولًا فلا تكرر ما تم):
1. `GET /tenants` ⇒ إنشاء `POST /tenants` إن لم يوجد؛ موجود بحقول مختلفة ⇒ توقف (FAIL).
2. `POST /tenants/access` ×3 (`draft`) — upsert متكرر بأمان (لا مسار لقراءة المستوى) ويُتحقق من الرد.
3. `GET /agents` ⇒ `POST /agents/readiness` فقط لما يختلف.
4. `POST /budget/check` ⇒ `POST /budgets` فقط لما يختلف.
5. استيراد ملفات المعرفة (بعد المستأجر: فحص التسريب يقارن بأسماء المستأجرين).
6. تحقق قراءة فقط: المستأجر، الجاهزية، السقوف، لا سقف عام، `POST /preflight` لكل وكيل على المستأجر بلا أسباب (لا `tenant_forbidden`/`kill_switch_*`/`oversight_hold`)، `POST /quota/state` ⇒ `P3` موجود و`allowed=false`، استعلامات المعرفة، `GET /audit/verify` ⇒ `ok`.
**يتوقف عند أول رد غير متوقع** في خطوات الكتابة (1–5) ويطبع `FAIL` مع رمز الرفض. السطر الأخير: `{"ok":…, "passed":…, "failed":…, "audit_events":[{seq, action, outcome}…]}`.

## 3. تدريب الإيقاف `kill-switch-drill <agent>`
1. `preflight` قبل: إن وُجد أي مفتاح إيقاف قائم (وكيل/مستأجر/شامل) ⇒ **يرفض** (لا يمسح إيقافًا حقيقيًا).
2. `POST /kill-switch {"scope":"agent:<a>","active":true}` ⇒ `preflight` يجب أن يُظهر `kill_switch_agent` (وإلا توقف قبل أي تفويض).
3. تفويض مهمة تدريب (`pilot-drill-<a>-<UTC>`، العنوان «تدريب إيقاف — لا تعمل على هذه المهمة») ⇒ إن لم تكن هناك مهمة أخرى منتظرة (`assigned`/`in_progress`) يجري مسحًا واحدًا `POST /tasks/dispatch` (هو ما يفعله `hq-dispatcher`) ويجب أن يبقى الإيقاظ `pending` بسبب `gate:kill_switch_agent`. إن وُجدت مهام أخرى يتخطى المسح (قد يوقظها) ويذكر ذلك.
4. إلغاء مهمة التدريب (`/tasks/transition` ⇒ `cancelled`) **قبل** رفع المفتاح، ثم `active:false`.
5. `preflight` بلا `kill_switch_*`؛ مسح ثانٍ ⇒ إيقاظ مهمة التدريب `cancelled` (لم تُوقظ أبدًا)؛ حالة المهمة `cancelled`.
عند أي فشل: تُلغى مهمة التدريب، ويُترك المفتاح **قائمًا** (آمن) مع سطر يذكر أمر رفعه.
ملاحظة: جانب الإضافة (أن `hq__knowledge_search` يعيد `[kill_switch_agent]` خلال ≤5 ث) يُرى من سجل OpenClaw/`/audit/gateway-events` ولا يغطيه هذا الأمر.

## 4. القائمة المسموحة لـ`post` (كل ما عداها مرفوض قبل التوقيع)
- **كتابة:** `/tenants`، `/tenants/access`، `/agents/readiness`، `/budgets` (للوكيل وللسقف العام)، `/budget/settings`، `/kill-switch` (رفع/إنزال)، `/oversight/holds`، `/oversight/holds/lift`، `/tasks/delegate`، `/tasks/transition`، `/approvals/decide`، `/grants/requests/decide`، `/egress/grants/decide`.
- **قراءة:** `/tasks/list`، `/tasks/get`، `/tasks/reports`، `/artifacts/list`، `/artifacts/get`، `/notes/list`، `/audit/list`، `/audit/gateway-events`، `/usage/summary`، `/budget/check`، `/preflight`، `/quota/state`، `/org/status`، `/knowledge/search`، `/grants/requests/list`، `/egress/grants/list`، `/oversight/holds/list`، `/dlp/refusals/list`.
- **مرفوضة عمدًا:** `/quota/configure` (قد يفتح `P3`)، `/tasks/dispatch` (يوقظ الوكلاء؛ الموزّع يفعلها)، `/knowledge/import` (استعمل `import-knowledge`)، `/grants`، `/usage/prices`، `/knowledge/leak-markers`، وغيرها.
- الجسم يُتحقق منه بنموذج Pydantic نفسه في `app/hq/router.py`؛ و`session_key` مرفوض (المالك لا يرسله أبدًا). أخطاء النموذج تُطبع بالموقع والنوع فقط، لا بالقيم.
- أمثلة: `post /tasks/delegate '{"tenant_id":"basht-internal","assignee":"mizan","idempotency_key":"pilot-mizan-f1","title":"…","brief":"…"}'` (أجسام المهام في `pilot_supervised_tasks.md`؛ املأ `[…]` أولًا)، `post /tasks/reports '{"tenant_id":"basht-internal","task_id":"<uuid>"}'`، `post /audit/gateway-events '{"limit":200}'`، `post /kill-switch '{"scope":"tenant:basht-internal","active":true,"reason":"pilot hold"}'`.
- داخل `OWNER_OPS_ARGS` ضع الـJSON بين علامتي `'…'` (shlex)؛ نص فيه `'` ⇒ ضعه في ملف واستدعِه بالمسار.

## 5. المعرفة: كيف تصل البيانات إلى الخدمة
**القرار:** ملفات الإصدار v3 المصحّحة (`first_*.json` ثم `rest_*.json` + `manifest.json`) من `p5/knowledge/out/cp_import_v3/pilot_first/` منسوخة إلى `services/api/hq-knowledge/pilot/` في هذا الفرع (**لا** ملفات `p5/pilot/knowledge_pilot` القديمة: تتعارض مع v3 ⇒ `409 knowledge_version_conflict` عند الاستيراد الكامل لاحقًا)، فتدخل صورة الخدمة المؤقتة تلقائيًا (جذرها `/services/api`) دون أي سر أو نقل يدوي.
- الحجم: 9 ملفات، 1275 سجلًا (1305 في v3 ناقص 30 محجوبة أدناه)، ≈2.1 MB (أكبر ملف 333 KB < سقف 1 MiB للطلب). لكل ملف: `first_mizan` 197، `rest_mizan_01..03` 200 لكل منها، `rest_mizan_04` 81، `first_rawaj` 173، `rest_rawaj_01` 13، `first_ibdaa` 200، `rest_ibdaa_01` 11. الاختبار يفرض: كل ملف ≤ 1 MB و≤200 سجل، المجموع ≤ 3 MB، بصمة المانيفست، نموذج `KnowledgeImportIn`، `sensitivity=public` و`scope_kind=global` فقط، وفحص التسريب `leak_findings` مع `basht-internal` = صفر.
- المحتوى: نصوص رسمية عامة فقط (ZATCA، SDAIA/PDPL، وزارة التجارة، الموارد البشرية، W3C/WCAG، SAIP، GOSI). لا بيانات شخصية: البريد الوارد عناوين جهات عامة/أمثلة توضيحية في الأدلة (`cs@mc.gov.sa`، `info@zatca.gov.sa`، شركات افتراضية في أمثلة ZATCA، `fred@example.net`، `public-agwg-comments@w3.org`)؛ لا جوالات سعودية. **لا دليل تشغيل داخلي**: مفتاح `internal-release-rollback-runbook.md` (دليل تراجع معمار الداخلي) ليس في أي ملف (بحث `runbook|rollback|mimar` = صفر).
- ⚠️ **المستودع `safwan5001-source/safwan-smart-assistant` عام (public)** (`gh api` ⇒ `"private": false`). لم يُدفع شيء.
- **محجوب عن المستودع العام** (نص طرف ثالث مملوك لصاحبه؛ يُستورد لاحقًا عبر المسار الخاص)، 30 سجلًا، مسجّلة أيضًا في `manifest.json` (`withheld_from_public_repo`). بقية السجلات مطابقة بايتًا بايتًا لـv3، والملفات السبعة الأخرى مطابقة كما هي؛ أُعيد حساب `sha256` والعدد للملفين المتأثرين:
  - `daftra-api-docs` (3، من `first_mizan.json`): `daftra-api-docs:14e041f1124e`، `daftra-api-docs:02d0f2b29298`، `daftra-api-docs:062e11f0e6f9`
  - `snap-ad-policies` (27، من `first_rawaj.json`): `snap-ad-policies:a01929d3730d`، `snap-ad-policies:ff54919de887`، `snap-ad-policies:f1ad1651b903`، `snap-ad-policies:9d8804b342bf`، `snap-ad-policies:1b235fc58798`، `snap-ad-policies:93e7d3ca4d47`، `snap-ad-policies:93fc53bc67d3`، `snap-ad-policies:77049261d324`، `snap-ad-policies:e4ce4a0ba4fa`، `snap-ad-policies:0ccf6407a9b1`، `snap-ad-policies:b050d0a0d9e0`، `snap-ad-policies:e66479fbad4e`، `snap-ad-policies:3aba6e09f917`، `snap-ad-policies:b51d56f8f491`، `snap-ad-policies:36897a7b92f1`، `snap-ad-policies:f73674679fb5`، `snap-ad-policies:6b043a4ea9fe`، `snap-ad-policies:49ebcac61c24`، `snap-ad-policies:a06a4b6e9fe4`، `snap-ad-policies:491c5c9ab369`، `snap-ad-policies:8b029e760e21`، `snap-ad-policies:3da9a9ffa32c`، `snap-ad-policies:ecd018d5f012`، `snap-ad-policies:849aebd2dd05`، `snap-ad-policies:837b4b2af94a`، `snap-ad-policies:51b11d113d55`، `snap-ad-policies:d603aaaae9bb`
  - أثره: استعلاما الفحص `Daftra` و`Prohibited Content` أُزيلا من الخطة؛ قسم «الامتثال» في مهمة رواج R-1 يعتمد على جلب صفحة السياسة بـ`broker__web_fetch_allowlisted` إلى أن تُستورد سجلات سناب.
- الاستيراد idempotent (المفتاح+الإصدار+المحتوى ⇒ `unchanged`) وكل ملف «كل شيء أو لا شيء»، ويتوقف عند أول ملف مرفوض. **المستأجر قبل المعرفة.**
- ملاحظة نشر: إضافة `services/api/hq-knowledge/**` تقع تحت مراقبة `safwan-api` (`/services/api/**`) فدمجها يعيد نشر الـAPI (بلا أثر وظيفي).

## 6. تعريف الخدمة المؤقتة على Railway (للتنفيذ بـRailway MCP)
القيم `APP` و`APP-env` و`<…>` كما في `W3_HQ_FOUNDATION_RUNBOOK.md`. **لا قيمة سرية في أي أداة:** المراجع فقط.

**الاسم:** `hq-owner-ops` · **الجذر:** `/services/api` · **البناء:** `RAILPACK` · **أمر البدء:** `python -m app.hq.owner_call` · **سياسة إعادة التشغيل:** `NEVER` · **بلا watchPatterns، بلا نطاق عام، بلا cron** · المصدر مثبّت `commitSha` (لا تشغيل متكرر عند الدفع).

### المرحلة A — معرفة حساب المالك (مرة واحدة)
1. `create-service {projectId: APP, environmentId: APP-env, name: "hq-owner-ops", staged: true}`
2. `update-service {projectId: APP, serviceId: <hq-owner-ops>, environmentId: APP-env, staged: true, rootDirectory: "/services/api", builder: "RAILPACK", startCommand: "python -m app.hq.owner_call", restartPolicyType: "NEVER"}`
3. `set-variables {projectId: APP, environmentId: APP-env, serviceId: <hq-owner-ops>, staged: true, variables: {"OWNER_OPS_ARGS": "whoami-owner", "MIGRATION_DATABASE_URL": "${{safwan-db-job.MIGRATION_DATABASE_URL}}", "RAILPACK_PYTHON_VERSION": "3.12"}}`
4. `connect-service-source {projectId: APP, serviceId: <hq-owner-ops>, environmentId: APP-env, staged: true, repo: "safwan5001-source/safwan-smart-assistant", commitSha: "<SHA يحوي claude/owner-ops>"}` ثم `accept-deploy {environmentId: APP-env, commitMessage: "pilot: hq-owner-ops whoami (one-shot)"}`.
5. `get-logs {serviceId: <hq-owner-ops>, types: ["deploy"]}` ⇒ `{"ok": true, "rows": 1, "owner_account_id": "<uuid>"}`. أي `rows` ≠ 1 ⇒ توقف واسأل المالك (لا تخمين). `not_configured` ⇒ المرجع لم يُحلّ (متغير مختوم sealed): المالك يلصق القيمة بنفسه في الخدمة المؤقتة.
6. **احذف** `MIGRATION_DATABASE_URL` من الخدمة فورًا (لوحة Railway أو أداة المتغيرات) — لا تبقى خدمة تحمل دور المالك.

### المرحلة B — التجهيز والإشراف
7. `set-variables {…, serviceId: <hq-owner-ops>, staged: true, variables: {"HQ_CP_URL": "http://${{safwan-api.RAILWAY_PRIVATE_DOMAIN}}:${{safwan-api.PORT}}/internal/v1/hq", "SERVICE_AUTH_SECRET": "${{safwan-api.SERVICE_AUTH_SECRET}}", "HQ_OWNER_ACCOUNT_ID": "<uuid من الخطوة 5>", "OWNER_OPS_ARGS": "pilot-bootstrap --dry-run docs/hq/pilot_plan.json"}}` ⇒ `accept-deploy` ⇒ `get-logs`: قائمة `would_send` (13 كتابة) و3 ملفات `checked`.
8. `OWNER_OPS_ARGS` = `pilot-bootstrap docs/hq/pilot_plan.json` ⇒ نشر ⇒ السجل: أسطر `step` ثم `check … PASS` ثم `{"ok": true, …}`. أي `FAIL` ⇒ توقف وأرسل السطر.
9. `OWNER_OPS_ARGS` = `kill-switch-drill ibdaa` ⇒ `{"ok": true}` (قبل أول مهمة، `pilot_tenants_budgets_quotas.md §3`).
10. المهام والمتابعة: `OWNER_OPS_ARGS` = `post /tasks/delegate '<جسم المهمة>'`، ثم `post /tasks/reports '…'`، `post /audit/gateway-events '{"limit":200}'`، `post /usage/summary '{"agent_id":"mizan"}'`.
11. لاحقًا (بقية المعرفة): `OWNER_OPS_ARGS` = `import-knowledge hq-knowledge/pilot` ⇒ `inserted 705, unchanged 570`.
12. **بعد الانتهاء:** `delete-service {serviceId: <hq-owner-ops>, environmentId: APP-env}`.
- `HQ_CP_URL` بـ`http` مقبول فقط لنطاق `*.railway.internal` (غير ذلك ⇒ خروج 2)؛ لا تحويلات (redirect) ولا proxy.
- كل تشغيل = نشر واحد ينتهي (NEVER)؛ حالة النشر «Crashed» تعني خروجًا غير صفري ⇒ اقرأ آخر سطر في السجل.
