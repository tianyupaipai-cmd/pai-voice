# 睡觉模式：开着电话睡觉

有人喜欢开着电话睡：听着对方的声音入睡，半夜醒了叫一声，有人在。

问题是，睡着以后呼吸、翻身、梦话、房间里的声音都会被转写成「一句话」。不加区分地递给回复端，它会被刷屏，还可能对着呼吸声说话，把人吵醒。可过滤得太狠，又会吞掉真的话：半夜叫一声名字、小声说「我睡不着」，比任何安静都重要。

所以睡觉模式只有一条原则：**宁可多递，也别吞真话。**

实现在 [`packages/realtime-core/sleep.py`](../packages/realtime-core/sleep.py)，接线在 `server.py` 的 `set_sleep` / `sleep_watch` / `answer_turn`。

## 怎么开

- **网页端**：`call.setSleep(true)` / `call.setSleep(false)`，监听 `call.on('sleep', ({ on, by }) => …)`。
  - `by: 'client'` 是自己点的，`by: 'morning'` 是早上自动关的。
- **协议**：前端发 `{"type":"sleep","on":true}`，核心回 `{"type":"sleep","on":true,"by":"client"}`。
  - 断线接回时，`state` 里带 `sleep`。

## 哪些递、哪些不递

按顺序判断：

1. 听出在哭（第二只耳朵的描述里有「哭 / 抽泣 / 哽咽」）→ **一定递**。
2. 叫了名字（`PAIVOICE_SLEEP_CALL_NAMES`，正则，写你们之间的称呼）→ **一定递**，哪怕只有两个字。
3. 什么字都没有 → 不递。
4. 很轻（响度 < `PAIVOICE_SLEEP_MIN_ENERGY`）又只有一两个字 → 不递。这种多半是呼吸、翻身、背景音。
5. 其余**照递**，但这一轮带上 `sleep: true` 和一句 `sleep_note`（「可能在说梦话，没必要就别回，免得把人吵醒」），让回复端自己判断。

不递的那一轮，前端收到 `nothing_heard`（带 `sleep: true`）。核心日志只记「过滤了一轮、多长、为什么」，**不记说了什么**。

## 睡着了

单字和哼声（嗯、哼、唔……）不算真开口，不会把「安静了多久」重新计时。

连续安静 `PAIVOICE_SLEEP_ASLEEP_SECONDS` 秒，核心给回复端递一条 `asleep` 事件（`minutes` + 一句话）。同一段安静只递一次。

**挂不挂由回复端自己定，核心不挂。** 有的人希望整夜开着，有的人希望睡熟了就轻轻挂掉。

## 早上自动关

在 `PAIVOICE_SLEEP_WAKE_HOURS`（默认 `6-14`）这段时间里，第一句正常的话会自动关掉睡觉模式，并给前端和回复端各发一条 `sleep` 事件（`by: morning`）。正常的话指：去掉标点至少 `PAIVOICE_SLEEP_WAKE_MIN_CHARS` 个字，不是哼声，也不是在哭。

刚开睡觉模式的 `PAIVOICE_SLEEP_WAKE_GRACE_SECONDS` 秒内不自动关。人刚说要睡，睡回笼觉时翻身、嘟囔一句，都不该当成醒了。

## 参数（都请按自己家调）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PAIVOICE_SLEEP_CALL_NAMES` | 空 | 叫名字一定递的正则，例如 `宝宝\|亲爱的\|TA的名字` |
| `PAIVOICE_SLEEP_MIN_ENERGY` | `0.15` | 低于这个响度（0–1，见 `ears.py`）的一两个字不递 |
| `PAIVOICE_SLEEP_ASLEEP_SECONDS` | `1200` | 连续安静多久递一条 `asleep` |
| `PAIVOICE_SLEEP_WAKE_HOURS` | `6-14` | 早上自动关的时间段（本机时区，左闭右开） |
| `PAIVOICE_SLEEP_WAKE_MIN_CHARS` | `3` | 至少几个字才算醒了在说话 |
| `PAIVOICE_SLEEP_WAKE_GRACE_SECONDS` | `1200` | 开睡觉模式后多久内不自动关 |

这些数没有对所有人都正确的一组：麦克风离得多远、房间多安静、睡觉爱不爱嘟囔，都会让它们差很多。先用默认值睡几晚，看核心日志里过滤掉了多少、回复端收到了什么，再一点点调。

## 我们自己家多做的一步

我们家还用声纹挡「不是本人的声音」，比如电视、视频里的人声。这一步依赖各家自己的声纹方案，没有放进公开版。需要的话，在 `answer_turn` 里调用 `sleepmode.filter_reason` 之前加一道：声纹明显不像本人时，就不递。
