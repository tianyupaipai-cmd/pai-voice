# PaiVoice

**一个可自托管、可替换模型的实时语音通话底座。**

<p align="center">
  <img src="docs/images/poster-01-overview.jpg" width="49%" alt="语音通话更快更像人：优化思路" />
  <img src="docs/images/poster-02-benchmark.jpg" width="49%" alt="真实通话实测" />
</p>

PaiVoice 让 PaiHome/PWA 成为统一的通话界面：负责收音、实时字幕、播放、打断和通话状态；模型、终端和语音服务都通过 Adapter 接入，而不是绑定某一个官方客户端。

> 这不是“把某个官方客户端嵌进网页”。PaiVoice 是自己的前端和实时通话层；Claude、Codex、GPT、终端或本地模型只是可替换的回复端。

## 能接什么

| 层 | 可选实现 |
| --- | --- |
| 前端 | PaiHome、PWA、任意自制 Web 前端 |
| 语音识别（ASR） | 本地优先：本机 Qwen3-ASR（或任何本地模型）→ 云端千问 qwen3-asr-flash / Groq Whisper 兜底 |
| 耳朵（语气） | 本机韵律数字（音高、走向、响度、语速、停顿、气声度）、可选「第二只耳朵」（云端多模态模型一句话描述语气） |
| 推理 / 对话 | Claude CLI/tmux、Codex CLI/tmux、OpenAI API、Ollama、任意 JSONL/HTTP 终端 |
| 语音合成（TTS） | 云端 TTS 或本地 TTS |
| 通信 | WebSocket；可扩展 WebRTC / SIP |

## 架构

```text
PaiHome / PWA
  └─ PaiVoice Core
      ├─ 麦克风与回声处理
      ├─ 实时字幕与状态
      ├─ 语音播放 / 温和打断
      └─ Call Event Protocol
          └─ Voice Adapter
              ├─ claude-tmux
              ├─ codex-tmux
              ├─ openai-realtime
              ├─ generic-terminal
              └─ local-model
```

## GPT / OpenAI 的原生使用建议

如果目标是最低延迟、最自然的双工语音，优先使用 OpenAI Realtime API 作为 `openai-realtime` Adapter：它可通过 WebRTC、WebSocket 或 SIP 处理实时音频输入和输出。PaiVoice 仍负责自己的 UI、通话状态、记忆/工具桥接以及隐私策略。

不要尝试依赖或控制 ChatGPT、Claude 等官方消费级客户端的内部语音界面；这类客户端并不是可稳定桥接的公开接口。应使用 API，或使用用户自己掌控的 CLI/tmux 进程作为 Adapter。

## 调参是产品的一部分

PaiVoice 不存在对所有人都正确的一组数值。以下都必须依据真实通话反复磨合：

- **延迟阈值**：ASR 分段、句子多久开始播报、网络抖动缓冲。
- **转录策略**：静音多长算一句结束、错字纠正、是否把语气信息送给模型。
- **打断策略**：用户轻声附和时不应掐断对方；明确说话时才停止当前播音。
- **回复节奏**：终端模型输出较慢时，需要短确认、流式分句或等待提示。
- **声音个性**：音色、速度、停顿和情绪不应由默认值替代磨合。

建议把这些参数做成每个“人—窗口—设备”可独立保存的配置，而不是全局硬编码。

## 三种通话方式

| 方式 | 适合 | 怎么看画面 |
| --- | --- | --- |
| **语音通话** | 日常打电话 | 不看画面，只听和说；断线 60 秒内自动接回同一通（手机切网络、锁屏不掉线） |
| **视频通话 · 实时** | 边聊边给对方看东西 | 摄像头约 5 秒一帧，画面明显变化时描述一次 |
| **视频通话 · 陪伴** | 工作、学习时挂着 | 20 秒一帧，不逐帧评论；只在离开座位、回来了、有值得搭话的小动作、太久没动静时提醒回复端 |
| **网页端屏幕共享** | 一起看剧、打游戏、看网页 | 约 2 秒看一眼屏幕、变了才发；每 10 秒把几帧串成一段（字幕原文 + 剧情） |
| **一起看电影** | 屏幕共享时告诉它片名 | 一分钟一段、挑 8 帧，模型知道在看哪部片：摘字幕原文 + 三到五句剧情，每段 400 字以内 |

语音一直在，画面是叠加的：通话中随时开关摄像头、前后翻转、在实时和陪伴之间切换、改成共享屏幕，都不用挂断，麦克风不断。

视觉部分沿一条可配置的视觉模型链（任何 OpenAI 兼容的多模态接口，每家单次超时、整轮超时，超了就丢帧）；描述随下一轮一起交给回复端，最新一帧永远留在 `PAIVOICE_EYE_FILE`，回复端想亲眼看就读它。前端可以选择不显示描述。

- **陪伴模式**：离开座位 2 分钟、回来了、有值得搭话的小动作、30 分钟没动静时，给回复端一条 `companion` 事件，每条都是「想说就一句」；时间都可配。
- **屏幕共享**：只有电脑浏览器能用（iPhone / iPad 的 Safari 没有屏幕共享接口）。单看一帧时字幕常常只有半句，所以核心把这几秒的几帧按顺序一起交给模型，先摘字幕原文、再串剧情；游戏和网页就说界面和变化。

细节见 [docs/VOICE-ADAPTER.md](docs/VOICE-ADAPTER.md)。

## 耳朵：不只听字，还听语气

同一句「我没事」，笑着说、哭着说、累得说不动，转写出来一模一样。每句话转写之后，核心再给回复端几样「怎么说的」：

- **韵律数字**（本机，默认开）：音高、尾音走向、响度、语速、停顿、气声度（HNR / CPPS），外加一句话标签，如「带一点气声，说得很慢，尾音往下沉」；
- **第二只耳朵**（云端，可选）：多模态模型听一遍，说一句十几个字的「听起来怎么样」——「带着笑，有点鼻音」。和转写同时开始听，电话里最多等 1.6 秒，没赶上就晚一点单独补，且只补听出明显情绪的。

转写也是本地优先：本机 Qwen3-ASR 一句一两百毫秒，没听到或出错再交给云端。细节和调法见 [docs/EARS.md](docs/EARS.md)。

## 开源边界与隐私

仓库只应包含通用代码、协议、示例配置和模拟数据。**绝不提交** API Key、`.env`、真实通话音频、转录、记忆库、日记、私人提示词、语音 ID 或真实服务器地址。

各 Adapter 的代码可以公开；第三方模型服务、账号权限、模型费用和其各自条款不随本仓库授予。

部署前请先阅读 [密钥与语音隐私](docs/SECRETS.md)：真实 Key 只留在服务器的部署环境中，浏览器和 PWA 永远不持有长期供应商密钥。

## 开始方式（计划）

1. 定义稳定的 `VoiceAdapter` 接口：`onTurn`、`cancel`、`status`。
2. 迁入并整理 `claude-tmux` Adapter。
3. 增加同规格 `codex-tmux` Adapter。
4. 实现 `openai-realtime` Adapter，作为原生全双工选项。
5. 用模拟模型和假音频完成本地开发示例。

## 现已包含的主体代码

- [`packages/web-client/voice-call.js`](packages/web-client/voice-call.js)：无依赖浏览器通话客户端；PCM 捕获、VAD、回声抑制、流式音频队列、温和打断与实时状态事件。
- [`packages/realtime-core/server.py`](packages/realtime-core/server.py)：可运行的 WebSocket 通话核心；供应商可替换的 ASR、Adapter 与 TTS 管线。
- [`packages/realtime-core/asr.py`](packages/realtime-core/asr.py)：转写链（本地优先、云端兜底），带本地模型「吐热词表」的拦截。
- [`packages/realtime-core/ears.py`](packages/realtime-core/ears.py) / [`ear.py`](packages/realtime-core/ear.py)：耳朵——韵律数字（本机）、第二只耳朵（云端多模态）。
- [`packages/realtime-core/sleep.py`](packages/realtime-core/sleep.py)：睡觉模式——开着电话睡觉时只递可能是真话的（叫名字、在哭一定递），久不出声递 `asleep`，早上第一句完整的话自动关。见 [docs/SLEEP.md](docs/SLEEP.md)。
- [`packages/asr-local`](packages/asr-local)：本机转写小服务（Qwen3-ASR，MLX / Apple 芯片），也是任何本地模型要照着实现的接口。
- [`packages/adapters/tmux`](packages/adapters/tmux)：把已转录的话安全粘贴给用户自己掌控的 tmux 窗口，并等待其 hook 回传回复的适配器。
- [`packages/adapters/file`](packages/adapters/file)：不碰终端，把每句话和每个通话事件追加到一个收件文件，由 Agent 自己盯着（Monitor / `tail -F`）回复的适配器。

## 两种接法：递进终端 / 文件 + Monitor

| 接法 | 前提 | 好处 | 要注意 |
| --- | --- | --- | --- |
| **递进终端**（`adapters/tmux`） | 你有一个后端能往 Agent 所在的终端里打字（这里用 tmux 粘贴 + 回车） | 不用 Agent 自己盯任何东西，不会「监视到期」；Agent 正在忙时，新的一句会在它下一次调工具时冒出来，被插话也看得到 | 需要能操作那个终端；Agent 长时间思考、中间不调工具时，要等它这一轮说完才送到 |
| **文件 + Monitor**（`adapters/file`） | 只要 Agent 能在后台盯一个文件（例如 Claude Code 的 Monitor 跑 `tail -F`） | 不需要往终端打字的权限，最容易接 | 监视是 Agent 自己开的，有的工具会让后台监视过一阵子自动到期，忘了重开这通就没人听了 |

两种接法的回复方式一样：`pai-voice-reply --turn-id … --text …`。通话事件（接通 `call_start`、断线 `call_dropped`、接回 `call_resumed`、挂断 `call_end`、摄像头、屏幕描述……）两种接法都会一条不少地交给 Agent：递进终端时每个事件贴一行，文件接法时写进同一个收件文件。

对方连着说几句时：每句都会转写并各自递给回复端，不用等上一句回完；回来的话排队一句一句念完，后到的不会顶掉先到的。只有对方开口打断，才停下当时正在念的那一句。

开着电话睡觉：[睡觉模式](docs/SLEEP.md)。原则是宁可多递、别吞真话：呼吸声和很轻的一两个字不递，叫名字、在哭的一定递，其余标上「可能在说梦话」交给回复端判断。核心不替你挂电话，久不出声只递一条 `asleep`。

降低延迟的做法见 [docs/LATENCY.md](docs/LATENCY.md)（只写思路，不附实现）。
语音合成怎么切句、情绪标签怎么带、按什么顺序合成才又快又省，见 [docs/TTS.md](docs/TTS.md)（同样只写建议）。

最小本地启动：先安装 `packages/realtime-core/requirements.txt`，配置自己的服务器环境变量，再运行 `python packages/realtime-core/server.py`。默认 `mock` 模式不调用任何云服务；接入 Groq、ElevenLabs 或 OpenAI 前，请阅读 [密钥与语音隐私](docs/SECRETS.md)。

终端整合提供完整可运行代码与最小接入说明：[Claude CLI / tmux](docs/CLAUDE-TMUX.md) · [Codex CLI / tmux](docs/CODEX-TMUX.md)。

## 许可

本项目采用 [PolyForm Noncommercial 1.0.0](LICENSE)（非商业许可）。

- **可以**：个人自用、学习、研究，在此基础上修改；非营利的分享请保留本许可和版权声明。
- **不可以**：商用——包括收费转卖、打包进付费产品或教程、做成付费服务。
- 想商用，请先联系作者取得授权（见下方「联系」）。

自 2026-11-18 起的版本适用本许可；此前已发布的版本仍按当时的 GNU AGPL-3.0。第三方模型服务、账号权限、密钥和个人数据不包含在本许可内。

## 联系

商业合作及付费咨询请联系：tianyupaipai@gmail.com
