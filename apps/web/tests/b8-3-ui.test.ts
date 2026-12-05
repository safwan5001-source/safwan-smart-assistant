import { describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
// next's own matcher for `headers()` sources (compiled, untyped)
// @ts-expect-error no declaration file for next's compiled copy
import { pathToRegexp as ptr } from "next/dist/compiled/path-to-regexp";
import nextConfig from "../next.config";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => {}, replace: () => {} }), usePathname: () => "/chat/call", useSearchParams: () => new URLSearchParams() }));
import { CallBody, CallPanel, FALLBACK_URL, type CallBodyProps } from "@/features/call/call-screen";
import VoicePanel from "@/features/calls/calls-screen";
import AppShell, { isCallPage } from "@/components/app-shell";
import { CALL_NOTE, INITIAL_VIEW, callFailure, type CallView } from "@/lib/voice-call";
import { b8Caps, parseEngineStatus, engineStatusWire } from "@/lib/engine-status";

const pathToRegexp = ptr as (source: string, keys: unknown[], opts: object) => RegExp;
const WEB = join(__dirname, "..");
const src = (p: string) => readFileSync(join(WEB, p), "utf8");
const noop = () => {};
const body = (view: Partial<CallView>, over: Partial<CallBodyProps> = {}) =>
  renderToStaticMarkup(createElement(CallBody, { view: { ...INITIAL_VIEW, ...view }, available: true, checking: false, onStart: noop, onEnd: noop, onMute: noop, onResumeAudio: noop, onBack: noop, ...over }));

describe("B8-3 UI: every state, in Arabic, with its own controls", () => {
  it("idle: a start button, the honest note, no end button, never autostarts", () => {
    const h = body({});
    expect(h).toContain("ابدأ المكالمة"); expect(h).toContain('data-call="idle"'); expect(h).toContain('data-kind="mic"');
    expect(h).not.toContain('data-kind="stop"'); expect(h).not.toContain("call-timer");
    expect(h).toContain("ليست صوت باشت المعتمد"); // the voice is labelled as a different one
    expect(CALL_NOTE).toMatch(/سيدار/);
    expect(src("features/call/call-screen.tsx")).not.toMatch(/autostart|takeVoiceAutostart|useEffect\([^)]*\.start\(/); // only a tap starts a call
  });
  it("connecting: nothing is recorded yet; it can be ended", () => {
    const h = body({ phase: "connecting" });
    expect(h).toContain("يتصل…"); expect(h).toContain("لم يبدأ التسجيل بعد"); expect(h).toContain('data-phase="starting"');
    expect(h).toContain('data-kind="stop"'); expect(h).toContain("إنهاء المكالمة");
  });
  it("listening / thinking / speaking: label, timer, mute and end", () => {
    const l = body({ phase: "listening", elapsedMs: 65_000, maxMs: 600_000 });
    expect(l).toContain("يستمع…"); expect(l).toContain("1:05"); expect(l).toContain("10:00"); expect(l).toContain('role="timer"'); expect(l).toContain("اكتم الميكروفون");
    expect(body({ phase: "thinking" })).toContain("يفكّر…");
    expect(body({ phase: "speaking" })).toContain("يتحدّث…");
    expect(body({ phase: "speaking" })).toContain('data-phase="speaking"');
  });
  it("a running consult says so (the spoken acknowledgement came first; the real answer follows)", () => {
    const h = body({ phase: "thinking", consulting: true });
    expect(h).toContain("يتحقق من بيانات عملك…"); expect(h).toContain("قراءة فقط"); expect(h).toContain('data-phase="thinking"');
  });
  it("muted: says it plainly and offers to unmute", () => {
    const h = body({ phase: "listening", muted: true });
    expect(h).toContain("الميكروفون مكتوم: لا يسمعك باشت."); expect(h).toContain("ألغِ كتم الميكروفون"); expect(h).toContain('data-phase="muted"');
  });
  it("near the limit and blocked audio are shown", () => {
    const h = body({ phase: "listening", nearLimit: true, audioBlocked: true });
    expect(h).toContain("تقترب نهاية المدة"); expect(h).toContain("شغّل الصوت");
  });
  it("the transcript strip shows the last lines, user and BASHT, skipping empty ones", () => {
    const lines = [{ id: "a", role: "user" as const, text: "", final: false }, ...Array.from({ length: 6 }, (_, i) => ({ id: "l" + i, role: i % 2 ? "assistant" as const : "user" as const, text: "سطر " + i, final: true }))];
    const h = body({ phase: "listening", lines });
    expect(h).toContain("نص المكالمة"); expect(h).toContain("سطر 5"); expect(h).toContain("سطر 2"); expect(h).not.toContain("سطر 1<");
    expect(h).toContain("<strong>أنت:</strong>"); expect(h).toContain("<strong>باشت:</strong>");
  });
  it("ended: a new call, back to the conversation and the turn-by-turn fallback", () => {
    const h = body({ phase: "ended", endedBy: "user", lines: [{ id: "x", role: "user", text: "مرحبا", final: true }] });
    expect(h).toContain("انتهت المكالمة"); expect(h).toContain("مكالمة جديدة"); expect(h).toContain("رجوع إلى المحادثة"); expect(h).toContain(`href="${FALLBACK_URL}"`);
    expect(h).toContain("مرحبا"); // the transcript stays until the screen is left
  });
  it("error: the honest reason, and the fallback unless the microphone itself was refused", () => {
    const e = body({ phase: "error", error: callFailure("voice_call_unavailable", "provider_error") });
    expect(e).toContain("توقّفت المكالمة"); expect(e).toContain("مزوّد الصوت اللحظي رفض الطلب"); expect(e).toContain(`href="${FALLBACK_URL}"`); expect(e).toContain('role="alert"');
    const m = body({ phase: "error", error: callFailure("mic_denied") });
    expect(m).toContain("لم يُسمح باستخدام الميكروفون"); expect(m).not.toContain(`href="${FALLBACK_URL}"`);
  });
  it("capability false or unknown: no call, the honest message and the existing voice conversation", () => {
    const off = body({}, { available: false });
    expect(off).toContain("المكالمة الفورية غير متاحة الآن"); expect(off).toContain(`href="${FALLBACK_URL}"`); expect(off).not.toContain("ابدأ المكالمة"); expect(off).not.toContain('data-kind="mic"');
    const checking = body({}, { available: false, checking: true });
    expect(checking).toContain("يتحقق من توفّر المكالمة…"); expect(checking).not.toContain(`href="${FALLBACK_URL}"`);
    expect(renderToStaticMarkup(createElement(CallPanel, { available: false, checking: false }))).toContain(`href="${FALLBACK_URL}"`);
  });
  it("RTL: logical properties only in the new CSS; the call page is fixed full screen", () => {
    const css = src("app/globals.css");
    const block = css.slice(css.indexOf("B8-3: the realtime voice call"), css.indexOf("B4 (P2-B4-4)"));
    expect(block).toContain(".call-page");
    expect(block).not.toMatch(/\b(margin|padding)-(left|right)\b|\b(left|right)\s*:|text-align:\s*(left|right)/);
  });
});

describe("B8-3: the entry point exists only while the capability is true", () => {
  it("b8Caps / the status parser: an explicit true only", () => {
    expect(b8Caps(undefined)).toEqual({ voiceCall: false }); expect(b8Caps(null)).toEqual({ voiceCall: false }); expect(b8Caps({})).toEqual({ voiceCall: false });
    expect(b8Caps({ capabilities: { voice_call: true } })).toEqual({ voiceCall: true });
    expect(parseEngineStatus({ ok: true, capabilities: { voice_call: "true" } }).capabilities).toBeUndefined();
    expect(parseEngineStatus({ ok: true, capabilities: { voice_call: 1 } }).capabilities).toBeUndefined();
    expect(parseEngineStatus({ ok: true, capabilities: { voice_call: false } }).capabilities).toBeUndefined();
    const on = parseEngineStatus({ ok: true, capabilities: { voice_call: true, evil: true } });
    expect(on.capabilities).toEqual({ voice_call: true }); expect(b8Caps(on)).toEqual({ voiceCall: true });
    expect(parseEngineStatus(engineStatusWire(on)).capabilities).toEqual({ voice_call: true });
    expect(parseEngineStatus({ ok: true, features: ["voice.speak.v2"], voice: { speak: "ready" } }).capabilities).toBeUndefined(); // flag off: no key at all
  });
  it("the voice panel shows the call button only when given onCall (chat-screen gives it only with the capability, only in an open BASHT conversation)", () => {
    expect(renderToStaticMarkup(createElement(VoicePanel, { onUse: noop }))).not.toContain("مكالمة فورية");
    const panel = src("features/calls/calls-screen.tsx");
    expect(panel).toMatch(/\{onCall && !active && <button[^>]*onClick=\{onCall\}/);
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/onCall=\{voiceOn && b8Caps\(engineSnap\.status\)\.voiceCall \? \(\) => \{ closeVoice\(\); window\.location\.assign\("\/chat\/call"\); \} : undefined\}/);
    // nothing else links to the call page
    expect(src("components/app-shell.tsx").replace(/\/\*\* `\/chat\/call`[^\n]*\n/, "").replace(/export const isCallPage[^\n]*\n/, "")).not.toContain("/chat/call"); // only the chrome-off guard names the route, never a link
    for (const f of ["lib/nav.ts", "features/dashboard/dashboard-screen.tsx", "features/settings/settings-screen.tsx", "lib/commands.ts"]) expect(src(f), f).not.toContain("/chat/call");
  });
  it("the entry and every exit of the call page are FULL document navigations (the page-scoped CSP follows the document, not the client router)", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).not.toMatch(/router\.(push|replace)\(\s*["'`]\/chat\/call/);
    expect(chat.match(/window\.location\.assign\("\/chat\/call"\)/g)).toHaveLength(1);
    const screen = src("features/call/call-screen.tsx");
    expect(screen).not.toMatch(/next\/link|useRouter|router\./); // leaving /chat/call reloads the document: no relaxed CSP left behind
    expect(screen).toContain('window.location.assign("/chat")');
    expect(screen).toMatch(/<a href=\{FALLBACK_URL\}/);
    // closing the page ends the call best-effort (the request outlives the page) and releases the mic
    expect(screen).toMatch(/addEventListener\("pagehide", away\)/);
    expect(screen).toContain('end("user", { keepalive: true })');
  });
  it("voice_call true + the old transcription/TTS voice unavailable: the call entry is still offered (dictation panel); capability false/absent: in neither panel", () => {
    // no `live` = engineVoice false = the dictation fallback panel
    const withCall = renderToStaticMarkup(createElement(VoicePanel, { onUse: noop, onCall: noop }));
    expect(withCall).toContain("إملاء المتصفح");        // it IS the fallback panel
    expect(withCall).toContain("مكالمة فورية");
    expect(withCall).toContain("vs-call");
    const without = renderToStaticMarkup(createElement(VoicePanel, { onUse: noop }));
    expect(without).toContain("إملاء المتصفح");
    expect(without).not.toContain("مكالمة فورية"); expect(without).not.toContain("vs-call");
    // both panels render the button only from the same prop, and chat-screen gives the prop only for an explicit voice_call === true
    const panel = src("features/calls/calls-screen.tsx");
    expect(panel.match(/\{onCall && /g)).toHaveLength(2);
    expect(panel).toMatch(/<DictationPanel [^>]*onCall=\{onCall\}/);
    expect(src("lib/engine-status.ts")).toMatch(/voiceCall: s\?\.capabilities\?\.voice_call === true/);
  });
  it("on /chat/call the app shell renders NO chrome (every shell link is a soft navigation that would keep the call page's CSP)", () => {
    const html = renderToStaticMarkup(createElement(AppShell, null, createElement("main", { id: "child" }, "call-body")));
    expect(html).toContain("call-body");
    expect(html).not.toMatch(/<nav|<a |href=|class="shell|class="tabbar|brand/);
    expect(isCallPage("/chat/call")).toBe(true); expect(isCallPage("/chat/call/x")).toBe(true);
    for (const p of ["/chat", "/chat/calls", "/chat/callx", "/", "/calls", null, undefined]) expect(isCallPage(p), String(p)).toBe(false);
    const shell = src("components/app-shell.tsx");
    expect(shell.indexOf("isCallPage(pathname)")).toBeGreaterThan(0);
    expect(shell.indexOf("isCallPage(pathname)")).toBeLessThan(shell.indexOf("<Shell pathname")); // decided before the chrome exists
  });
  it("the call page's own exits stay full navigations", () => {
    const screen = src("features/call/call-screen.tsx");
    expect(screen).not.toMatch(/next\/link|useRouter|router\./);
  });
  it("the call page is its own route and the middleware gate covers it like every page", () => {
    expect(src("app/chat/call/page.tsx")).toContain("CallScreen");
    expect(src("middleware.ts")).not.toMatch(/chat\/call/); // not exempted: the owner login gate applies
  });
});

describe("B8-3: the CSP", () => {
  const effective = async (path: string) => {
    let v = "";
    for (const rule of await nextConfig.headers!()) {
      if (!pathToRegexp(rule.source, [], {}).test(path)) continue;
      for (const h of rule.headers) if (h.key.toLowerCase() === "content-security-policy") v = h.value; // the LAST matching rule wins
    }
    return v;
  };
  const directive = (csp: string, name: string) => csp.split("; ").find((d) => d.startsWith(name + " ")) ?? "";
  it("the call page (only) may connect to api.openai.com; every other directive is the site-wide one", async () => {
    const call = await effective("/chat/call"), site = await effective("/chat");
    expect(directive(call, "connect-src")).toMatch(/^connect-src 'self' https:\/\/api\.openai\.com( ws: wss:)?$/);
    expect(directive(site, "connect-src")).not.toContain("openai");
    const strip = (c: string) => c.split("; ").filter((d) => !d.startsWith("connect-src ")).join("; ");
    expect(strip(call)).toBe(strip(site));
    expect(call).not.toMatch(/\*|http:/); // no wildcard, no plain http
    expect(call).toContain("frame-ancestors 'none'"); expect(call).toContain("object-src 'none'");
  });
  it("nothing else is loosened: every other route, the API routes and the media routes keep their policy", async () => {
    for (const p of ["/", "/chat", "/chat/", "/chat/call/x", "/calls", "/settings", "/api/basht/voice-call/start", "/api/basht/history", "/hq"]) {
      expect(directive(await effective(p), "connect-src"), p).not.toContain("openai");
    }
    expect(await effective("/api/basht/media")).toBe("default-src 'none'; sandbox");
    expect(src("next.config.ts")).not.toMatch(/api\.openai\.com[^"]*"[^;]*\]\.join/); // the one host appears once, in CALL_CSP
    expect(src("next.config.ts").match(/api\.openai\.com/g)!.filter(Boolean).length).toBeLessThanOrEqual(3);
  });
  it("the microphone permission stays same-origin only", async () => {
    const h = (await nextConfig.headers!()).flatMap((r) => r.headers).find((x) => x.key === "Permissions-Policy")!;
    expect(h.value).toContain("microphone=(self)");
  });
});
