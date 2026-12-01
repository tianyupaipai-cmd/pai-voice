"""转写链：本地优先，云端兜底。

PAIVOICE_ASR_CHAIN 按顺序写要用的几家，逗号隔开，前一家没听到 / 出错就交给下一家：
  local   本机转写服务（见 packages/asr-local：Qwen3-ASR，Apple 芯片上一句一两百毫秒）
  qwen    阿里云百炼 qwen3-asr-flash（OpenAI 兼容接口，要 PAIVOICE_DASHSCOPE_API_KEY）
  groq    Groq whisper-large-v3-turbo（要 PAIVOICE_ASR_API_KEY 或 GROQ_API_KEY）
  mock    不转写（本地开发）
例：PAIVOICE_ASR_CHAIN=local,qwen,groq。没写 CHAIN 时沿用旧的 PAIVOICE_ASR_PROVIDER（只用那一家）。

热词 PAIVOICE_ASR_HOTWORDS（逗号或顿号隔开）：人名、专有名词。云端写进提示，本地按它官方的用法空格隔开递过去。

本地模型的两个毛病，实测后加了拦截（拦下就交给下一家，不丢这句）：
  1. 没声音 / 只有喘、咳、嗯的短段，本地会把热词表原样吐出来 —— 输出里热词占了六成以上就当没听到；
  2. 很安静的段里吐出一两个热词编成的句子 —— 段的有声响度低于 -40 dBFS 且输出含热词，不信它。
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import time
import wave

import aiohttp
import numpy as np

log = logging.getLogger("paivoice.asr")
SR = 16_000

CHAIN = [p.strip() for p in (os.getenv("PAIVOICE_ASR_CHAIN") or os.getenv("PAIVOICE_ASR_PROVIDER", "mock")).split(",") if p.strip()]
HOTWORDS = [w.strip() for w in re.split(r"[,，、]", os.getenv("PAIVOICE_ASR_HOTWORDS", "")) if w.strip()]
LANGUAGE = os.getenv("PAIVOICE_ASR_LANGUAGE", "zh")
TOTAL_TIMEOUT = float(os.getenv("PAIVOICE_ASR_TIMEOUT", "20"))

LOCAL_URL = os.getenv("PAIVOICE_ASR_LOCAL_URL", "http://127.0.0.1:8793/transcribe")
LOCAL_TIMEOUT = float(os.getenv("PAIVOICE_ASR_LOCAL_TIMEOUT", "5"))

DASHSCOPE_KEY = os.getenv("PAIVOICE_DASHSCOPE_API_KEY") or os.getenv("DASHSCOPE_API_KEY", "")
DASHSCOPE_URL = os.getenv("PAIVOICE_DASHSCOPE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
QWEN_ASR_MODEL = os.getenv("PAIVOICE_QWEN_ASR_MODEL", "qwen3-asr-flash")
QWEN_CONTEXT = os.getenv("PAIVOICE_QWEN_ASR_CONTEXT", "")   # 可选：一句场景说明，如「以下是两个人的普通话电话」

GROQ_KEY = os.getenv("PAIVOICE_ASR_API_KEY") or os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("PAIVOICE_GROQ_ASR_MODEL", "whisper-large-v3-turbo")


def wav(pcm16: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SR)
        out.writeframes(pcm16)
    return buf.getvalue()


def _float(pcm16: bytes) -> np.ndarray:
    return np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0


def quiet_db(f: np.ndarray) -> float:
    """有声帧 RMS 中位数（dBFS），和 ears.py 的「响度」同一口径：低于 -40 就是响度 0。"""
    n = int(0.025 * SR)
    if len(f) < n:
        return -120.0
    fr = f[: len(f) // n * n].reshape(-1, n)
    rms = np.sqrt((fr ** 2).mean(axis=1) + 1e-12)
    voiced = rms[rms > max(0.015, float(rms.max()) * 0.2)]
    return 20 * float(np.log10(float(np.median(voiced if len(voiced) else rms)) + 1e-9))


def hotword_dump(text: str) -> bool:
    """输出里热词占了六成以上（至少三个不同的词）= 本地模型没听到东西、把热词表吐出来了。"""
    t = re.sub(r"[\s，。！？、,.!?~…：:；;「」\"'“”]", "", text or "")
    hit = [w for w in HOTWORDS if w in t]
    if len(hit) < 3 or not t:
        return False
    return sum(len(w) * t.count(w) for w in hit) / len(t) >= 0.6


async def _local(http: aiohttp.ClientSession, pcm16: bytes) -> str | None:
    f = _float(pcm16)
    b64 = base64.b64encode(f.astype("<f4").tobytes()).decode()
    async with http.post(LOCAL_URL, json={"pcm_b64": b64, "context": " ".join(HOTWORDS)},
                         timeout=aiohttp.ClientTimeout(total=LOCAL_TIMEOUT)) as r:
        d = await r.json()
    text = str(d.get("text") or "").strip()
    if not text or hotword_dump(text):
        log.info("local %s（%sms），交给下一家", "没听到" if not text else "吐了热词表", d.get("ms"))
        return None
    if HOTWORDS and quiet_db(f) < -40 and any(w in text for w in HOTWORDS):
        log.info("local 在很安静的段里出了热词，交给下一家")   # 日志不记转写原文（docs/SECRETS.md）
        return None
    return text


async def _qwen(http: aiohttp.ClientSession, pcm16: bytes) -> str | None:
    if not DASHSCOPE_KEY:
        raise RuntimeError("qwen ASR needs PAIVOICE_DASHSCOPE_API_KEY")
    context = " ".join(x for x in (QWEN_CONTEXT, ("常出现的词：" + "、".join(HOTWORDS)) if HOTWORDS else "") if x)
    body = {
        "model": QWEN_ASR_MODEL,
        "messages": ([{"role": "system", "content": [{"type": "text", "text": context}]}] if context else []) + [
            {"role": "user", "content": [{"type": "input_audio", "input_audio": {
                "data": "data:audio/wav;base64," + base64.b64encode(wav(pcm16)).decode("ascii"), "format": "wav"}}]}],
        "modalities": ["text"],
        "asr_options": {"language": LANGUAGE, "enable_itn": True},
    }
    headers = {"Authorization": f"Bearer {DASHSCOPE_KEY}", "content-type": "application/json"}
    async with http.post(DASHSCOPE_URL, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
        data = await r.json(content_type=None)
        if r.status != 200:
            raise RuntimeError(f"qwen ASR failed ({r.status})")
    text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if isinstance(text, list):
        text = "".join(c.get("text", "") for c in text if isinstance(c, dict))
    return text.strip() or None


async def _groq(http: aiohttp.ClientSession, pcm16: bytes) -> str | None:
    if not GROQ_KEY:
        raise RuntimeError("groq ASR needs PAIVOICE_ASR_API_KEY")
    form = aiohttp.FormData()
    form.add_field("file", wav(pcm16), filename="turn.wav", content_type="audio/wav")
    form.add_field("model", GROQ_MODEL)
    form.add_field("language", LANGUAGE)
    if HOTWORDS:
        form.add_field("prompt", "、".join(HOTWORDS))
    async with http.post("https://api.groq.com/openai/v1/audio/transcriptions", data=form,
                         headers={"Authorization": f"Bearer {GROQ_KEY}"}, timeout=aiohttp.ClientTimeout(total=15)) as r:
        if r.status != 200:
            raise RuntimeError(f"groq ASR failed ({r.status})")
        return str((await r.json()).get("text", "")).strip() or None


PROVIDERS = {"local": _local, "qwen": _qwen, "groq": _groq}


async def _chain(http: aiohttp.ClientSession, pcm16: bytes) -> tuple[str, str]:
    errors = []
    for name in CHAIN:
        if name == "mock":
            return "", "mock"
        fn = PROVIDERS.get(name)
        if fn is None:
            errors.append(f"{name}: unknown")
            continue
        t0 = time.monotonic()
        try:
            text = await fn(http, pcm16)
            if text:
                log.info("转写走 %s（%dms）", name, int((time.monotonic() - t0) * 1000))
                return text, name
        except Exception as e:  # noqa: BLE001  不把服务商返回的正文带出去
            errors.append(f"{name}: {type(e).__name__}")
            log.warning("%s 转写失败（%.2fs）：%s", name, time.monotonic() - t0, e)
    if errors and len(errors) == len(CHAIN):
        raise RuntimeError("ASR failed: " + "; ".join(errors))
    return "", ""


async def transcribe(http: aiohttp.ClientSession, pcm16: bytes) -> tuple[str, str]:
    """返回 (文字, 哪一家转的)。全都没听到返回 ("", "")；全都出错抛 RuntimeError；总超时返回空。"""
    try:
        return await asyncio.wait_for(_chain(http, pcm16), timeout=TOTAL_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("转写总超时 %.0fs", TOTAL_TIMEOUT)
        return "", ""
