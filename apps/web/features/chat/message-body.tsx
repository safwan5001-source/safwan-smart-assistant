"use client";
/**
 * A BASHT reply rendered as Markdown (GFM): headings, emphasis, lists, quotes, links, tables, code. Used for engine replies, the
 * live (streaming) reply and assistant messages kept on this device. The owner's own messages stay plain text.
 *
 * Safety: raw HTML in a reply is never executed — react-markdown shows it as text (no rehype-raw); links are only
 * http(s)/mailto/tel and open in a new tab without an opener; remote images are never loaded (they become a link). See lib/markdown.
 * Bidi: every block decides its own direction (dir="auto"); code is always LTR. Copying the whole message still copies the raw text
 * (the bubble's own copy button); each code block has its own copy button.
 * Streaming: partial text is safe to render — an unclosed ``` simply shows as a code block until it closes.
 * Perf: memoized by text, so a bubble is only re-parsed when its text changes (a streaming reply), never on a keystroke or a poll;
 * a reply with no Markdown syntax at all skips the parser. Single line breaks inside a paragraph are kept (CSS pre-line), as before.
 */
import { createElement, memo, useEffect, useRef, useState, type ReactNode } from "react";
import Markdown, { type Components, type ExtraProps } from "react-markdown";
import remarkGfm from "remark-gfm";
import Icon from "@/components/icon";
import { codeLanguage, isAppPath, isPlainText, markdownUrl, rehypeTableColumns, safeHref, tableRows, tableToTsv, textDirection } from "@/lib/markdown";
import BottomSheet from "@/components/bottom-sheet";

type HastNode = { type: string; value?: string; tagName?: string; properties?: Record<string, unknown>; children?: HastNode[] };
const textOf = (n: HastNode | undefined): string => (!n ? "" : n.type === "text" ? n.value ?? "" : (n.children ?? []).map(textOf).join(""));

function CodeBlock({ node }: ExtraProps) {
  const code = (node as HastNode | undefined)?.children?.find((c) => c.type === "element" && c.tagName === "code");
  const cls = code?.properties?.className;
  const lang = codeLanguage(Array.isArray(cls) ? cls.join(" ") : cls);
  const text = textOf(code).replace(/\n$/, "");
  const lines = text.split("\n").length;
  const [open, setOpen] = useState(false); // B5: more than CODE_FOLD lines fold, with «عرض الكل (N سطرًا)»
  const folded = lines > CODE_FOLD && !open;
  const [copied, setCopied] = useState<"" | "ok" | "fail">("");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    let ok = true;
    try { await navigator.clipboard.writeText(text); } catch { ok = false; }
    setCopied(ok ? "ok" : "fail");
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(""), 1800);
  };
  return (
    <div className="md-code">
      <div className="md-code-head">
        <bdi className="md-code-lang">{lang || "كود"}</bdi>
        <button type="button" className="md-code-copy" onClick={() => void copy()} aria-label={copied === "ok" ? "تم نسخ الكود" : "نسخ الكود"}>
          <Icon name={copied === "ok" ? "check" : "copy"} size={16} />
          <span aria-hidden="true">{copied === "ok" ? "تم النسخ" : copied === "fail" ? "تعذّر النسخ" : "نسخ"}</span>
        </button>
      </div>
      <pre dir="ltr" tabIndex={0} data-folded={folded ? "true" : undefined}><code>{text}</code></pre>
      {lines > CODE_FOLD && <button type="button" className="md-more" aria-expanded={!folded} onClick={() => setOpen((o) => !o)}>{folded ? `عرض الكل (${lines} سطرًا)` : "طيّ الكود"}</button>}
      <span className="sr-only" role="status">{copied === "ok" ? "تم نسخ الكود" : copied === "fail" ? "تعذّر النسخ. حدّد الكود وانسخه يدويًا." : ""}</span>
    </div>
  );
}

/** B5: code longer than this folds; a table longer than TABLE_FOLD rows folds; wider than 4 columns or longer than 8 rows can expand. */
export const CODE_FOLD = 30;
export const TABLE_FOLD = 25;

/**
 * B5 (P2-B5-7) a table in a reply: its own region («جدول: <first header>»), a bar with «جدول · N صفوف», «نسخ» (tab-separated: pastes
 * into Sheets / Excel) and «توسيع» (a large sheet, scrolling both ways) when it is wide or long. It scrolls SIDEWAYS only, inside
 * its box — never a vertical scroll inside the log (A16); the first column stays at the start side; numeric columns are LTR and
 * aligned on their units (lib/markdown rehypeTableColumns). Past 25 rows the rest folds under «عرض كل الصفوف (N)».
 */
function Table({ node, children }: { node?: unknown; children?: ReactNode }) {
  const { head, body } = tableRows((node ?? { type: "root" }) as Parameters<typeof tableRows>[0]);
  const cols = Math.max(0, ...[...head, ...body].map((r) => r.length));
  const [all, setAll] = useState(false);
  const [big, setBig] = useState(false);
  const [copied, setCopied] = useState<"" | "ok" | "fail">("");
  const name = head[0]?.[0]?.trim() || body[0]?.[0]?.trim() || "";
  const copy = async () => {
    let ok = true;
    try { await navigator.clipboard.writeText(tableToTsv([...head, ...body])); } catch { ok = false; }
    setCopied(ok ? "ok" : "fail"); setTimeout(() => setCopied(""), 1800);
  };
  const fold = body.length > TABLE_FOLD && !all;
  const expandable = cols > 4 || body.length > 8;
  const dir = textDirection(textOf(node as HastNode));
  return (
    <figure className="md-tablebox" dir={dir}>
      <figcaption className="md-table-bar">
        <span className="grow">جدول · <bdi className="num">{body.length}</bdi> {body.length === 1 ? "صف" : body.length === 2 ? "صفان" : body.length <= 10 ? "صفوف" : "صفًا"}</span>
        <button type="button" className="md-tool" onClick={() => void copy()} aria-label={copied === "ok" ? "تم نسخ الجدول" : "نسخ الجدول"}><Icon name={copied === "ok" ? "check" : "copy"} size={15} /><span aria-hidden="true">{copied === "ok" ? "تم" : "نسخ"}</span></button>
        {expandable && <button type="button" className="md-tool" onClick={() => setBig(true)} aria-haspopup="dialog" aria-label="توسيع الجدول"><Icon name="share" size={15} /><span aria-hidden="true">توسيع</span></button>}
      </figcaption>
      <div className="md-table" role="region" aria-label={name ? `جدول: ${name}` : "جدول"} tabIndex={0} data-folded={fold ? "true" : undefined}><table>{children}</table></div>
      {body.length > TABLE_FOLD && <button type="button" className="md-more" aria-expanded={!fold} onClick={() => setAll((a) => !a)}>{fold ? `عرض كل الصفوف (${body.length})` : "طيّ الجدول"}</button>}
      <span className="sr-only" role="status">{copied === "ok" ? "تم نسخ الجدول" : copied === "fail" ? "تعذّر النسخ" : ""}</span>
      {big && (
        <BottomSheet open onClose={() => setBig(false)} label={name ? `جدول: ${name}` : "جدول"} title="جدول" subtitle={name || undefined} size="large" className="md-table-sheet">
          <div className="md-body"><div className="md-table md-table-big" role="region" aria-label={name ? `جدول: ${name}` : "جدول"} tabIndex={0} dir={dir}><table>{children}</table></div></div>
        </BottomSheet>
      )}
    </figure>
  );
}

/** Headings inside a message sit below the page's own h1/h2: # → h3 … #### and deeper → h6. */
const heading = (level: number) => function MdHeading({ node: _n, children }: { children?: ReactNode } & ExtraProps) {
  return createElement(`h${Math.min(6, level + 2)}`, { dir: "auto", className: "md-h" + Math.min(level, 4) }, children);
};

const components: Components = {
  h1: heading(1), h2: heading(2), h3: heading(3), h4: heading(4), h5: heading(5), h6: heading(6),
  p: ({ node: _n, ...p }) => <p dir="auto" {...p} />,
  // containers take the direction of their first letter (see textDirection); cells follow their table, so a column stays aligned
  li: ({ node, ...p }) => <li dir={textDirection(textOf(node as HastNode))} {...p} />,
  blockquote: ({ node, ...p }) => <blockquote dir={textDirection(textOf(node as HastNode))} {...p} />,
  table: ({ node, children }) => <Table node={node}>{children}</Table>,
  pre: CodeBlock,
  code: ({ node: _n, ...p }) => <code dir="ltr" {...p} />,
  a: ({ node: _n, href, children, title }) => {
    const h = safeHref(href);
    return h ? <a href={h} title={title} target="_blank" rel="noopener noreferrer">{children}</a> : <span>{children}</span>;
  },
  img: ({ node: _n, src, alt }) => {
    const label = alt?.trim() || "صورة";
    if (typeof src === "string" && isAppPath(src)) {
      // eslint-disable-next-line @next/next/no-img-element -- an app-served file inside a message; next/image adds nothing here
      return <img className="md-img" src={src} alt={label} loading="lazy" decoding="async" />;
    }
    const h = typeof src === "string" ? safeHref(src) : null;
    return h
      ? <a className="md-img-link" href={h} target="_blank" rel="noopener noreferrer"><Icon name="image" size={16} />{label}</a>
      : <span>{label}</span>;
  },
};

const remarkPlugins = [remarkGfm];
const rehypePlugins = [rehypeTableColumns];

function MessageBodyImpl({ text }: { text: string }) {
  // plain prose (no Markdown syntax at all) needs no parser: the same paragraphs, without its cost
  const plain = isPlainText(text) ? text.split(/\n[ \t]*\n/).map((p) => p.trim()).filter(Boolean) : null;
  return (
    <div className="md-body">
      {plain ? plain.map((p, i) => <p key={i} dir="auto">{p}</p>)
        : <Markdown remarkPlugins={remarkPlugins} rehypePlugins={rehypePlugins} components={components} urlTransform={markdownUrl}>{text}</Markdown>}
    </div>
  );
}

const MessageBody = memo(MessageBodyImpl);
export default MessageBody;
