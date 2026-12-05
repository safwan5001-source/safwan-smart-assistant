#!/usr/bin/env python3
"""B8-1 lab: OpenAI Realtime over WebSocket (Platform key from OPENAI_API_KEY). Measures turn latency, barge-in, usage tokens and saves the voice output.
No production system is touched; instructions here are a generic lab persona (not the real one)."""
import asyncio, base64, json, os, ssl, subprocess, sys, time, wave
import websockets

D = os.path.dirname(os.path.abspath(__file__))
MODEL = os.environ.get("RT_MODEL", "gpt-realtime-2.1")
OUT = f"{D}/rt_out"; os.makedirs(OUT, exist_ok=True)
INSTR = ("أنت مساعد صوتي اسمه باشت لصاحب شركة خدمات بترولية ولوجستية. أجب بالعربية بإيجاز وبشكل طبيعي، "
         "وأجب بلهجة المتحدث نفسها (سعودية أو يمنية) دون مبالغة. لا تخترع أرقامًا أو حقائق عن الشركة؛ إن لم تعرف قل ذلك.")
# TLS: system trust by default; set RT_CA_BUNDLE only behind an intercepting proxy. Key: OPENAI_API_KEY (never printed).
CTX = ssl.create_default_context(cafile=os.environ.get("RT_CA_BUNDLE") or None)
API_KEY = os.environ.get("OPENAI_API_KEY", "")
if not API_KEY:
    sys.exit("set OPENAI_API_KEY (a Platform key with Realtime access) to run this lab")


def add_usage(acc, u):
    """Sum numeric usage fields recursively (input/output token details included) across responses."""
    for k, v in u.items():
        if isinstance(v, dict):
            add_usage(acc.setdefault(k, {}), v)
        elif isinstance(v, (int, float)):
            acc[k] = acc.get(k, 0) + v


def pcm24(path):
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "24000", "-"], capture_output=True, check=True).stdout


def wav(path, pcm):
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(pcm)


async def session(tag, audio_path, barge_after=None, vad="server_vad", lang=None):
    url = f"wss://api.openai.com/v1/realtime?model={MODEL}"
    inp = {"format": {"type": "audio/pcm", "rate": 24000}, "turn_detection": {"type": vad} if vad != "server_vad" else {"type": "server_vad", "silence_duration_ms": 400, "interrupt_response": True, "create_response": True},
           "transcription": {"model": "gpt-4o-transcribe", **({"language": lang} if lang else {})}}
    res = {"tag": tag, "model": MODEL}
    t0 = time.time()
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {API_KEY}"}, ssl=CTX, max_size=None, open_timeout=30) as ws:
        res["connect_s"] = round(time.time() - t0, 2)
        await ws.send(json.dumps({"type": "session.update", "session": {"type": "realtime", "instructions": INSTR,
                                  "audio": {"input": inp, "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "cedar"}}}}))
        pcm = pcm24(audio_path)
        silence = b"\x00\x00" * 24000 * 2  # 2 s of silence after speech so VAD closes the turn
        chunk = 24000 * 2 // 10             # 100 ms
        out_pcm = bytearray(); first_delta = None; sent_end = None; events = []; transcripts = {}
        usage = {}; cancelled_at = None; speech_started_at = None; barge_sent = None

        async def sender():
            nonlocal sent_end
            await asyncio.sleep(0.5)
            data = pcm + silence
            for i in range(0, len(data), chunk):
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(data[i:i + chunk]).decode()}))
                if i + chunk >= len(pcm) and sent_end is None:
                    sent_end = time.time()
                await asyncio.sleep(0.1)  # real-time pacing
        st = asyncio.create_task(sender())

        async def barge():
            nonlocal barge_sent
            # wait for first output, then speak again (user interrupts)
            while first_delta is None:
                await asyncio.sleep(0.05)
            await asyncio.sleep(barge_after)
            barge_sent = time.time()
            data = pcm24(f"{D}/samples/S5_clean.wav") + silence  # trailing silence so server VAD closes the interrupting turn
            for i in range(0, len(data), chunk):
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(data[i:i + chunk]).decode()}))
                await asyncio.sleep(0.1)
        bt = asyncio.create_task(barge()) if barge_after else None

        deadline = time.time() + 60
        try:
            while time.time() < deadline:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
                t = msg.get("type", "")
                events.append(t)
                if t.endswith("audio.delta") and "output" in t:
                    if first_delta is None:
                        first_delta = time.time()
                    out_pcm += base64.b64decode(msg["delta"])
                elif t == "input_audio_buffer.speech_started" and barge_sent and speech_started_at is None:
                    speech_started_at = time.time()
                elif t == "response.cancelled":
                    cancelled_at = cancelled_at or time.time()
                elif t == "conversation.item.input_audio_transcription.completed":
                    transcripts.setdefault("user", []).append(msg.get("transcript", ""))
                elif t.endswith("audio_transcript.done"):
                    transcripts.setdefault("assistant", []).append(msg.get("transcript", ""))
                elif t == "response.done":
                    r = msg.get("response", {})
                    add_usage(usage, r.get("usage") or {})
                    if r.get("status") == "cancelled":
                        cancelled_at = cancelled_at or time.time()
                    elif not barge_after or cancelled_at:
                        # normal turn finished, or the post-interruption response finished
                        await asyncio.sleep(0.5)
                        break
                elif t == "error":
                    res.setdefault("errors", []).append(msg.get("error", {}).get("message", "")[:160])
        except asyncio.TimeoutError:
            res["timeout"] = True
        st.cancel()
        if bt: bt.cancel()
    res["turn_latency_s"] = round(first_delta - sent_end, 2) if first_delta and sent_end else None
    res["out_audio_s"] = round(len(out_pcm) / 48000, 2)
    res["usage"] = usage
    res["transcripts"] = transcripts
    if barge_after:
        res["barge"] = {"speech_started_after_s": round(speech_started_at - barge_sent, 2) if speech_started_at else None,
                        "cancel_after_s": round(cancelled_at - barge_sent, 2) if cancelled_at else None}
    if out_pcm:
        wav(f"{OUT}/{tag}.wav", bytes(out_pcm))
    res["event_types"] = sorted(set(events))[:40]
    return res


async def main():
    cases = [("S3", "S3_clean.wav", None), ("S6", "S6_clean.wav", None), ("Y3", "Y3_clean.wav", None), ("Y5", "Y5_clean.wav", None)]
    results = []
    for tag, f, b in cases:
        try:
            results.append(await session(f"rt_{tag}", f"{D}/samples/{f}", b))
        except Exception as e:
            results.append({"tag": tag, "error": f"{type(e).__name__}: {str(e)[:200]}"})
    # barge-in: a long-answer question; the user speaks again 1.5 s after the answer starts
    try:
        results.append(await session("rt_barge", f"{D}/samples/Y3_clean.wav", barge_after=1.5))
    except Exception as e:
        results.append({"tag": "barge", "error": f"{type(e).__name__}: {str(e)[:200]}"})
    json.dump(results, open(f"{D}/rt_results.json", "w"), ensure_ascii=False, indent=1)
    for r in results:
        print(json.dumps({k: v for k, v in r.items() if k != "event_types"}, ensure_ascii=False)[:900])

asyncio.run(main())
