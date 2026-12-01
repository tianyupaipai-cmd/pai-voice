# 耳朵：不只听字，还听语气

文字模型听不见声音。同一句「我没事」，笑着说、哭着说、累得说不动，转写出来一模一样。
PaiVoice 的核心在每一句话转写之后，再给回复端几样「怎么说的」：

| 哪只耳朵 | 给什么 | 在哪算 | 开关 |
| --- | --- | --- | --- |
| **转写**（本地优先） | 字 | 本机 Qwen3-ASR → 云端兜底 | `PAIVOICE_ASR_CHAIN` |
| **耳蜗**（韵律数字） | 音高 / 走向 / 响度 / 语速 / 停顿 / 气声度，外加一句话标签 | 本机，纯 numpy，一句几十到两百毫秒 | `PAIVOICE_EARS`，默认开 |
| **第二只耳朵** | 一句十几个字的描述：「带着笑，有点鼻音」 | 云端多模态模型（默认 qwen3.8-omni-flash） | `PAIVOICE_EAR=1`，默认关 |

回复端（tmux 适配器）收到的一轮大概是这样：

```text
[PaiVoice call turn: 9cdb75e7…]
今天好累啊，我想早点睡觉。你陪我说说话吧。
Ear: 语速缓慢有气无力，声音发闷透着疲惫感。
Tone: 声音很大，说得很快，中间停了好几次 (音高 235Hz 平 · 响度 0.77 · 6.14 字/秒 · 停 2 次 · 4.95s · HNR 13.7 · CPPS 12.0)
```

文件适配器则把 `prosody`、`prosody_line`、`ear` 原样写进那一行 JSON。

## 一、转写：本地优先，云端兜底

```dotenv
PAIVOICE_ASR_CHAIN=local,qwen,groq       # 按顺序，前一家没听到 / 出错就交给下一家
PAIVOICE_ASR_HOTWORDS=人名,专有名词         # 逗号或顿号隔开
PAIVOICE_ASR_LOCAL_URL=http://127.0.0.1:8793/transcribe
PAIVOICE_DASHSCOPE_API_KEY=…              # qwen（百炼 qwen3-asr-flash）
PAIVOICE_ASR_API_KEY=…                    # groq
```

本地那一家是 [`packages/asr-local`](../packages/asr-local/server.py)：Qwen3-ASR-1.7B 8bit（MLX，Apple 芯片），一句一两百毫秒，比云端快一倍，断网也能转。
别的平台照它的接口（`POST /transcribe {pcm_b64, context} → {text}`）换成任何本地模型都行。

本地模型实测的两个毛病，核心已经拦了（拦下就交给下一家，这句不丢）：

1. 没声音、只有喘 / 咳 / 嗯的短段，它会把热词表原样吐出来 → 输出里热词占六成以上就当没听到；
2. 很安静的段里吐出一两个热词编成的句子 → 段的有声响度低于 -40 dBFS 且输出含热词，不信它。

## 二、耳蜗：韵律数字

| 字段 | 意思 | 怎么读 |
| --- | --- | --- |
| `pitch` | 有声帧基频中位数（Hz） | 和这个人平时比：高了常是兴奋、撒娇、紧张；低了常是累、低落 |
| `pitch_trend` | 前后半段对比：`rising` / `falling` / `flat` | 尾音上扬像问句、撒娇；往下沉像累、确定、不高兴 |
| `energy` | 响度 0–1（-40..-10 dBFS） | 很轻可能是小声说、躺着、旁边有人 |
| `pace` | 字 / 秒 | 普通话日常 3–5；快了急、兴奋；慢了累、犹豫 |
| `pauses` | ≥300ms 的停顿次数 | 停得多：在想、犹豫、哽住 |
| `hnr` | 谐噪比（dB） | 低 = 气声多：撒娇、犯困、悄悄话、哭过 |
| `cpp` | 平滑倒谱峰值突出度（dB） | 气声的第二票，更抗环境噪声 |
| `label` | 上面翻成的一句话 | 直接塞进提示词 |

`hnr` / `cpp` 要装 `praat-parselmouth`，没装就不出这两项，其余照常。
**阈值没有对所有人都对的一组**：音高「偏高」、语速「快」、气声「重」都因人而异，按自己家的真实通话调（`ears.py` 里 `analyze()` 末尾那几行）。

## 三、第二只耳朵（可选，云端）

数字准但干，这一只给人话。录音只在内存里送这一次，不落盘。

```dotenv
PAIVOICE_EAR=1
PAIVOICE_EAR_MODEL=qwen3.8-omni-flash     # 任何支持 input_audio 的 chat/completions 都行
PAIVOICE_EAR_WAIT=1.6                     # 电话里最多等几秒（从转写开始算）
PAIVOICE_EAR_MIN_SECONDS=1.5              # 太短的一句不送
PAIVOICE_EAR_SKIP_REGEX=                  # 转写匹配到就不送（不想让云端听到的话题）
```

- **不拖回复**：和转写同时开始听，最多等 `PAIVOICE_EAR_WAIT` 秒。赶上了随这一轮给；没赶上，这一轮先递，耳朵回来后补一条 `ear` 事件（同一个 `turn_id`）。
- **晚到的只补要紧的**：只有听出哭、笑、急、委屈、叹气、发颤这类明显情绪 / 身体状态才补（`PAIVOICE_EAR_NOTABLE_REGEX`），「平常」不补，免得每句跟一条吃上下文。
- **提示词磨过几轮**：「听不出明显情绪就写平常」「哭和喘分不清就直说，别默认往哽咽上靠」「十五到二十个字，背景没动静就不提」——都是实际通话里被描述带偏后加的。`PAIVOICE_EAR_PROMPT` 可整段换。
- 费用参考：qwen3.8-omni-flash 一句几秒的语音约几百个 token。

## 隐私

- 韵律全在本机；第二只耳朵和云端转写会把这一句的音频送给你配置的服务商，按各家条款处理。
- 日志只记哪一家、耗时、错误类别，不记转写原文和音频。
