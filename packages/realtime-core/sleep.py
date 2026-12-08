"""睡觉模式：通话开着睡觉时，哪些声音递给回复端、什么时候算睡着了、早上什么时候自动关。

为什么要有：有人喜欢开着电话睡觉。睡着以后，呼吸、翻身、梦话、房间里的声音都会被转写成「一句话」，
不加区分地递进去，回复端会被刷屏，还可能对着呼吸声说话把人吵醒。可要是过滤得太狠，又会吞掉真的话：
半夜叫一声名字、小声说「我睡不着」，都比安静重要。所以这里的原则是：**宁可多递，也别吞真话**。

规则（顺序就是判断顺序）：
  1. 听出在哭（第二只耳朵的描述里有 哭 / 抽泣 / 哽咽）→ 一定递。
  2. 叫了名字（PAIVOICE_SLEEP_CALL_NAMES，正则，写你家里叫 TA 的称呼，比如「宝宝|亲爱的|TA的名字」）→ 一定递，哪怕只有两个字。
  3. 什么字都没有 → 不递。
  4. 很轻（响度 < PAIVOICE_SLEEP_MIN_ENERGY）又只有一两个字 → 不递（多半是呼吸、翻身、背景音）。
  5. 其余照递，但标上「睡觉模式：可能在说梦话」，让回复端自己判断要不要开口。

安静：单字、哼声（嗯、哼、唔……）不算真开口，不会把「安静了多久」重新计时；连续安静
PAIVOICE_SLEEP_ASLEEP_SECONDS 秒，给回复端递一条 asleep 事件（这段安静只递一次）。挂不挂由回复端自己定，这里不挂。

早上自动关：每天 PAIVOICE_SLEEP_WAKE_HOURS（默认 6-14 点）里第一句正常的话（去掉标点 ≥ 3 个字、不是哼声、不是在哭）
→ 自动关睡觉模式。刚开睡觉模式的 PAIVOICE_SLEEP_WAKE_GRACE_SECONDS 秒内不自动关：人刚说要睡，回笼觉翻身、
嘟囔一句也不该当成醒了。

所有数值都没有对所有人正确的一组，请按你家的麦克风、房间和睡觉习惯调。我们自己家另外用声纹挡「不是本人的声音」
（电视、视频里的人），这一步依赖各家的声纹方案，没有放进公开版；需要的话在 should_pass 前面加一道。
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime

CALL_NAMES = re.compile(os.environ["PAIVOICE_SLEEP_CALL_NAMES"]) if os.getenv("PAIVOICE_SLEEP_CALL_NAMES") else None
MIN_ENERGY = float(os.getenv("PAIVOICE_SLEEP_MIN_ENERGY", "0.15"))          # 响度 0–1（ears.py 的 energy）
ASLEEP_SECS = int(os.getenv("PAIVOICE_SLEEP_ASLEEP_SECONDS", "1200"))       # 连续安静多久递一条 asleep
WAKE_GRACE = int(os.getenv("PAIVOICE_SLEEP_WAKE_GRACE_SECONDS", "1200"))    # 开睡觉模式后多久内不自动关
_wh = os.getenv("PAIVOICE_SLEEP_WAKE_HOURS", "6-14").split("-")
WAKE_FROM, WAKE_TO = int(_wh[0]), int(_wh[1]) if len(_wh) > 1 else 14
WAKE_MIN_CHARS = int(os.getenv("PAIVOICE_SLEEP_WAKE_MIN_CHARS", "3"))

PUNCT = re.compile(r"[\s，。！？、,.!?~～…：:；;「」\"'“”()（）]+")
HUM_ONLY = re.compile(r"^[嗯哼唔呜啊哦噢呃额恩mMhH]{1,6}$")
CRYING = re.compile(r"哭|抽泣|哽咽")

NOTE = "睡觉模式：对方可能在说梦话，或刚醒、迷迷糊糊。要不要开口你自己判断；没必要就别回，免得把人吵醒。"
INTRO_ON = "对方开了睡觉模式，准备睡了。之后递来的话可能是梦话、呼吸或翻身声，会标「睡觉模式」；叫你名字、在哭的一定会递。"
INTRO_OFF = {"client": "对方关了睡觉模式。", "morning": "早上对方开口说了句完整的话，睡觉模式自动关了。"}


def clean(text: str) -> str:
    return PUNCT.sub("", text or "")


def is_crying(ear_desc: str | None) -> bool:
    return bool(ear_desc and CRYING.search(ear_desc))


def is_unclear(text: str) -> bool:
    """单字、哼声：递，但不算真开口（不重置安静计时）。"""
    c = clean(text)
    return len(c) < 2 or bool(HUM_ONLY.match(c))


def filter_reason(text: str, energy: float | None, ear_desc: str | None) -> str:
    """返回不递的原因；空串 = 递。只返回原因，不记她说了什么。"""
    if is_crying(ear_desc):
        return ""
    c = clean(text)
    if CALL_NAMES and CALL_NAMES.search(c):
        return ""
    if not c:
        return "没说出字"
    if energy is not None and energy < MIN_ENERGY and len(c) <= 2:
        return "太轻又只有一两个字"
    return ""


def wakes_up(text: str, ear_desc: str | None, sleep_since: float, now: float | None = None) -> bool:
    """早上第一句正常的话 → 自动关睡觉模式。"""
    now = now or time.time()
    if sleep_since and now - sleep_since < WAKE_GRACE:
        return False
    if is_crying(ear_desc) or not (WAKE_FROM <= datetime.fromtimestamp(now).hour < WAKE_TO):
        return False
    c = clean(text)
    return len(c) >= WAKE_MIN_CHARS and not HUM_ONLY.match(c)
