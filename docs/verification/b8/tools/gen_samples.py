#!/usr/bin/env python3
"""B8-0: build standard Arabic-dialect STT test samples (synthetic TTS, clean + degraded). No secrets: the API key is injected by the proxy."""
import json, os, subprocess, sys, time, urllib.request

OUT = os.path.dirname(os.path.abspath(__file__)) + "/samples"
os.makedirs(OUT, exist_ok=True)

SENT = [
    # id, dialect, text, key terms (numbers/names to recall)
    ("S1", "saudi", "أبغى أعرف كم باقي من الشحنة اللي طلعت أمس لجدة", ["أبغى", "الشحنة", "لجدة"]),
    ("S2", "saudi", "وش وضع فاتورة الشركة رقم ألف ومئتين وثلاثة وأربعين، هي مسددة ولا للحين؟", ["فاتورة", "1243", "مسددة"]),
    ("S3", "saudi", "لو سمحت ذكرني بكرة الساعة تسعة ونص أكلم المورد عن سعر الديزل", ["بكرة", "تسعة", "الديزل"]),
    ("S4", "saudi", "ما قدرت أدخل على النظام من الصباح، شيك لي عليه وقل لي وش المشكلة", ["النظام", "شيك", "المشكلة"]),
    ("S5", "saudi", "جهّز لي تقرير المبيعات لهالأسبوع وارسله لي على الواتساب", ["تقرير", "المبيعات", "الواتساب"]),
    ("S6", "saudi", "الحين الوايت واصل الرياض ولا للحين في الطريق؟", ["الوايت", "الرياض", "الطريق"]),
    ("Y1", "yemeni", "ايش وضع الشحنة حقنا، وصلت ولا لسا في الطريق؟", ["الشحنة", "حقنا", "لسا"]),
    ("Y2", "yemeni", "دحين أنا في الشغل، كلمني بعد الظهر لو سمحت", ["دحين", "الشغل", "الظهر"]),
    ("Y3", "yemeni", "بغيت أعرف كم سعر الديزل اليوم وكم الكمية المتوفرة عندنا في المخزن", ["بغيت", "الديزل", "المخزن"]),
    ("Y4", "yemeni", "مرة غلبني النظام اليوم، ما يفتح لي الفواتير حق الشهر اللي فات", ["غلبني", "الفواتير", "الشهر"]),
    ("Y5", "yemeni", "قل للسواق يوقف عند المحطة ويصور لي الحمولة قبل ما يتحرك", ["للسواق", "المحطة", "الحمولة"]),
    ("Y6", "yemeni", "ارسل لي حساب العميل حق صنعاء، المبلغ ثلاثة ملايين وخمسمئة ألف ريال", ["صنعاء", "ملايين", "ريال"]),
]
ACCENT = {
    "saudi": "Speak Arabic in a natural conversational Saudi (Najdi) accent, like a person talking on a voice note. Normal pace.",
    "yemeni": "Speak Arabic in a natural conversational Yemeni (Sanaani) accent, like a person talking on a voice note. Normal pace.",
}


def tts(text, accent, path):
    body = json.dumps({"model": "gpt-4o-mini-tts", "voice": "cedar", "input": text,
                       "instructions": ACCENT[accent], "response_format": "wav"}).encode()
    req = urllib.request.Request("https://api.openai.com/v1/audio/speech", data=body,
                                 headers={"Authorization": "Bearer dummy", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r, open(path, "wb") as f:
        f.write(r.read())


meta = []
for sid, dia, text, keys in SENT:
    clean = f"{OUT}/{sid}_clean.wav"
    if not os.path.exists(clean):
        tts(text, dia, clean)
    # degraded: band-limited + noise at roughly 15 dB SNR, re-encoded as Opus/WebM like a browser MediaRecorder
    deg = f"{OUT}/{sid}_deg.webm"
    if not os.path.exists(deg):
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-i", clean,
            "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.02:sample_rate=24000",
            "-filter_complex", "[0:a]highpass=f=200,lowpass=f=3800[a];[a][1:a]amix=inputs=2:duration=first:weights=1 0.35[m]",
            "-map", "[m]", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k", deg], check=True)
    meta.append({"id": sid, "dialect": dia, "text": text, "keys": keys})
json.dump(meta, open(f"{OUT}/meta.json", "w"), ensure_ascii=False, indent=1)
print("samples:", len(meta))
