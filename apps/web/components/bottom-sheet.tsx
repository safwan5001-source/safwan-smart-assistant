"use client";
/**
 * B5 a bottom sheet on the native <dialog> (components/modal, variant "bottom"): focus trap, Esc and the backdrop close it, the focus
 * goes back to the button that opened it. A grip and a downward drag also close it — an addition, never the only way: the close
 * button is always there. Two heights: "medium" (content height, up to ~70%) and "large" (~92%). With reduced motion it appears
 * without sliding (CSS). On a wide screen it is a centred card.
 */
import { useId, useRef, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import Icon from "./icon";
import Modal from "./modal";

/** How far (px) a downward drag must go before letting go closes the sheet. */
export const DRAG_CLOSE_PX = 80;

export default function BottomSheet({ open, onClose, label, title, subtitle, size = "medium", className = "", children }: {
  open: boolean; onClose: () => void; label: string; title: ReactNode; subtitle?: ReactNode; size?: "medium" | "large"; className?: string; children?: ReactNode;
}) {
  const id = useId();
  const box = useRef<HTMLDivElement>(null);
  const drag = useRef<{ y: number; dy: number; pid: number } | null>(null);
  const down = (e: ReactPointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest("button, a, input")) return; // the close button stays a button
    drag.current = { y: e.clientY, dy: 0, pid: e.pointerId };
    e.currentTarget.setPointerCapture?.(e.pointerId);
  };
  const move = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = drag.current; if (!d || d.pid !== e.pointerId || !box.current) return;
    d.dy = Math.max(0, e.clientY - d.y);
    box.current.style.transform = d.dy ? `translateY(${d.dy}px)` : "";
  };
  const up = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = drag.current; drag.current = null;
    if (!d || d.pid !== e.pointerId) return;
    if (box.current) box.current.style.transform = "";
    if (d.dy > DRAG_CLOSE_PX) onClose();
  };
  return (
    <Modal open={open} onClose={onClose} label={label} variant="bottom">
      <div ref={box} className={"bsheet " + className} data-size={size} aria-labelledby={id + "-t"}>
        <div className="bsheet-drag" onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up}>
          <span className="bsheet-grip" aria-hidden="true" />
          <div className="bsheet-head">
            <span className="grow">
              <h2 id={id + "-t"}>{title}</h2>
              {subtitle ? <small>{subtitle}</small> : null}
            </span>
            <button type="button" className="icon-btn" onClick={onClose} aria-label="إغلاق"><Icon name="close" size={20} /></button>
          </div>
        </div>
        <div className="bsheet-body">{children}</div>
      </div>
    </Modal>
  );
}
