import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";

// Source-contract test (WEAKER than the Playwright check in e2e/chat-ui: it reads CSS, it does not lay anything out). It pins the
// invariant that broke in review: the log must be the one flexible child of .chat-main, however many optional strips sit above it.
// B5 (P2-B5-1): the conversation's rules moved from app/globals.css to features/chat/chat.css (loaded with the screen); same checks.
const css = readFileSync(join(resolve(__dirname, ".."), "features/chat/chat.css"), "utf8");
const rule = (sel: string) => [...css.matchAll(new RegExp("(?:^|\\n)" + sel.replace(/[.>*]/g, "\\$&") + "\\s*\\{([^}]*)\\}", "g"))].map((m) => m[1]).join(" ");

describe("chat layout: the log is THE flexible row (review P1)", () => {
  it(".chat-main is a flex column, not a fixed three-row grid that an optional child would shift", () => {
    const main = rule(".chat-main");
    expect(main).toMatch(/display:\s*flex/);
    expect(main).toMatch(/flex-direction:\s*column/);
    expect(main).not.toMatch(/grid-template-rows/);
    expect(main).toMatch(/min-height:\s*0/);
  });
  it("every other direct child keeps its own height; only .chat-log grows and may shrink to scroll", () => {
    expect(rule(".chat-main > *")).toMatch(/flex:\s*none/);
    const log = rule(".chat-main > .chat-log");
    expect(log).toMatch(/flex:\s*1 1 0/);
    expect(log).toMatch(/min-height:\s*0/);
  });
  // B5 (P2-B5-5): the executed-model strip is gone; what it said (the last reply ran on another model) is the chip's warning tone,
  // the «↪ نموذج احتياطي» line under the reply and the model sheet. It must not come back as a strip that shifts the log.
  it("no executed-model strip above the log; the chip carries the fallback as a warning", () => {
    expect(css).not.toMatch(/\.model-exec/);
    expect(css).toContain('.model-chip[data-tone="warn"] { background: var(--warn-soft); color: var(--warn);');
    expect(readFileSync(join(resolve(__dirname, ".."), "features/chat/chat-screen.tsx"), "utf8")).not.toMatch(/className="model-exec"/);
  });
});
