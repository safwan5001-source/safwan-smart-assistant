/**
 * B5 the React keys of the conversation's engine rows (verifier round 2, B-1). BASHT's reply is keyed by its RUN, so the live bubble
 * of that run (key `r-<run>`) and the history row that replaces it share one key and the finished reply keeps its DOM (perf: an
 * 8k-character text is not laid out twice). But one run can leave SEVERAL assistant rows (a tool-use preamble, then the answer: the
 * engine's assistantRunId/mapRows), so:
 *   - only the LAST assistant row of a run is `r-<run>`; the others are `e-<engine id>`;
 *   - while that run is live (its bubble on screen as `r-<run>`), none of its history rows takes the run key;
 *   - a key is never given twice (a defensive suffix), whatever the rows say.
 */
export type KeyRow = { role: string; runId?: string | null; id?: string | null };

export function rowKeys(rows: readonly { m: KeyRow; i: number; at: number }[], liveRunId: string | null): string[] {
  const last = new Map<string, number>();
  rows.forEach((r, n) => { if (r.m.role === "assistant" && r.m.runId) last.set(r.m.runId, n); });
  const used = new Set<string>();
  return rows.map((r, n) => {
    const run = r.m.role === "assistant" ? r.m.runId : null;
    let k = run && run !== liveRunId && last.get(run) === n ? `r-${run}` : r.m.id ? `e-${r.m.id}` : `e-${r.i}-${r.at}`;
    if (used.has(k)) { let j = 2; while (used.has(`${k}~${j}`)) j++; k = `${k}~${j}`; }
    used.add(k);
    return k;
  });
}
