/**
 * B5 verifier round 2, B-1: the conversation's row keys. One run of the real engine can leave several assistant rows (a tool-use
 * preamble, then the final answer: the engine's assistantRunId/mapRows give them all the run's id). Keyed `r-<run>` each, React saw
 * duplicate keys and kept a stale copy of the preamble after an older page loaded (84 articles for 83 rows).
 */
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { rowKeys } from "@/lib/row-keys";

const row = (n: number, role: "user" | "assistant", runId: string | null, id: string | null = `m${n}`) => ({ m: { role, runId, id }, i: n, at: 1000 + n });
const K = "11111111-1111-4111-8111-111111111112";

describe("rowKeys: one key per row, the run key on the run's LAST reply only", () => {
  it("a run with a preamble and a final answer: the answer is r-<run>, the preamble keeps its engine id", () => {
    const rows = [row(0, "user", K), row(1, "assistant", K), row(2, "assistant", K)];
    expect(rowKeys(rows, null)).toEqual(["e-m0", "e-m1", `r-${K}`]);
  });
  it("keys stay unique and stable when an older page lands above (the K2 case: 80 older rows + the run)", () => {
    const recent = [row(80, "user", K), row(81, "assistant", K), row(82, "assistant", K)];
    const older = Array.from({ length: 80 }, (_, n) => row(n, n % 2 ? "assistant" : "user", `run-${n >> 1}`));
    const before = rowKeys(recent, null);
    const after = rowKeys([...older, ...recent], null);
    expect(new Set(after).size).toBe(after.length);
    expect(after.slice(-3)).toEqual(before); // the run's rows keep their keys: no remount, no stale copy
  });
  it("while the run is live, none of its history rows takes r-<run> (the live bubble has it)", () => {
    const rows = [row(0, "user", K), row(1, "assistant", K)]; // the preamble is already in the history; the answer streams
    const keys = rowKeys(rows, K);
    expect(keys).not.toContain(`r-${K}`);
    expect(keys).toEqual(["e-m0", "e-m1"]);
    // the run ended: the final answer row takes the live bubble's key (its DOM is kept), the preamble does not move
    expect(rowKeys([...rows, row(2, "assistant", K)], null)).toEqual(["e-m0", "e-m1", `r-${K}`]);
  });
  it("never the same key twice, whatever the rows say (rows without ids, repeated ids)", () => {
    const keys = rowKeys([row(0, "assistant", null, "x"), row(1, "assistant", null, "x"), row(2, "user", null, null), row(2, "user", null, null)], null);
    expect(new Set(keys).size).toBe(4);
    expect(keys[0]).toBe("e-x");
  });
  it("a user row of a run never takes the run key", () => {
    expect(rowKeys([row(0, "user", K)], null)).toEqual(["e-m0"]);
  });
  it("the screen uses it, with the live run on screen", () => {
    const chat = readFileSync(new URL("../features/chat/chat-screen.tsx", import.meta.url), "utf8");
    expect(chat).toMatch(/const liveRunKey = view\.kind === "main" \? basht\.live\?\.runId \?\? null : null;/);
    expect(chat).toMatch(/\[items, liveRunKey, model\.models/);
  });
});
