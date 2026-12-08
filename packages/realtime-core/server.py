#!/usr/bin/env python3
"""PaiVoice realtime core.

This is the model-neutral part of a call: PCM16 audio comes from the web
client, the selected ASR transcribes it, an Adapter returns text, and the
selected TTS turns reply sentences into audio.  It deliberately contains no
personal prompt, memory, voice ID, server address, or provider credential.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import io
import json
import os
import time
import uuid
import wave
from dataclasses import dataclass, field

import aiohttp

from vision import DIFF_THRESHOLD, Eyes
import asr
import ear
import ears
import sleep as sleepmode
import numpy as np
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

SAMPLE_RATE = 16_000
HOST = os.getenv("PAIVOICE_HOST", "127.0.0.1")
PORT = int(os.getenv("PAIVOICE_PORT", "8780"))
TOKEN = os.getenv("PAIVOICE_TOKEN", "")
MAX_MESSAGE_BYTES = int(os.getenv("PAIVOICE_MAX_MESSAGE_BYTES", str(16 * 1024 * 1024)))   # 单条消息上限（音频块、画面帧都远小于这个）
TTS_PROVIDER = os.getenv("PAIVOICE_TTS_PROVIDER", "mock")
TTS_KEY = os.getenv("PAIVOICE_TTS_API_KEY") or os.getenv("ELEVENLABS_API_KEY", "")
ELEVEN_VOICE = os.getenv("PAIVOICE_ELEVEN_VOICE_ID", "")
ADAPTER_URL = os.getenv("PAIVOICE_ADAPTER_URL", "")
ADAPTER_TOKEN = os.getenv("PAIVOICE_ADAPTER_TOKEN", "")
MAX_TURN_SECONDS = int(os.getenv("PAIVOICE_MAX_TURN_SECONDS", "60"))
# 断线接回：连接断了先不算挂，这么多秒内带着 call_session_id 连回来就接着同一通（手机切网络、锁屏常这样）
RESUME_WINDOW = float(os.getenv("PAIVOICE_RESUME_SECONDS", "60"))
# 耳朵（docs/EARS.md）：每句话除了字，再给回复端一份语气——韵律数字（本机算）、可选的「第二只耳朵」一句话描述
EARS = os.getenv("PAIVOICE_EARS", "1") != "0"                      # 韵律数字，默认开（纯本机、几毫秒）


def wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(pcm)
    return buffer.getvalue()


async def transcribe(http: aiohttp.ClientSession, pcm: bytes) -> str:
    """转写链见 asr.py（PAIVOICE_ASR_CHAIN，本地优先、云端兜底）。只回文字；出错信息可以给前端看，不带服务商正文。"""
    text, _ = await asr.transcribe(http, pcm)
    return text


async def request_reply(http: aiohttp.ClientSession, turn: dict) -> str:
    """Call any PaiVoice Adapter HTTP endpoint.

    It receives {call_session_id, turn_id, transcript} and returns
    {reply: string}.  A production adapter may queue terminal output before
    returning; this core does not need to know which model sits behind it.
    """
    if not ADAPTER_URL:
        return f"我听见了：{turn['transcript']}" if turn["transcript"] else "我没有听清楚。"
    headers = {"content-type": "application/json"}
    if ADAPTER_TOKEN:
        headers["authorization"] = f"Bearer {ADAPTER_TOKEN}"
    async with http.post(ADAPTER_URL.rstrip("/") + "/turn", json=turn, headers=headers,
                         timeout=aiohttp.ClientTimeout(total=120)) as response:
        if response.status != 200:
            raise RuntimeError(f"Adapter request failed ({response.status})")
        result = await response.json()
    return str(result.get("reply", "")).strip()


async def synthesize(http: aiohttp.ClientSession, text: str) -> bytes | None:
    """ElevenLabs is optional. Without a TTS provider, the client still gets text."""
    if TTS_PROVIDER == "mock" or not text:
        return None
    if TTS_PROVIDER != "elevenlabs" or not TTS_KEY or not ELEVEN_VOICE:
        raise RuntimeError("TTS provider is not configured")
    headers = {"xi-api-key": TTS_KEY, "accept": "audio/mpeg", "content-type": "application/json"}
    body = {"text": text, "model_id": "eleven_multilingual_v2"}
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE}/stream"
    async with http.post(url, headers=headers, json=body) as response:
        if response.status != 200:
            raise RuntimeError(f"TTS request failed ({response.status})")
        return await response.read()


EYE_FILE = os.getenv("PAIVOICE_EYE_FILE", "/tmp/paivoice-eye-latest.jpg")   # 对方摄像头最新一帧；关摄像头/挂断时删

# 陪伴模式：对方在工作学习时挂着摄像头，核心不再逐帧描述，只在离开/回来/小动作/太久没动静时给适配器一条 companion 事件
COMP_ABSENT_SECS = int(os.getenv("PAIVOICE_COMPANION_ABSENT_SECONDS", "120"))      # 走开多久算离开
COMP_NUDGE_COOLDOWN = int(os.getenv("PAIVOICE_COMPANION_NUDGE_SECONDS", "120"))    # 离开/回来/小动作共用的冷却
COMP_STILL_SECS = int(os.getenv("PAIVOICE_COMPANION_STILL_SECONDS", "1800"))       # 多久没动静提醒一次（喝水/站起来轮流）
COMP_ASSESS_MIN = int(os.getenv("PAIVOICE_COMPANION_ASSESS_MIN_SECONDS", "60"))    # 模型最少隔多久问一次
COMP_ASSESS_MAX = int(os.getenv("PAIVOICE_COMPANION_ASSESS_MAX_SECONDS", "300"))   # 没动静也保底问一次
COMP_DIFF_MULT = float(os.getenv("PAIVOICE_COMPANION_DIFF_MULT", "2"))            # 像素差门槛倍数

# 屏幕共享：前端约 2 秒一帧（画面或字幕变了才发），核心攒着，每 SCREEN_STORY_SECS 秒把这几帧按顺序一起交给模型串一次
SCREEN_STORY_SECS = float(os.getenv("PAIVOICE_SCREEN_STORY_SECONDS", "10"))
SCREEN_STORY_FRAMES = int(os.getenv("PAIVOICE_SCREEN_STORY_FRAMES", "5"))
# 一起看电影（前端 setWatchTitle 告诉了片名）：一分钟一段、多挑几帧、剧情讲足，但每段控字数，省回复端的上下文
FILM_STORY_SECS = float(os.getenv("PAIVOICE_FILM_STORY_SECONDS", "60"))
FILM_STORY_FRAMES = int(os.getenv("PAIVOICE_FILM_STORY_FRAMES", "8"))
FILM_MAX_CHARS = int(os.getenv("PAIVOICE_FILM_MAX_CHARS", "400"))


def save_eye_file(jpeg: bytes) -> None:
    try:
        with open(EYE_FILE + ".tmp", "wb") as f:
            f.write(jpeg)
        os.replace(EYE_FILE + ".tmp", EYE_FILE)
    except OSError:
        pass


def remove_eye_file() -> None:
    for path in (EYE_FILE, EYE_FILE + ".tmp"):
        try:
            os.unlink(path)
        except OSError:
            pass


async def notify_adapter(http: aiohttp.ClientSession, event: dict) -> None:
    """可选：把摄像头开关 / 画面描述这类不是"一轮话"的事件 POST 到适配器的 /event。适配器没实现就当没这回事。"""
    if not ADAPTER_URL:
        return
    headers = {"content-type": "application/json"}
    if ADAPTER_TOKEN:
        headers["authorization"] = f"Bearer {ADAPTER_TOKEN}"
    try:
        async with http.post(ADAPTER_URL.rstrip("/") + "/event", json=event, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=10)) as response:
            await response.read()
    except Exception:  # noqa: BLE001
        pass


@dataclass
class Call:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    audio: bytearray = field(default_factory=bytearray)
    active: bool = False
    generation: int = 0
    video: bool = False                       # 对方开着摄像头（通话中可随时开关，和语音并行）
    video_mode: str = "live"                  # live 画面变就描述 / companion 陪伴：只在离开、回来、小动作、太久没动静时开口
                                              # / screen 屏幕共享：每几秒把几帧串成一段（看剧、打游戏）
    eyes: Eyes = field(default_factory=Eyes)
    comp: dict = field(default_factory=dict)
    screen_buf: list = field(default_factory=list)   # 屏幕共享：上次串完之后攒的 (时间, jpeg)
    screen_story_at: float = 0.0
    camera_mode: str = "live"                 # 切到屏幕共享前摄像头用的模式，关屏幕共享后回到它
    ws: object = None                         # 现在挂在这一通上的连接；断线等接回时是 None
    detached_at: float = 0.0                  # 连接断开的时间（等接回中）
    end_task: object = None                   # 等接回的倒计时
    ended: bool = False
    watch_title: str = ""                     # 一起看电影：前端告诉的片名；空 = 普通屏幕共享
    interrupts: int = 0                       # 对方开口打断的次数：只停正在念的那句，排着的照念
    speak_lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # 回复一句一句按顺序念，后到的不顶掉先到的
    sleep: bool = False                       # 睡觉模式（sleep.py）：开着电话睡觉
    sleep_since: float = 0.0
    sleep_quiet_since: float = 0.0            # 上次「真开口」（单字、哼声不算）
    asleep_sent: bool = False                 # 这段安静已经递过 asleep
    sleep_task: object = None

    def companion_reset(self) -> None:
        self.comp = {"present": None, "absent_since": 0.0, "left_reported": False,
                     "last_nudge": 0.0, "last_assess": 0.0, "still_since": time.time(), "reminders": 0}

    def begin_turn(self) -> None:
        self.active = True
        self.audio.clear()

    def end_turn(self) -> bytes:
        self.active = False
        max_bytes = SAMPLE_RATE * 2 * MAX_TURN_SECONDS
        return bytes(self.audio[-max_bytes:])


SCREEN_INTRO = ("对方共享了屏幕，可能在看剧、玩游戏或看网页，想和你一起看。大约每 {secs} 秒来一条 screen 事件："
                "把这几秒的几帧串起来说了什么、发生了什么。想接话就自然地接一句，不用每条都回，也别逐条复述画面")
FILM_INTRO = ("对方共享屏幕和你一起看《{title}》。大约每 {secs} 秒来一条 screen 事件：这段的字幕原文 + 三到五句剧情。"
              "像坐在旁边一起看那样，想接话就接一句，不用每条都回，也别复述剧情")


def clip_text(text: str, limit: int) -> str:
    """超了就在最近的句末截断；句末离得太远就硬截加省略号。"""
    if len(text) <= limit:
        return text
    cut = max(text.rfind(p, 0, limit) for p in "。！？”」")
    return text[:cut + 1] if cut > limit // 2 else text[:limit] + "…"


async def screen_frame(ws, call: Call, http: aiohttp.ClientSession, jpeg: bytes) -> None:
    """屏幕共享：先攒帧（模型在串上一段时来的帧也留着），到点、模型空闲时把这段挑几帧一起交出去。"""
    now = time.time()
    film = call.watch_title
    every, frames = (FILM_STORY_SECS, FILM_STORY_FRAMES) if film else (SCREEN_STORY_SECS, SCREEN_STORY_FRAMES)
    call.screen_buf = [*call.screen_buf[-59:], (now, jpeg)]
    if not call.eyes.enabled or call.eyes.busy or now - call.screen_story_at < every:
        return
    buf, call.screen_buf = call.screen_buf, []
    if len(buf) > frames:                         # 多了就均匀挑，首尾都留
        step = (len(buf) - 1) / (frames - 1)
        buf = [buf[round(i * step)] for i in range(frames)]
    call.screen_story_at = now
    desc = await call.eyes.story(http, [j for _, j in buf], buf[-1][0] - buf[0][0], title=film or None)
    if desc and film:
        desc = clip_text(desc, FILM_MAX_CHARS)
    if desc and call.video and call.video_mode == "screen":
        await send(ws, {"type": "observation", "content": desc})
        await notify_adapter(http, {"type": "screen", "call_session_id": call.id, "text": desc, "frame": EYE_FILE})


def companion_intro(mode: str, title: str = "") -> str:
    if mode == "screen":
        return FILM_INTRO.format(title=title, secs=round(FILM_STORY_SECS)) if title else SCREEN_INTRO.format(secs=round(SCREEN_STORY_SECS))
    if mode != "companion":
        return "对方把摄像头切回实时模式：画面有变化会来 saw 事件"
    return (f"对方开的是陪伴模式：在工作或学习，别主动评论画面。只有离开座位 {COMP_ABSENT_SECS // 60} 分钟、回来了、"
            f"有值得搭话的小动作，或 {COMP_STILL_SECS // 60} 分钟没动静时才会来 companion 事件")


async def companion_frame(ws, call: Call, http: aiohttp.ClientSession, jpeg: bytes) -> None:
    """陪伴模式的状态机：每帧算一次，需要时才问模型；开口只走 nudge()。"""
    c = call.comp
    now = time.time()

    async def nudge(kind: str, text: str) -> None:
        c["last_nudge"] = now
        c["still_since"] = now
        await notify_adapter(http, {"type": "companion", "kind": kind, "call_session_id": call.id, "text": text, "frame": EYE_FILE})

    moved = call.eyes.changed(jpeg, threshold=DIFF_THRESHOLD * COMP_DIFF_MULT)
    since = now - c["last_assess"]
    want = (since >= COMP_ASSESS_MAX
            or (moved and since >= COMP_ASSESS_MIN)
            or (c["present"] is False and since >= COMP_ASSESS_MIN)   # 人不在时盯紧点，好确认离开/回来
            or c["present"] is None)
    if want and call.eyes.enabled and not call.eyes.busy:
        c["last_assess"] = now
        d = await call.eyes.assess(http, jpeg)
        if not d or not call.video or call.video_mode != "companion":
            return
        was = c["present"]
        c["present"] = d["present"]
        if not d["present"]:
            if not c["absent_since"]:
                c["absent_since"] = now
            elif not c["left_reported"] and now - c["absent_since"] >= COMP_ABSENT_SECS:
                c["left_reported"] = True
                mins = int((now - c["absent_since"]) // 60)
                await nudge("left", f"对方离开座位 {mins} 分钟了，画面里没人")
            return
        if was is False and c["left_reported"]:
            c["absent_since"] = 0.0; c["left_reported"] = False
            await nudge("back", f"对方回来了{('，' + d['activity']) if d['activity'] else ''}")
            return
        c["absent_since"] = 0.0; c["left_reported"] = False
        if d["notable"] and now - c["last_nudge"] >= COMP_NUDGE_COOLDOWN:
            await nudge("gesture", f"对方{d['notable']}{('，现在' + d['activity']) if d['activity'] else ''}")
            return
    if c["present"] and now - c["still_since"] >= COMP_STILL_SECS and now - c["last_nudge"] >= COMP_NUDGE_COOLDOWN:
        c["reminders"] += 1
        tip = "喝口水" if c["reminders"] % 2 else "站起来活动一下"
        await nudge("still", f"对方已经 {COMP_STILL_SECS // 60} 分钟没什么动静了，一直在座位上；提醒{tip}")


# 正在进行的通话：call_session_id → Call。断线后留 RESUME_WINDOW 秒等接回
CALLS: dict[str, "Call"] = {}


async def send(ws, message: dict) -> None:
    """连接已经断了（等接回中）就丢掉这条：回复端的话在断线那几秒里说不出去，不该让整轮报错。"""
    if ws is None:
        return
    try:
        await ws.send(json.dumps(message, ensure_ascii=False))
    except Exception:  # noqa: BLE001 —— ConnectionClosed 之类
        pass


async def end_call(call: "Call", http: aiohttp.ClientSession | None, reason: str) -> None:
    """真挂了：挂断键，或者断线后 RESUME_WINDOW 秒没接回。只走一次。"""
    if call.ended:
        return
    call.ended = True
    CALLS.pop(call.id, None)
    if call.end_task and call.end_task is not asyncio.current_task():
        call.end_task.cancel()
    if call.sleep_task:
        call.sleep_task.cancel()
    remove_eye_file()
    try:
        if http is not None and not http.closed:
            await notify_adapter(http, {"type": "call_end", "call_session_id": call.id, "reason": reason})
        else:
            async with aiohttp.ClientSession() as h:
                await notify_adapter(h, {"type": "call_end", "call_session_id": call.id, "reason": reason})
    except Exception:  # noqa: BLE001
        pass


async def end_later(call: "Call") -> None:
    try:
        await asyncio.sleep(RESUME_WINDOW)
    except asyncio.CancelledError:
        return
    if call.ws is None and not call.ended:
        await end_call(call, None, "disconnected")


async def ear_late(http: aiohttp.ClientSession, call: "Call", turn_id: str, task: asyncio.Task) -> None:
    """第二只耳朵回来晚了：只有听出明显情绪 / 身体状态才单独递一条 ear 事件（同一个 turn_id），「平常」不递。"""
    try:
        desc = task.result()
    except BaseException:  # noqa: BLE001
        return
    if not desc or call.ended or not ear.NOTABLE.search(desc):
        return
    await notify_adapter(http, {"type": "ear", "call_session_id": call.id, "turn_id": turn_id, "text": desc, "late": True})


async def set_sleep(call: Call, http: aiohttp.ClientSession, on: bool, by: str) -> None:
    """开 / 关睡觉模式：告诉前端和回复端；开着时后台盯安静，久了递一条 asleep。"""
    if on == call.sleep:
        return
    call.sleep = on
    call.sleep_since = time.time() if on else 0.0
    call.sleep_quiet_since, call.asleep_sent = time.time(), False
    if call.sleep_task:
        call.sleep_task.cancel()
        call.sleep_task = None
    if on:
        call.sleep_task = asyncio.create_task(sleep_watch(call, http))
    await send(call.ws, {"type": "sleep", "on": on, "by": by})
    await notify_adapter(http, {"type": "sleep", "call_session_id": call.id, "on": on, "by": by,
                                "text": sleepmode.INTRO_ON if on else sleepmode.INTRO_OFF.get(by, "睡觉模式关了。")})


async def sleep_watch(call: Call, http: aiohttp.ClientSession) -> None:
    """睡觉模式里连续安静 ASLEEP_SECS 秒，递一条 asleep（这段安静只递一次）；挂不挂回复端自己定，这里不挂。"""
    try:
        while call.sleep and not call.ended:
            await asyncio.sleep(30)
            quiet = time.time() - call.sleep_quiet_since
            if call.sleep and not call.asleep_sent and quiet >= sleepmode.ASLEEP_SECS:
                call.asleep_sent = True
                mins = int(quiet // 60)
                await notify_adapter(http, {"type": "asleep", "call_session_id": call.id, "minutes": mins,
                                            "text": f"睡觉模式里对方已经 {mins} 分钟没出声了，电话还开着。"})
    except asyncio.CancelledError:
        pass


async def answer_turn(ws, call: Call, http: aiohttp.ClientSession, pcm: bytes, supplied_text: str = "") -> None:
    # 发给 call.ws 而不是 ws：这一轮还在想的时候断线接回了，回复要送到新连接上
    if not pcm and not supplied_text:
        await send(call.ws, {"type": "nothing_heard"})
        return
    turn_id = uuid.uuid4().hex
    ear_task = None
    try:
        t0 = time.monotonic()
        # 第二只耳朵和转写同时开始听：电话里不能等转写完了再送，那样回复要多拖一秒多
        if pcm and not supplied_text and ear.should_listen(len(pcm) / (SAMPLE_RATE * 2)):
            ear_task = asyncio.create_task(ear.listen(http, pcm))
        transcript = supplied_text or await transcribe(http, pcm)
        if not transcript:
            if ear_task:
                ear_task.cancel()
            await send(call.ws, {"type": "nothing_heard"})
            return
        await send(call.ws, {"type": "transcript", "call_session_id": call.id, "turn_id": turn_id, "text": transcript})
        turn = {"call_session_id": call.id, "turn_id": turn_id, "transcript": transcript}
        if pcm and EARS:
            loop = asyncio.get_running_loop()
            prosody = await loop.run_in_executor(None, ears.analyze, pcm, transcript)
            turn["prosody"] = prosody                              # 数字 + label 一句话
            turn["prosody_line"] = ears.numbers_line(prosody)      # 数字压成一行，给回复端对照
            await send(call.ws, {"type": "prosody", "turn_id": turn_id, **prosody})
        if ear_task is not None:
            if ear.SKIP and ear.SKIP.search(transcript):
                ear_task.cancel()
            else:
                try:
                    desc = await asyncio.wait_for(asyncio.shield(ear_task), timeout=max(0.2, ear.WAIT - (time.monotonic() - t0)))
                    if desc:
                        turn["ear"] = desc
                except (asyncio.TimeoutError, TimeoutError):
                    # 没赶上：这句先递出去，耳朵回来了再单独补一条（只补听出明显情绪的）
                    ear_task.add_done_callback(lambda task: asyncio.ensure_future(ear_late(http, call, turn_id, task)))
                except Exception:  # noqa: BLE001  没听成就不写，照常递
                    ear_task.cancel()
        if call.video and call.eyes.last_observation:
            turn["observation"] = call.eyes.last_observation      # 最近一次看到的画面，随这轮一起给回复端
        if call.sleep and pcm and not supplied_text:
            # 睡觉模式（sleep.py）：宁可多递，也别吞真话。只记过滤了一轮、为什么，不记说了什么
            energy = (turn.get("prosody") or {}).get("energy")
            why = sleepmode.filter_reason(transcript, energy, turn.get("ear"))
            if why:
                print(f"[{call.id[:8]}] 睡觉模式：过滤一轮（{len(pcm) / (SAMPLE_RATE * 2):.1f} 秒，{why}）", flush=True)
                await send(call.ws, {"type": "nothing_heard", "turn_id": turn_id, "sleep": True})
                return
            if not sleepmode.is_unclear(transcript):
                call.sleep_quiet_since, call.asleep_sent = time.time(), False   # 真开口了，安静重新算
            if sleepmode.wakes_up(transcript, turn.get("ear"), call.sleep_since):
                await set_sleep(call, http, False, "morning")
            else:
                turn["sleep"] = True
                turn["sleep_note"] = sleepmode.NOTE
        reply = await request_reply(http, turn)
        if not reply:
            return
        # 不掐掉：对方连着说了几句，每句各自去问回复端；回来的话排队，按到达顺序一句一句念完。
        # 只有对方开口打断（interrupt）才停——而且只停当时正在念的那句，后面排着的照念。
        async with call.speak_lock:
            heard = call.interrupts
            call.generation += 1
            generation = call.generation
            await send(call.ws, {"type": "reply_text", "generation_id": generation, "turn_id": turn_id, "text": reply})
            audio = await synthesize(http, reply)
            if audio and call.interrupts == heard:
                await send(call.ws, {"type": "audio", "generation_id": generation, "data": base64.b64encode(audio).decode("ascii")})
                await send(call.ws, {"type": "audio_sentence_end", "generation_id": generation})
            await send(call.ws, {"type": "generation_end", "generation_id": generation})
    except Exception as error:  # do not serialize credentials or provider bodies
        await send(call.ws, {"type": "error", "error": str(error)})
    finally:
        await send(call.ws, {"type": "state", "mode": "listening"})


async def session(ws) -> None:
    call = Call()
    explicit = False
    authed = False
    async with aiohttp.ClientSession() as http:
        try:
            async for raw in ws:
                # 没先过 start（验 PAIVOICE_TOKEN）的连接，除 start 以外什么都不收：音频、文字、画面、挂断一律断开，
                # 免得有人不发 start、直接发 {"type":"text"} 就递进回复端的终端
                if isinstance(raw, bytes):
                    if not authed:
                        await ws.close(code=4001, reason="start first")
                        return
                    if call.active:
                        call.audio.extend(raw)
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = event.get("type")
                if kind != "start" and not authed:
                    await ws.close(code=4001, reason="start first")
                    return
                if kind == "start":
                    if TOKEN and not hmac.compare_digest(str(event.get("token") or "").encode(), TOKEN.encode()):
                        await send(ws, {"type": "error", "error": "Unauthorized"})
                        await ws.close(code=4003, reason="unauthorized")
                        return
                    authed = True
                    old = CALLS.get(str(event.get("resume") or ""))
                    if old is not None and not old.ended:
                        # 断线接回：接着同一通，摄像头 / 屏幕共享 / 片名这些状态都在 old 上。
                        # 旧连接还挂着（手机先连上新的、旧的还没断）：新连接接管，旧连接关掉、不算挂断
                        gap = round(time.time() - old.detached_at, 1) if old.ws is None else 0.0
                        prev, old.ws = old.ws, ws
                        if old.end_task:
                            old.end_task.cancel()
                            old.end_task = None
                        old.active, old.audio = False, bytearray()
                        call = old
                        if prev is not None and prev is not ws:
                            try:
                                await prev.close(code=4000, reason="replaced by a new connection")
                            except Exception:  # noqa: BLE001
                                pass
                        await send(ws, {"type": "state", "call_session_id": call.id, "mode": "listening", "resumed": True,
                                        "video": call.video, "video_mode": call.video_mode, "watch_title": call.watch_title,
                                        "sleep": call.sleep})
                        await notify_adapter(http, {"type": "call_resumed", "call_session_id": call.id, "gap_s": gap})
                    else:
                        call.ws = ws
                        CALLS[call.id] = call
                        await send(ws, {"type": "state", "call_session_id": call.id, "mode": "listening"})
                        await notify_adapter(http, {"type": "call_start", "call_session_id": call.id})   # 来电接通：先告诉回复端
                elif kind == "speech_start":
                    call.begin_turn()
                elif kind == "speech_end":
                    pcm = call.end_turn()
                    await send(ws, {"type": "state", "mode": "thinking"})
                    # 不等这轮回完：对方接着说的下一句照样转写、照样递给回复端（以前要等上一轮回完才收下一句）
                    asyncio.create_task(answer_turn(ws, call, http, pcm))
                elif kind == "text":
                    await send(ws, {"type": "state", "mode": "thinking"})
                    asyncio.create_task(answer_turn(ws, call, http, b"", str(event.get("text", ""))))
                elif kind == "sleep":
                    await set_sleep(call, http, bool(event.get("on")), "client")
                elif kind == "interrupt":
                    call.interrupts += 1
                    call.generation += 1
                    await send(ws, {"type": "interrupted"})
                elif kind == "video":
                    on = bool(event.get("on"))
                    source = "screen" if event.get("source") == "screen" else "camera"
                    if on and source == "screen" and call.video_mode != "screen":     # 开屏幕共享：记下摄像头原来的模式
                        call.camera_mode, call.video_mode = call.video_mode, "screen"
                        call.screen_buf, call.screen_story_at = [], 0.0
                    elif not on and call.video_mode == "screen":                     # 关屏幕共享：回到摄像头原来的模式
                        call.video_mode = call.camera_mode
                    if on != call.video or source == "screen":
                        call.video = on
                        call.companion_reset()
                        if not on:
                            remove_eye_file()
                        await send(ws, {"type": "video", "on": on, "source": source, "eyes": call.eyes.enabled, "mode": call.video_mode})
                        await notify_adapter(http, {"type": "camera", "call_session_id": call.id, "on": on, "source": source,
                                                    "mode": call.video_mode, "frame": EYE_FILE if on else None,
                                                    **({"text": companion_intro(call.video_mode, call.watch_title)} if on and call.video_mode in ("companion", "screen") else {})})
                elif kind == "watch":
                    # 一起看电影：{"type":"watch","title":"片名"}；title 空 = 不看了，回到普通屏幕共享
                    title = str(event.get("title") or "").strip()[:60]
                    if title != call.watch_title:
                        call.watch_title = title
                        call.screen_buf, call.screen_story_at = [], 0.0
                        await send(ws, {"type": "watch", "title": title})
                        if call.video and call.video_mode == "screen":
                            await notify_adapter(http, {"type": "camera", "call_session_id": call.id, "on": True, "source": "screen",
                                                        "mode": "screen", "frame": EYE_FILE, "text": companion_intro("screen", title)})
                elif kind == "video_mode":
                    mode = "companion" if event.get("mode") == "companion" else "live"
                    if call.video_mode == "screen":           # 屏幕共享中切的是摄像头模式：记下，关了屏幕共享再用
                        call.camera_mode = mode
                        await send(ws, {"type": "video_mode", "mode": "screen", "camera_mode": mode})
                    elif mode != call.video_mode:
                        call.video_mode = mode
                        call.companion_reset()
                        await send(ws, {"type": "video_mode", "mode": mode})
                        if call.video:
                            await notify_adapter(http, {"type": "camera", "call_session_id": call.id, "on": True, "mode": mode,
                                                        "frame": EYE_FILE, "text": companion_intro(mode)})
                elif kind == "frame":
                    if not call.video:
                        continue
                    try:
                        jpeg = base64.b64decode(event.get("data", ""))
                    except Exception:  # noqa: BLE001
                        continue
                    save_eye_file(jpeg)                                # 原画面永远留最新一帧给回复端自己看
                    if call.video_mode == "screen":
                        await screen_frame(ws, call, http, jpeg)
                    elif call.video_mode == "companion":
                        await companion_frame(ws, call, http, jpeg)
                    elif call.eyes.should_describe(jpeg):
                        desc = await call.eyes.describe(http, jpeg)
                        if desc and call.video:
                            await send(ws, {"type": "observation", "content": desc})
                            await notify_adapter(http, {"type": "saw", "call_session_id": call.id, "text": desc, "frame": EYE_FILE})
                elif kind == "hangup":
                    explicit = True
                    return
        except ConnectionClosed:
            pass                                  # 断线 / 被新连接接管：下面按情况留着等接回或什么都不做
        finally:
            if explicit:
                await end_call(call, http, "hangup")
            elif call.ws is ws and not call.ended and call.id in CALLS:
                # 连接断了、不是挂断键：先留着这一通等接回，并马上告诉回复端（没接回再报 call_end）
                call.ws, call.detached_at, call.active = None, time.time(), False
                call.end_task = asyncio.create_task(end_later(call))
                try:
                    await notify_adapter(http, {"type": "call_dropped", "call_session_id": call.id, "resume_s": RESUME_WINDOW})
                except Exception:  # noqa: BLE001
                    pass
            # call.ws 已经是别的连接：被新连接接管了，什么都不做


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


async def main() -> None:
    # 监听本机以外的地址时必须设 PAIVOICE_TOKEN：不然谁连得上端口，谁就能往回复端的终端里递话
    if HOST not in LOOPBACK and not TOKEN:
        raise SystemExit(f"PAIVOICE_HOST={HOST} 不是本机地址，必须先设 PAIVOICE_TOKEN（至少 32 位随机串）再启动")
    async with serve(session, HOST, PORT, max_size=MAX_MESSAGE_BYTES):
        print(f"PaiVoice listening on ws://{HOST}:{PORT}")
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
