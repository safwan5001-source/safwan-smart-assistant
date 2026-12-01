// Codex P2 (PR #73): two cascade bugs in features/chat/chat.css, checked on the stylesheet itself (env() is 0 in test browsers).
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const css = readFileSync(new URL("../features/chat/chat.css", import.meta.url), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");

describe("chat.css cascade (Codex P2)", () => {
  it("the phone's top safe-area inset on the header comes AFTER the header's base rule (its padding shorthand would reset it)", () => {
    const base = css.search(/^\.chat-head \{[^}]*\bpadding: /m);
    const inset = css.search(/\.chat-head \{ padding-block-start: calc\(6px \+ env\(safe-area-inset-top\)\); min-block-size: calc\(var\(--chat-header-h\) \+ env\(safe-area-inset-top\)\); \}/);
    expect(base).toBeGreaterThan(-1);
    expect(inset).toBeGreaterThan(base);
    // …and it is the phone layout's rule (inside a max-width media query)
    const before = css.slice(0, inset);
    expect(before.lastIndexOf("@media (max-width: 899px)")).toBeGreaterThan(base);
  });
  it("a folded code block keeps scrolling sideways (only its height is clipped)", () => {
    const rule = /\.md-body pre\[data-folded="true"\] \{([^}]*)\}/.exec(css)?.[1] ?? "";
    expect(rule).toMatch(/overflow-x: auto;/);
    expect(rule).toMatch(/overflow-y: hidden;/);
    expect(rule).not.toMatch(/(^|[^-])overflow: hidden/);
  });
});
