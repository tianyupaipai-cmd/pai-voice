"""耳蜗：不只听字，还听语气。

输入一段 16kHz 单声道 PCM（int16 bytes / numpy int16 / float32），输出一份韵律摘要：
  pitch        音高，有声帧基频中位数（Hz）
  pitch_trend  走向：rising 尾音上扬 / falling 往下沉 / flat 平
  energy       响度 0–1（有声帧 RMS 中位数，-40..-10 dBFS 映射）
  pace         语速，字/秒（要有转写字数）
  pauses       停顿次数（有声段之间 ≥300ms 的空隙）
  duration     时长（秒）
  hnr / cpp    气声度：HNR 谐噪比、CPPS 平滑倒谱峰值突出度（dB）。要装 praat-parselmouth，没装就不出这两项
  label        把上面翻成一句话，方便直接塞进提示词（「带一点气声，说得很慢，尾音往下沉」）

全在本机算，纯 numpy；不存录音、不外发。
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

SR = 16000
FRAME = 400        # 25ms
HOP = 160          # 10ms

try:  # 可选：parselmouth（Praat）——气声度 HNR/CPPS。撒娇、犯困、悄悄话和正常说话的区别常常就在这
    import parselmouth as _pm  # type: ignore
    from parselmouth.praat import call as _praat  # type: ignore
except Exception:  # noqa: BLE001
    _pm = None


def to_float(pcm: Any) -> np.ndarray:
    """bytes（PCM16 小端）/ int16 / float 一律转成 -1..1 的 float32。"""
    if isinstance(pcm, (bytes, bytearray, memoryview)):
        pcm = np.frombuffer(bytes(pcm), dtype="<i2")
    pcm = np.asarray(pcm)
    if pcm.dtype == np.int16:
        return pcm.astype(np.float32) / 32768.0
    return pcm.astype(np.float32)


def breathiness(x: np.ndarray, sr: int = SR) -> dict:
    """HNR 高 = 声音清亮；低 = 气声多。CPPS 是第二票，更抗噪。算不出来返回 {}。"""
    if _pm is None or len(x) < int(0.4 * sr):
        return {}
    try:
        snd = _pm.Sound(x.astype(np.float64), sampling_frequency=sr)
        out = {}
        harm = snd.to_harmonicity_cc(time_step=0.01, minimum_pitch=75.0)
        vals = harm.values[harm.values != -200]          # -200 = 无声帧
        if vals.size:
            out["hnr"] = round(float(vals.mean()), 1)
        try:
            pc = _praat(snd, "To PowerCepstrogram", 60.0, 0.002, 5000.0, 50.0)
            cpps = _praat(pc, "Get CPPS", False, 0.02, 0.0005, 60.0, 330.0, 0.05,
                          "parabolic", 0.001, 0.05, "Straight", "Robust")
            out["cpp"] = round(float(cpps), 1)
        except Exception:  # noqa: BLE001  Praat 参数随版本变，CPPS 算不出就只用 HNR
            pass
        return out
    except Exception:  # noqa: BLE001
        return {}


def _frames(x: np.ndarray) -> np.ndarray:
    if len(x) < FRAME:
        x = np.pad(x, (0, FRAME - len(x)))
    n = 1 + (len(x) - FRAME) // HOP
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    return x[idx]


def _pitch_autocorr(frame: np.ndarray) -> float:
    """单帧基频（自相关法），Hz；无声 / 噪声返回 0。"""
    frame = frame - frame.mean()
    if np.abs(frame).max() < 1e-4:
        return 0.0
    frame = frame * np.hanning(len(frame))
    corr = np.correlate(frame, frame, mode="full")[len(frame) - 1:]
    if corr[0] <= 0:
        return 0.0
    corr = corr / corr[0]
    lo, hi = SR // 400, SR // 70          # 70–400 Hz
    seg = corr[lo:hi]
    if len(seg) == 0:
        return 0.0
    k = int(np.argmax(seg))
    if seg[k] < 0.45:                     # 周期性不够 → 清音 / 噪声
        return 0.0
    return SR / (lo + k)


def _voicing(x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """逐帧 rms、有声掩码、基频（无声帧为 0）。"""
    fr = _frames(x)
    rms = np.sqrt((fr ** 2).mean(axis=1) + 1e-12)
    peak = float(rms.max()) or 1e-6
    voiced = rms > max(0.015, peak * 0.2)
    pitches = np.array([_pitch_autocorr(f) if v else 0.0 for f, v in zip(fr, voiced)])
    return rms, voiced, pitches


def analyze(pcm: Any, text: str = "", duration: float | None = None) -> dict[str, Any]:
    """返回 {pitch, pitch_trend, energy, pace, pauses, duration, hnr?, cpp?, label}。"""
    x = to_float(pcm)
    if duration is None:
        duration = len(x) / SR
    if len(x) < FRAME:
        return {"pitch": 0, "pitch_trend": "flat", "energy": 0.0, "pace": 0.0,
                "pauses": 0, "duration": round(duration, 2), "label": "没有声音"}

    rms, voiced_mask, pitches = _voicing(x)

    # 响度：有声段 rms 的中位数，-40dBFS..-10dBFS 映射到 0–1
    voiced_rms = rms[voiced_mask] if voiced_mask.any() else rms
    db = 20 * math.log10(float(np.median(voiced_rms)) + 1e-9)
    energy = max(0.0, min(1.0, (db + 40) / 30))

    # 音高：有声帧中位数；前后半段对比得走向
    valid = pitches[pitches > 0]
    if len(valid) >= 3:
        pitch = float(np.median(valid))
        half = len(valid) // 2
        a, b = np.median(valid[:half]), np.median(valid[half:])
        ratio = (b - a) / a if a else 0
        trend = "rising" if ratio > 0.08 else "falling" if ratio < -0.08 else "flat"
    else:
        pitch, trend = 0.0, "flat"

    # 停顿：有声段之间 ≥300ms（30 帧）的空隙
    pauses, gap, seen_voice = 0, 0, False
    for v in voiced_mask:
        if v:
            if seen_voice and gap >= 30:
                pauses += 1
            gap, seen_voice = 0, True
        else:
            gap += 1

    voiced_sec = float(voiced_mask.sum()) * HOP / SR
    nchars = len([c for c in text if not c.isspace()])
    pace = round(nchars / voiced_sec, 2) if voiced_sec > 0.3 and nchars else 0.0

    hb = breathiness(x)
    hnr, cpp = hb.get("hnr"), hb.get("cpp")
    # 气声：HNR 主票，CPPS 辅票（都偏低才算重，免得把环境噪声当气声）
    breathy = None
    if hnr is not None:
        if hnr < 8 or (hnr < 11 and cpp is not None and cpp < 10):
            breathy = "heavy"
        elif hnr < 12:
            breathy = "some"

    parts = []
    if breathy == "heavy":
        parts.append("气声很重（撒娇 / 犯困 / 悄悄话那种）")
    elif breathy == "some":
        parts.append("带一点气声")
    if energy > 0.75:
        parts.append("声音很大")
    elif energy < 0.3:
        parts.append("声音很轻")
    if pace >= 5:
        parts.append("说得很快")
    elif 0 < pace <= 2.2:
        parts.append("说得很慢")
    if pauses >= 2:
        parts.append("中间停了好几次")
    if trend == "rising":
        parts.append("尾音上扬")
    elif trend == "falling":
        parts.append("尾音往下沉")
    if pitch and pitch > 280:
        parts.append("音调偏高")

    return {
        **hb,
        "pitch": round(pitch),
        "pitch_trend": trend,
        "energy": round(energy, 2),
        "pace": pace,
        "pauses": pauses,
        "duration": round(duration, 2),
        "label": "，".join(parts) or "语气平稳",
    }


_TREND = {"rising": "上扬", "falling": "下沉", "flat": "平"}


def numbers_line(p: dict | None) -> str:
    """数字压成一行，给回复端对照：「音高 212Hz 下沉 · 响度 0.41 · 4.2 字/秒 · 停 1 次 · 2.8s · HNR 10.3」。"""
    if not p:
        return ""
    bits = []
    if p.get("pitch"):
        bits.append(f"音高 {p['pitch']}Hz {_TREND.get(p.get('pitch_trend'), '')}".strip())
    bits.append(f"响度 {p.get('energy', 0)}")
    if p.get("pace"):
        bits.append(f"{p['pace']} 字/秒")
    if p.get("pauses"):
        bits.append(f"停 {p['pauses']} 次")
    bits.append(f"{p.get('duration', 0)}s")
    if p.get("hnr") is not None:
        bits.append(f"HNR {p['hnr']}")
    if p.get("cpp") is not None:
        bits.append(f"CPPS {p['cpp']}")
    return " · ".join(bits)
