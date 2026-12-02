/** B7: the pure parts of the text preview — a capped UTF-8 read of a stream and a small RFC 4180 CSV reader. No DOM. */
export const PREVIEW_BYTES = 256 * 1024;
export const PREVIEW_ROWS = 200;
const MAX_COLS = 50;

/** Decodes the bytes of a text file by what they are: UTF-16 with a BOM, valid UTF-8 (the usual case), else Windows-1256 (the Arabic 8-bit text
 *  the upload accepts and the engine transcodes). A character cut at the end (`cut`) is dropped, never shown as a replacement. */
export function decodeTextBytes(bytes: Uint8Array, cut: boolean): string {
  let enc = "utf-8";
  if (bytes[0] === 0xff && bytes[1] === 0xfe) enc = "utf-16le";
  else if (bytes[0] === 0xfe && bytes[1] === 0xff) enc = "utf-16be";
  else {
    try { new TextDecoder("utf-8", { fatal: true }).decode(bytes, { stream: cut }); } catch { enc = "windows-1256"; }
  }
  let text: string;
  try { text = new TextDecoder(enc, { fatal: false }).decode(bytes, { stream: cut }); } catch { text = new TextDecoder("utf-8").decode(bytes, { stream: cut }); }
  return text.replace(/^﻿/, "");
}

/** Reads at most `max` bytes of a stream (then cancels it) and decodes them (see decodeTextBytes). */
export async function readCapped(body: ReadableStream<Uint8Array>, max: number): Promise<{ text: string; cut: boolean }> {
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0, cut = false;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    const room = max - total;
    if (value.byteLength > room) { chunks.push(value.subarray(0, room)); total += room; cut = true; await reader.cancel().catch(() => {}); break; }
    chunks.push(value); total += value.byteLength;
  }
  const all = new Uint8Array(total);
  let at = 0;
  for (const c of chunks) { all.set(c, at); at += c.byteLength; }
  return { text: decodeTextBytes(all, cut), cut };
}

/** RFC 4180-ish: quoted fields with "" escapes and line breaks inside quotes; `,` or `;` (whichever the first line uses more). */
export function parseCsv(text: string, maxRows: number): { rows: string[][]; more: boolean } {
  const firstLine = text.slice(0, text.indexOf("\n") >>> 0);
  const sep = (firstLine.match(/;/g)?.length ?? 0) > (firstLine.match(/,/g)?.length ?? 0) ? ";" : ",";
  const rows: string[][] = [];
  let row: string[] = [], field = "", q = false;
  const endField = () => { if (row.length < MAX_COLS) row.push(field.length > 500 ? field.slice(0, 500) + "…" : field); field = ""; };
  const endRow = () => { endField(); if (row.length > 1 || row[0] !== "") rows.push(row); row = []; };
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (q) {
      if (c === '"') { if (text[i + 1] === '"') { field += '"'; i++; } else q = false; }
      else field += c;
    } else if (c === '"' && field === "") q = true;
    else if (c === sep) endField();
    else if (c === "\n" || c === "\r") { if (c === "\r" && text[i + 1] === "\n") i++; endRow(); if (rows.length > maxRows) break; }
    else field += c;
  }
  if (rows.length <= maxRows && (field !== "" || row.length)) endRow();
  return { rows: rows.slice(0, maxRows), more: rows.length > maxRows };
}
