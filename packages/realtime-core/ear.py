"""第二只耳朵：让一个能听音频的模型用一句话说「对方听起来怎么样」。

ears.py 给的是数字（音高、响度、语速、气声……），准但干；这一只给的是人话：「带着笑，有点鼻音，背景有电视声」。
两样一起给回复端，数字拿来对照，描述拿来理解。

默认用阿里云百炼 qwen3.8-omni-flash（OpenAI 兼容接口，流式），任何支持 input_audio 的 chat/completions 接口都能换上。
录音只在内存里送这一次，不落盘。

电话里不能为了它拖着回复：转写开始的同时就送去听，最多等 PAIVOICE_EAR_WAIT 秒（默认 1.6），
赶上了就和这句话一起递；没赶上就让它晚一点单独递一条 ear 事件（同一个 turn_id）——
但晚到的只有听出明显情绪 / 身体状态（哭、笑、急、委屈、叹气……）才递，「平常」不递，免得每句跟一条吃上下文。

开关和调法：
  PAIVOICE_EAR=1                    打开（默认关）
  PAIVOICE_EAR_MODEL                默认 qwen3.8-omni-flash
  PAIVOICE_EAR_URL / _API_KEY       默认用百炼的地址和 PAIVOICE_DASHSCOPE_API_KEY
  PAIVOICE_EAR_WAIT=1.6             电话里最多等几秒
  PAIVOICE_EAR_MIN_SECONDS=1.5      太短的一句（嗯、好、哈哈）不送，只给数字，约省四分之一次数
  PAIVOICE_EAR_PROMPT               整段换掉提示词
  PAIVOICE_EAR_SKIP_REGEX           转写文字匹配到就不送（不想让云端听到的话题，自己写）
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re

import aiohttp

from asr import DASHSCOPE_KEY, wav

log = logging.getLogger("paivoice.ear")
SR = 16_000

ENABLED = os.getenv("PAIVOICE_EAR", "0") == "1"
MODEL = os.getenv("PAIVOICE_EAR_MODEL", "qwen3.8-omni-flash")
URL = os.getenv("PAIVOICE_EAR_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
KEY = os.getenv("PAIVOICE_EAR_API_KEY") or DASHSCOPE_KEY
WAIT = float(os.getenv("PAIVOICE_EAR_WAIT", "1.6"))
TIMEOUT = float(os.getenv("PAIVOICE_EAR_TIMEOUT", "10"))
MIN_SECONDS = float(os.getenv("PAIVOICE_EAR_MIN_SECONDS", "1.5"))
_SKIP = os.getenv("PAIVOICE_EAR_SKIP_REGEX", "")
SKIP = re.compile(_SKIP) if _SKIP else None

# 实测磨出来的几条：不用每句都找情绪；哭和喘分不清就直说；压到十几个字，背景没动静就不提，不写套话
PROMPT = os.getenv("PAIVOICE_EAR_PROMPT") or (
    "这是对方在电话里刚说的一段。只听声音本身，不要复述内容：说对方听起来怎么样——语气和情绪、"
    "声音状态（累、鼻音、哽咽、带笑、急、懒洋洋、压着声音、气声）、背景里有什么动静。只写听到的，不猜原因，不加引号，一行。"
    "听不出明显情绪就写「平常」，不用每句都找情绪；哭和喘分不清就写「分不清是哭还是喘」，不要默认往哽咽、压抑上靠。"
    "只写十五到二十个字；背景只在有明显动静时才提；不写「整体」「没明显情绪波动」这类套话。")

# 晚到的那句只有这些才递
NOTABLE = re.compile(os.getenv("PAIVOICE_EAR_NOTABLE_REGEX") or
                     r"哭|哽咽|抽泣|鼻音重|喘|哼哼|生气|愤怒|恼|凶|不耐烦|着急|急促|委屈|撒娇|笑出声|大笑|笑声|咯咯|激动|颤|发抖|叹气|叹息|难过|伤心|低落|沮丧|害怕|紧张|慌|虚弱|沙哑|分不清")


def should_listen(seconds: float, text: str = "") -> bool:
    if not ENABLED or not KEY or seconds < MIN_SECONDS:
        return False
    return not (SKIP and text and SKIP.search(text))


async def listen(http: aiohttp.ClientSession, pcm16: bytes) -> str | None:
    """返回一行描述；出错返回 None（不影响这句话照常递）。"""
    clip = pcm16[: SR * 2 * 90]   # 太长的只听前 90 秒
    body = {"model": MODEL, "stream": True, "modalities": ["text"],
            **({"enable_thinking": False} if MODEL.startswith("qwen3.") else {}),   # qwen3.x 默认先思考：不关要十来秒
            "messages": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": "data:audio/wav;base64," + base64.b64encode(wav(clip)).decode("ascii"), "format": "wav"}},
                {"type": "text", "text": PROMPT}]}]}
    headers = {"Authorization": f"Bearer {KEY}", "content-type": "application/json"}
    out = ""
    async with http.post(URL, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=TIMEOUT + 5)) as r:
        if r.status != 200:
            raise RuntimeError(f"ear model failed ({r.status})")
        async for raw in r.content:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:") or '"choices"' not in line:
                continue
            try:
                d = json.loads(line[5:])
                out += ((d["choices"][0].get("delta") or {}).get("content") or "")
            except Exception:  # noqa: BLE001
                continue
    out = re.sub(r"\s+", " ", out).strip().strip("「」\"“”")
    return out[:80] or None
