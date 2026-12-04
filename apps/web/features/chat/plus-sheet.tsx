"use client";
/**
 * B5 (P2-B5-4) «إضافة إلى الرسالة» — the composer's «+» sheet, with what is allowed TODAY only (no make-believe switches, plan §4.4):
 * photos (up to 8, prepared on this device), the camera, a file kept on this device only (D-B5-4: documents do not reach BASHT yet),
 * quick commands that only FILL the composer (never send), and two read-only places (memory, what BASHT can do now).
 *
 * The pickers are the screen's own hidden inputs (always mounted: a test and iOS both need them outside the sheet). Each tile calls
 * `input.click()` synchronously inside its own tap — iOS opens a file chooser only from inside the gesture — then the sheet closes.
 */
import { useRouter } from "next/navigation";
import type { MouseEvent, RefObject } from "react";
import Icon, { type IconName } from "@/components/icon";
import BottomSheet from "@/components/bottom-sheet";
import { IMAGE_LIMITS } from "@/lib/image-prep";

/** Quick commands, run on this device: they fill the composer; the owner still presses «إرسال». */
export const QUICK_FILLS: { label: string; hint: string; text: string; icon: IconName }[] = [
  { label: "/مهمة", hint: "أضف مهمة — تملأ مربع الكتابة فقط ولا ترسل", text: "/مهمة ", icon: "tasks" },
  { label: "ذكّرني…", hint: "تذكير بموعد على هذا الجهاز", text: "ذكرني بكرة الساعة 9 ", icon: "clock" },
  { label: "/متصفح", hint: "تصفح تجريبي — قراءة فقط، وكل خطوة بموافقتك", text: "/متصفح", icon: "integrations" },
];

export type PlusSheetProps = {
  open: boolean; onClose: () => void;
  photos: RefObject<HTMLInputElement | null>; camera: RefObject<HTMLInputElement | null>; file: RefObject<HTMLInputElement | null>;
  /** Photos already waiting (the limit is 8). */
  photoCount: number;
  /** The conversation's model does not read images (the confirmation at send time stays). */
  modelReadsImages: boolean | null;
  /** Fills the composer (never sends) and focuses it. */
  onFill: (text: string) => void;
  /** B7 (files_v1 only): «إلى باشت» — documents BASHT reads (its own picker); absent = the sheet exactly as before B7. */
  toBasht?: { picker: RefObject<HTMLInputElement | null>; count: number; max: number; office: boolean };
};

export default function PlusSheet({ open, onClose, photos, camera, file, photoCount, modelReadsImages, onFill, toBasht }: PlusSheetProps) {
  const router = useRouter();
  const full = photoCount >= IMAGE_LIMITS.maxImages;
  // synchronous inside the tap (iOS), then close
  const pick = (ref: RefObject<HTMLInputElement | null>) => () => { ref.current?.click(); onClose(); };
  const go = (href: string) => (e: MouseEvent) => { e.preventDefault(); onClose(); router.push(href); };
  return (
    <BottomSheet open={open} onClose={onClose} label="إضافة إلى الرسالة" title="إضافة إلى الرسالة" subtitle="تُرسل مع رسالتك التالية في هذه المحادثة" className="plus-sheet">
      <div className={"plus-tiles" + (toBasht ? " four" : "")}>
        <button type="button" className="plus-tile" onClick={pick(photos)} disabled={full}>
          <span className="plus-ico" data-tone="accent"><Icon name="image" size={22} /></span>
          <strong>الصور</strong><small>{full ? `بلغت ${IMAGE_LIMITS.maxImages} صور` : `حتى ${IMAGE_LIMITS.maxImages} صور`}</small>
        </button>
        <button type="button" className="plus-tile" onClick={pick(camera)} disabled={full}>
          <span className="plus-ico" data-tone="ai"><Icon name="camera" size={22} /></span>
          <strong>الكاميرا</strong><small>التقط صورة</small>
        </button>
        {toBasht && (
          <button type="button" className="plus-tile" onClick={pick(toBasht.picker)} disabled={toBasht.count >= toBasht.max}>
            <span className="plus-ico" data-tone="accent"><Icon name="upload" size={22} /></span>
            <strong>إلى باشت</strong><small>{toBasht.count >= toBasht.max ? `بلغت ${toBasht.max} ملفات` : toBasht.office ? "PDF ونص وWord وExcel" : "PDF ونصوص وجداول CSV"}</small>
          </button>
        )}
        <button type="button" className="plus-tile" onClick={pick(file)}>
          <span className="plus-ico" data-tone="gold"><Icon name="doc" size={22} /></span>
          {toBasht ? <><strong>حفظ على جهازك فقط</strong><small>لا يُرسل إلى باشت</small></> : <><strong>ملف</strong><small>يُحفظ على جهازك فقط</small></>}
        </button>
      </div>
      {modelReadsImages === false && <small className="plus-note" role="note">النموذج الحالي لهذه المحادثة لا يقرأ الصور؛ يُطلب تأكيدك قبل الإرسال.</small>}

      <section className="plus-group" aria-labelledby="plus-quick">
        <h3 id="plus-quick">أوامر سريعة · تُنفَّذ على جهازك</h3>
        <ul className="sheet-rows">
          {QUICK_FILLS.map((q) => (
            <li key={q.label}><button type="button" className="sheet-row" onClick={() => { onFill(q.text); onClose(); }}>
              <Icon name={q.icon} size={19} /><span className="grow"><bdi>{q.label}</bdi><small>{q.hint}</small></span></button></li>
          ))}
        </ul>
      </section>

      <section className="plus-group" aria-labelledby="plus-see">
        <h3 id="plus-see">اطّلع</h3>
        <ul className="sheet-rows">
          <li><a className="sheet-row" href="/memory" onClick={go("/memory")}><Icon name="archive" size={19} /><span className="grow">ذاكرة باشت<small>للقراءة</small></span></a></li>
          <li><a className="sheet-row" href="/integrations" onClick={go("/integrations")}><Icon name="spark" size={19} /><span className="grow">ما يستطيعه باشت الآن<small>القنوات والأدوات المفعّلة</small></span></a></li>
        </ul>
      </section>

      <p className="plus-foot"><Icon name="shield" size={16} />
        {toBasht
          ? <span>تُضغط الصور على جهازك وتُزال منها بيانات الموقع قبل الإرسال. «إلى باشت»: حتى {toBasht.max} ملفات في الرسالة (15 ميجابايت للملف)، يقرؤها باشت كمحتوى غير موثوق
            وتُحفظ في «ملفاتي · مع باشت»، وتراها قبل الإرسال إن قُصّ منها شيء.{toBasht.office ? "" : " ملفات Word وExcel وPowerPoint تبقى على جهازك الآن."}{" "}
            محادثتك مع باشت منفصلة عن واتساب، بذاكرة باشت المشتركة وصلاحيات المالك، والموافقات الحساسة في مساراتها.</span>
          : <span>تُضغط الصور على جهازك وتُزال منها بيانات الموقع قبل الإرسال. المستندات تبقى على هذا الجهاز (ملفاتي)، وإرسالها إلى باشت قريبًا.
          محادثتك مع باشت منفصلة عن واتساب، بذاكرة باشت المشتركة وصلاحيات المالك، والموافقات الحساسة في مساراتها.</span>}</p>
    </BottomSheet>
  );
}
