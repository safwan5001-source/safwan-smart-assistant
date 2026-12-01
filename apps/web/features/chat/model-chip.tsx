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
  const latin = /[A-Za-z]/.test(chip.name.replace(/^[^A-Za-z\u0600-\u06ff]+/, "").charAt(0));
  return (
    <button type="button" className="model-chip" data-tone={chip.tone} data-loading={chip.loading ? "true" : undefined} disabled={chip.disabled}
      onClick={onOpen} aria-haspopup="dialog" aria-label={chip.aria} title={chip.aria}>
      {/* the NAME may be cut («…», a Latin name: never inside an Arabic word); each detail (the level, «سريع») is shown WHOLE or not
          at all (verifier m-4: a cut «عالٍ» left its lone kasra). A Latin name first: the line is LTR and read in English. */}
      <span className="model-chip-text" {...(latin ? { dir: "ltr" } : {})}>
        {latin ? <span className="model-chip-name" lang="en">{chip.name}</span> : <span className="model-chip-name"><Bidi text={chip.name} /></span>}
        {chip.details.map((d, i) => <span key={i} className="model-chip-detail" data-n={i}>{"\u00A0·\u00A0"}<bdi>{d}</bdi></span>)}
      </span>
      <Icon name="chevron" size={14} aria-hidden="true" />
    </button>
  );
}
