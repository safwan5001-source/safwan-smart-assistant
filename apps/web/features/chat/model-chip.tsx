"use client";
/**
 * B5 (P2-B5-5) the header's model chip (D-B5-1): what the engine says this conversation runs on (lib/basht-model chipModel), and the
 * door to the model sheet. Latin model names are isolated LTR (`bdi`), the full text is the accessible name, 34 px to the eye and a
 * 44 px target.
 */
import Icon from "@/components/icon";
import type { Chip } from "@/lib/basht-model";

/** Latin runs (model names) are wrapped so they read left-to-right inside the Arabic line (and are spoken as English). */
function Bidi({ text }: { text: string }) {
  const parts = text.split(/([A-Za-z0-9][A-Za-z0-9 ._:/@+-]*[A-Za-z0-9.]|[A-Za-z0-9])/);
  return <>{parts.map((p, i) => (i % 2 ? <bdi key={i} dir="ltr" lang="en">{p}</bdi> : p))}</>;
}

export default function ModelChip({ chip, onOpen }: { chip: Chip; onOpen: () => void }) {
  return (
    <button type="button" className="model-chip" data-tone={chip.tone} data-loading={chip.loading ? "true" : undefined} disabled={chip.disabled}
      onClick={onOpen} aria-haspopup="dialog" aria-label={chip.aria} title={chip.aria}>
      <span className="model-chip-text">{(() => {
        // the model's name (cut at its end if it must be) and the level / «سريع» after it (never cut)
        const [name, ...rest] = chip.label.split(" · ");
        const latin = /^[A-Za-z0-9]/.test(name);
        return <><span className="chip-name" dir={latin ? "ltr" : undefined} lang={latin ? "en" : undefined}>{latin ? name : <Bidi text={name} />}</span>
          {rest.length > 0 && <span className="chip-meta">· {rest.join(" · ")}</span>}</>;
      })()}</span>
      <Icon name="chevron" size={14} aria-hidden="true" />
    </button>
  );
}
