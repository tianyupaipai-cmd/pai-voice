# VoiceAdapter v1（草案）

每个适配器只处理“把一次已转录的话交给回复端，并把回复安全地交回 PaiVoice”。它不拥有麦克风，不保存原始语音，也不决定页面视觉。

```ts
interface VoiceAdapter {
  onTurn(turn: {
    callSessionId: string;
    turnId: string;
    transcript: string;
    prosody?: Record<string, unknown>;
    observation?: string;        // 开着摄像头时：最近一次看到的画面描述
    prosody?: {                  // 耳朵（docs/EARS.md）：这句话是怎么说的，本机算
      pitch: number; pitch_trend: "rising" | "falling" | "flat"; energy: number;
      pace: number; pauses: number; duration: number; hnr?: number; cpp?: number; label: string;
    };
    prosody_line?: string;       // 上面的数字压成一行
    ear?: string;                // 第二只耳朵的一句话描述（开了且赶上了才有）
  }): AsyncIterable<{ type: 'text' | 'done' | 'error'; text?: string }>;
  cancel(turnId: string): Promise<void>;
  status(): Promise<{ ready: boolean; detail?: string }>;
}
```

## 视频（可选，和语音并行）

前端可以在通话中随时开关摄像头，不断线：

| 方向 | 消息 | 说明 |
| --- | --- | --- |
| 前端 → 核心 | `{"type":"start","resume":"<call_session_id>"}` | 断线接回：带上之前的编号，核心在 `PAIVOICE_RESUME_SECONDS` 秒内认得出就接着同一通（回 `state` 带 `resumed: true`） |
| 前端 → 核心 | `{"type":"video","on":true|false}` | 开/关摄像头 |
| 前端 → 核心 | `{"type":"frame","data":"<base64 jpeg>","ts":…}` | 实时模式每 5 秒一帧、陪伴模式每 20 秒一帧，480 宽 |
| 前端 → 核心 | `{"type":"video_mode","mode":"live"|"companion"}` | 切实时 / 陪伴模式，不用重开摄像头 |
| 前端 → 核心 | `{"type":"video","on":true,"source":"screen"}` | 开 / 关屏幕共享（`source` 不写就是摄像头） |
| 前端 → 核心 | `{"type":"watch","title":"片名"}` | 一起看电影：告诉核心在看哪部片；`title` 空字符串 = 回到普通屏幕共享 |
| 核心 → 前端 | `{"type":"video","on":…,"eyes":…,"mode":…}` | 回执；`eyes` 表示服务端配了视觉模型 |
| 核心 → 前端 | `{"type":"video_mode","mode":…}` | 切模式回执 |
| 核心 → 前端 | `{"type":"observation","content":"…"}` | 视觉模型的描述（前端可以选择不显示） |
| 核心 → 适配器 | `POST /event {"type":"camera","on":…,"mode":…,"frame":…}` / `{"type":"saw","text":…,"frame":…}` | 可选；适配器没实现 `/event` 就忽略 |
| 核心 → 适配器 | `POST /event {"type":"companion","kind":"left"|"back"|"gesture"|"still","text":…,"frame":…}` | 陪伴模式唯一的开口通道，每条都是"想说就一句" |
| 核心 → 适配器 | `POST /event {"type":"screen","text":…,"frame":…}` | 屏幕共享：每几秒一条，把这几帧串成的一段（字幕原文 + 剧情 / 游戏界面变化） |
| 核心 → 适配器 | `POST /event {"type":"call_resumed","gap_s":…}` | 断线后接回了同一通（`gap_s` 断了几秒；0 = 手机先连上新的、旧连接被接管） |
| 核心 → 适配器 | `POST /event {"type":"call_end","reason":"hangup"|"disconnected"}` | 这一通真结束了：按了挂断，或断线后没接回来 |
| 核心 → 适配器 | `onTurn` 的 `turn` 多一个 `observation?: string` | 最近一次看到的画面，随这轮一起给 |

原画面：核心把最新一帧写到 `PAIVOICE_EYE_FILE`（默认 `/tmp/paivoice-eye-latest.jpg`），回复端想亲眼看就读它；关摄像头或挂断时删掉。视觉模型走一条可配置的链（任何 OpenAI 兼容多模态接口），单家 `PAIVOICE_VISION_TIMEOUT`、整轮 `PAIVOICE_VISION_TOTAL_TIMEOUT` 超时就丢这一帧。

### 陪伴模式

对方工作或学习时把摄像头切到 `companion`：前端抽帧降到 20 秒一次；核心不再逐帧描述、不发 `saw`、不发 `observation`，而是维护一个小状态机（在不在 / 在做什么），视觉模型只回一行 JSON `{present, activity, notable}`（`PAIVOICE_VISION_COMPANION_PROMPT` 可换）。只有四种情况给适配器 `companion` 事件：

- `left`：离开座位 `PAIVOICE_COMPANION_ABSENT_SECONDS`（默认 120）秒。
- `back`：回来了。
- `gesture`：值得搭话的小动作（伸懒腰、趴桌、揉眼、发呆、玩手机……）。和 left/back 共用 `PAIVOICE_COMPANION_NUDGE_SECONDS`（默认 120）秒冷却。
- `still`：`PAIVOICE_COMPANION_STILL_SECONDS`（默认 1800）秒没动静，text 里轮流写"提醒喝口水 / 站起来活动一下"。

模型最少 `PAIVOICE_COMPANION_ASSESS_MIN_SECONDS`（60）秒问一次，没动静也每 `PAIVOICE_COMPANION_ASSESS_MAX_SECONDS`（300）秒保底问一次；像素差门槛是实时模式的 `PAIVOICE_COMPANION_DIFF_MULT`（2）倍。适配器的回复端拿到 `companion` 事件后想说一句就说，不想说也行。

## 断线接回

手机切网络、锁屏时连接常会断一下。核心不把它当挂断：

- 连接断了先留着这一通 `PAIVOICE_RESUME_SECONDS` 秒（默认 60）。网页端会自动隔几秒重连、带上 `call_session_id`，接回来就是同一通：编号、摄像头 / 屏幕共享 / 片名这些状态都还在。
- 手机常常是先连上新的、旧连接过一会儿才断：新连接带着编号来时旧的还挂着，就让新连接接管，旧连接以 4000 关掉，不算挂断。
- 这一轮回复端还在想的时候断了线：回复会送到接回后的新连接上；断开那几秒里说出的话会丢，不会让整轮报错。
- 只有按了挂断，或超时没接回，才给适配器一条 `call_end`。
- 网页端重连中 `mode` 是 `reconnecting`，有 `reconnecting` / `resumed` 事件；超时没接回才 `closed`。

## 屏幕共享（网页端）

电脑浏览器里通话时可以把屏幕（某个窗口或整个屏幕）共享给回复端，一起看剧、打游戏、看网页。画面替代摄像头走同一条抽帧管线，麦克风照旧：

- 前端约 2 秒看一眼屏幕，抽 1280 宽（字幕和游戏里的字要看得清），用 64×36 灰度缩略图和上一帧比，**画面或字幕变了才发**，每 60 秒至少发一帧保底。
- 核心把这些帧攒着，每 `PAIVOICE_SCREEN_STORY_SECONDS`（10）秒把这段均匀挑最多 `PAIVOICE_SCREEN_STORY_FRAMES`（5）帧，**按顺序一起**交给视觉模型（`PAIVOICE_VISION_STORY_PROMPT`）：是剧就先原样摘出字幕、再一两句串起剧情；是游戏或网页就说界面和这几秒的变化。单看一帧时字幕常常只有半句、剧情接不上，几帧一起看就连贯了。模型不支持一次多张图或失败时，退回只看最后一帧（`PAIVOICE_VISION_SCREEN_PROMPT`）。
- 结果以 `screen` 事件给适配器、`observation` 给前端。回复端想接话就接一句，不用每条都回。
- 开屏幕共享时会记下摄像头原来的模式（实时 / 陪伴），停止共享（包括点浏览器自己的"停止共享"）后回到它。
- iPhone / iPad 的 Safari 没有屏幕共享接口，`VoiceCall.canShareScreen()` 会返回 false，按钮可以直接藏起来。

网页端：`call.enableScreen()` 开屏幕共享（必须在用户点按里调），`call.disableVideo()` 停止。

### 一起看电影

屏幕共享时调 `call.setWatchTitle('片名')`（传空字符串取消）。核心会：

- 改成一分钟一段（`PAIVOICE_FILM_STORY_SECONDS`，默认 60），每段均匀挑 8 帧（`PAIVOICE_FILM_STORY_FRAMES`）；
- 告诉模型片名、明说是影视剧（不然它常把电影截图认成游戏过场），先摘字幕原文，再用三到五句讲清谁在做什么、为什么、关系和情绪怎么变；
- 每段最多 `PAIVOICE_FILM_MAX_CHARS` 字（默认 400），超了在句末截断，省回复端的上下文；
- 开屏幕共享前后都可以设，设了会再给适配器一条带片名说明的 camera 事件。

片子的原声这一版不听：网页端屏幕共享只传画面。片子自带字幕（含烧在画面里的硬字幕）就够跟上剧情。

网页端：`call.enableVideo(facing)` / `call.disableVideo()` / `call.flipCamera()` / `call.setVideoMode('live'|'companion')`，`on.video(el)` 拿到预览用的 `<video>`（把这个元素本身挂进页面，同一路流不要再开第二个元素，iOS 会让第二个黑屏）。麦克风在挂断、连接断开、接通失败三条路上都会真正释放；静音是真停音轨（iOS 的指示灯只认这个）。

## 耳朵（可选）

每句话除了字，核心还会给一份「怎么说的」，细节见 [EARS.md](EARS.md)：

| 方向 | 消息 | 说明 |
| --- | --- | --- |
| 核心 → 前端 | `{"type":"prosody","turn_id":…,"pitch":…,"label":…}` | 紧跟在 `transcript` 后面；前端可以不显示 |
| 核心 → 适配器 | `turn.prosody` / `turn.prosody_line` / `turn.ear` | 随这一轮一起给 |
| 核心 → 适配器 | `POST /event {"type":"ear","turn_id":…,"text":…,"late":true}` | 第二只耳朵没赶上这轮、且听出了明显情绪时补一条 |

## 适配器约束

- `onTurn` 必须可串行排队，避免把两句电话话语同时注入同一终端。
- `cancel` 只停止当前播音或当前轮次；不得删除用户的终端历史。
- 只在真实通话处于 active 状态时接收轮次。
- API Key、终端地址和个人上下文只放在部署环境变量中。
- 终端适配器应使用项目内明确允许的命令，避免扩大自动执行权限。

## 实现优先级

1. `claude-tmux`：用户拥有的 tmux 进程。
2. `codex-tmux`：同样保留审批/权限模式。
3. `openai-realtime`：音频可直接在 API 会话中流转，适合全双工。
4. `generic-terminal`：JSONL、HTTP 回调或 stdin/stdout。
5. `local-model`：Ollama 或自托管推理服务。
