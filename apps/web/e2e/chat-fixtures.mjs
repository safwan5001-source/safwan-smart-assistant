// B5 test data for the chat screen (fake-engine.mjs `rich` mode and the chat-ui tests). Everything here is invented test data:
// no real account, conversation, customer or number. The model rows are SHAPED like the engine's models.list contract
// (services/api/app/basht_chat.py _model_row reads exactly these fields); the app shows only what such rows say.

/** The engine's catalog in rich mode: several providers, thinking levels, fast mode, one model unavailable with a reason. */
export const RICH_MODELS = [
  { id: "anthropic/claude-opus-4-5", name: "Claude Opus 4.5", provider: "anthropic", providerName: "Anthropic", available: true, contextWindow: 200000,
    reasoning: true, thinkingLevels: ["low", "medium", "high", "max"], thinkingDefault: "high", supportsFastMode: true, supportsTools: true,
    input: ["text", "image", "document"], recommended: true, selectable: true },
  { id: "anthropic/claude-sonnet-4-5", name: "Claude Sonnet 4.5", provider: "anthropic", providerName: "Anthropic", available: true, contextWindow: 200000,
    reasoning: true, thinkingLevels: ["low", "medium", "high"], thinkingDefault: "medium", supportsFastMode: true, supportsTools: true,
    input: ["text", "image"], recommended: false, selectable: true },
  { id: "openai/gpt-5", name: "GPT-5", provider: "openai", providerName: "OpenAI", available: false, unavailableReason: "rate_limit", contextWindow: 400000,
    reasoning: true, thinkingLevels: ["minimal", "low", "medium", "high"], thinkingDefault: "medium", supportsFastMode: false, supportsTools: true,
    input: ["text", "image"], recommended: false, selectable: true },
  { id: "google/gemini-2.5-pro", name: "Gemini 2.5 Pro", provider: "google", providerName: "Google", available: true, contextWindow: 1000000,
    reasoning: true, thinkingLevels: ["low", "high"], thinkingDefault: "high", supportsFastMode: false, supportsTools: true,
    input: ["text", "image", "audio", "video"], recommended: false, selectable: true },
];

const DAYS = ["الأحد", "الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت"];
/** A wide table: Arabic text columns, numbers with separators, percentages, a currency, a negative value. */
export const TABLE_REPLY = [
  "توزيع مقترح حسب متوسط آخر 4 أسابيع (بيانات تجريبية):",
  "",
  "| اليوم | الطلبات | السائقون | التغطية | الإيراد | التغيّر | ملاحظة |",
  "|---|---|---|---|---|---|---|",
  ...DAYS.map((d, i) => `| ${d} | ${(1240 + i * 70).toLocaleString("en-US")} | ${9 + (i % 4)} | ${96 + (i % 4)}% | SAR ${(86400 + i * 3150).toLocaleString("en-US")} | ${i % 3 === 0 ? "-" : "+"}${(2.5 + i).toFixed(1)}% | ${i % 2 ? "ذروة مسائية" : "عادي"} |`),
  "",
  "```sql",
  "SELECT day, COUNT(*) AS orders FROM deliveries WHERE week = 48 GROUP BY day;",
  "```",
].join("\n");

/** A long report: headings, lists, a quote, inline code, a table and a long code block (over 30 lines). */
export const REPORT_REPLY = [
  "## ملخص الأسبوع",
  "",
  "هذا تقرير تجريبي طويل لاختبار القراءة على الهاتف. يحتوي على فقرات وقوائم وجدول وكود، ولا يمثل بيانات حقيقية.",
  "",
  ...Array.from({ length: 6 }, (_, i) => [
    `### القسم ${i + 1}`,
    "",
    `في هذا القسم ملاحظات تشغيلية متعددة الأسطر. الرقم ${(1200 + i * 37).toLocaleString("en-US")} يمثل الطلبات، والنسبة ${(91 + i).toString()}% تمثل التغطية، و\`order_id\` حقل معرّف.`,
    "",
    "- البند الأول بنص عربي واضح.",
    "- Second item in English, left to right.",
    "- البند الثالث مع رقم 42.",
    "",
    "> اقتباس قصير يوضح نقطة مهمة في هذا القسم.",
    "",
  ].join("\n")),
  "| المؤشر | القيمة |",
  "|---|---|",
  "| متوسط زمن التوصيل | 34 د |",
  "| الشكاوى | 3 |",
  "",
  "```ts",
  ...Array.from({ length: 36 }, (_, i) => `const line${i + 1} = compute(${i + 1}); // fixture line ${i + 1}`),
  "```",
].join("\n");

export const REPLY_FIXTURES = { "#table": TABLE_REPLY, "#report": REPORT_REPLY };

/** A reply that grows in ~400-character steps up to ~8k characters (the streaming measurement). */
export function streamChunks() {
  const para = "يكتب باشت فقرة طويلة لاختبار البث على الهاتف، بجمل عربية متتابعة وأرقام مثل 1,240 و98% وكلمات English قليلة. ";
  const full = Array.from({ length: 70 }, (_, i) => (i % 10 === 9 ? "\n\n" : "") + para).join("");
  const out = [];
  for (let n = 400; n < full.length; n += 400) out.push(full.slice(0, n));
  out.push(full);
  return out;
}

/** `n` rows of an ordinary conversation (owner / BASHT alternating, one minute apart, ending `endAt`). */
export function historyRows(n, { endAt = Date.UTC(2026, 10, 28, 9, 0), model = "anthropic/claude-opus-4-5" } = {}) {
  const [provider, ...rest] = model.split("/");
  return Array.from({ length: n }, (_, i) => {
    const at = endAt - (n - i) * 60_000;
    return i % 2 === 0
      ? { role: "user", text: `سؤال تجريبي رقم ${i + 1}: ما حالة الطلبات اليوم؟`, at }
      : { role: "assistant", text: `إجابة تجريبية رقم ${i + 1}. الطلبات المكتملة ${(100 + i).toLocaleString("en-US")}، والمتأخرة ${i % 7}.\n\nسطر ثانٍ للتأكد من ارتفاع الصف.`, at, provider, model: rest.join("/") };
  });
}
