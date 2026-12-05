#!/usr/bin/env python3
"""B8-0: STT benchmark over the synthetic dialect samples. Models x (language=ar | none) x (clean | degraded)."""
import json, os, re, sys, time, uuid, urllib.request, concurrent.futures as cf

D = os.path.dirname(os.path.abspath(__file__))
META = json.load(open(f"{D}/samples/meta.json"))
MODELS = ["gpt-4o-transcribe", "gpt-4o-mini-transcribe", "whisper-1"]
CONDS = [("clean", "wav", "audio/wav"), ("deg", "webm", "audio/webm")]

NUM = {"ألف ومئتين وثلاثة وأربعين": "1243"}


def norm(s):
    s = re.sub(r"[ً-ْـ]", "", s)              # tashkeel, tatweel
    s = re.sub(r"[إأآٱ]", "ا", s).replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def edit(a, b):
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def multipart(fields, fname, ctype, data):
    b = uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    out += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n').encode() + data + b"\r\n"
    out += f"--{b}--\r\n".encode()
    return out, f"multipart/form-data; boundary={b}"


def stt(model, path, fname, ctype, lang):
    fields = {"model": model, "response_format": "json"}
    if lang:
        fields["language"] = "ar"
    data = open(path, "rb").read()
    body, ct = multipart(fields, fname, ctype, data)
    req = urllib.request.Request("https://api.openai.com/v1/audio/transcriptions", data=body,
                                 headers={"Authorization": "Bearer dummy", "Content-Type": ct})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            txt = json.load(r).get("text", "")
        return txt, time.time() - t0, None
    except urllib.error.HTTPError as e:
        return "", time.time() - t0, f"HTTP {e.code}: {e.read()[:160].decode('utf8', 'replace')}"
    except Exception as e:
        return "", time.time() - t0, type(e).__name__


jobs = []
for m in META:
    for cond, ext, ctype in CONDS:
        for model in MODELS:
            for lang in (True, False):
                jobs.append((m, cond, ext, ctype, model, lang))


def run(j):
    m, cond, ext, ctype, model, lang = j
    p = f"{D}/samples/{m['id']}_{cond}.{ext}"
    txt, dt, err = stt(model, p, f"{m['id']}.{ext}", ctype, lang)
    ref = norm(m["text"]); hyp = norm(txt)
    rw, hw = ref.split(), hyp.split()
    wer = edit(rw, hw) / max(1, len(rw))
    cer = edit(list(ref.replace(" ", "")), list(hyp.replace(" ", ""))) / max(1, len(ref.replace(" ", "")))
    keys = [norm(k) for k in m["keys"]]
    rec = sum(1 for k in keys if k in hyp or k in hyp.replace(" ", "")) / len(keys)
    return dict(id=m["id"], dialect=m["dialect"], cond=cond, model=model, lang=lang, wer=wer, cer=cer, key_recall=rec, secs=dt, err=err, hyp=txt)


res = []
with cf.ThreadPoolExecutor(6) as ex:
    for r in ex.map(run, jobs):
        res.append(r)
json.dump(res, open(f"{D}/stt_results.json", "w"), ensure_ascii=False, indent=1)
errs = [r for r in res if r["err"]]
print("runs:", len(res), "errors:", len(errs))
for e in errs[:5]:
    print(" err:", e["model"], e["cond"], e["err"])
# summary
from collections import defaultdict
agg = defaultdict(list)
for r in res:
    if not r["err"]:
        agg[(r["model"], r["lang"], r["dialect"], r["cond"])].append(r)
print("model | lang | dialect | cond | n | WER | CER | key-recall | avg s")
for k in sorted(agg):
    v = agg[k]
    n = len(v)
    print(k[0], "ar" if k[1] else "-", k[2], k[3], n, "%.2f" % (sum(x["wer"] for x in v) / n), "%.2f" % (sum(x["cer"] for x in v) / n),
          "%.2f" % (sum(x["key_recall"] for x in v) / n), "%.1f" % (sum(x["secs"] for x in v) / n))
