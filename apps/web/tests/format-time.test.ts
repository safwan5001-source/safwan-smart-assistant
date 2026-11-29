/**
 * B5 perf: formatTime reuses ONE Intl formatter. Its string must stay exactly what toLocaleString gave (mutant: a formatter cached
 * with other options, or a result cached by a coarser key, shows another time).
 */
import { describe, expect, it } from "vitest";
import { formatTime } from "@/lib/format";

const OLD = (ts: number) => new Date(ts).toLocaleString("ar-SA-u-ca-gregory-nu-latn", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
describe("formatTime", () => {
  it("gives exactly the old string, minute by minute, across days, months and noon", () => {
    const base = Date.UTC(2026, 10, 28, 6, 0);
    for (let i = 0; i < 400; i++) { const ts = base + i * 61_000 + (i % 7) * 86_400_000 + (i % 3) * 31 * 86_400_000; expect(formatTime(ts)).toBe(OLD(ts)); }
  });
  it("two different minutes are two different strings (no stale cache)", () => {
    const a = Date.UTC(2026, 0, 2, 9, 1), b = a + 60_000;
    expect(formatTime(a)).not.toBe(formatTime(b));
    expect(formatTime(a)).toBe(OLD(a));
  });
});
