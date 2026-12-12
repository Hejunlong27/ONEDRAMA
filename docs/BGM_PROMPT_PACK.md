# BGM 生成提示词包

> 给 AI 音乐生成工具用的即用型提示词。目标：**垫底不抢戏**的解说漫剧配乐。
> 复制即用，不必改。

---

## 0. 先看这三条（决定成不成）

| # | 铁律 | 为什么 |
|---|---|---|
| 1 | **必须纯器乐**（instrumental / no vocals） | 有唱词会和旁白打架，直接废掉 |
| 2 | **旋律要弱、织体要厚** | BGM 是背景。旋律一抢戏，观众就去听曲不听解说 |
| 3 | **不要明显的高潮段** | 我们的情绪起伏由**镜头节奏**控制，BGM 负责铺底。BGM 自己起高潮会和外层节奏冲突 |

**时长**：Suno 默认 2–4 分钟，够用。一部 60 秒片子只用其中 30–50 秒，
所以**生成短一点、结构简单一点反而好剪**。

**调性**：全片尽量用同一调（推荐 **D 小调 / A 小调**），段落之间拼起来不打架。

---

## 1. 六个情绪档位

按解说漫剧的实际场景分。每个档位给 **Suno 标签版**（style 字段）和
**描述版**（一句话 prompt），中文工具用描述版即可。

### ① 悬念铺底 — Mystery Bed

**用在哪**：开场、探索、信息揭示前、翻阅档案
**BPM**：60–72　**配器**：低频持续音、稀疏钢琴单音、轻微磁带噪

```
Suno style（英文，直接粘）:
dark ambient, cinematic underscore, sparse felt piano, low drone,
sub-bass rumble, tape hiss texture, no melody, instrumental, no vocals, 64 bpm

描述版:
A minimal cinematic underscore for a mystery scene. Sustained low drone in D minor,
sparse felt piano notes with long silences, faint tape hiss. No melody line,
no percussion, steady and unremarkable — meant to sit quietly under narration.
64 BPM, instrumental, no vocals.

中文版:
极简电影配乐，悬疑场景铺底。D 小调低频持续音，稀疏钢琴单音，大量留白，
轻微磁带底噪。无旋律主线、无鼓点，平稳不抢眼，作为旁白底衬。
64 BPM，纯器乐无人声。
```

### ② 压迫逼近 — Tension Build

**用在哪**：倒计时、危险逼近、真相接近、脚步接近
**BPM**：80–96　**配器**：脉冲低音、心跳式底鼓、弦乐颤音

```
Suno style（英文）:
dark cinematic tension, pulsing sub bass, heartbeat kick, tremolo strings,
rising unease, no melody, instrumental, no vocals, 88 bpm

描述版:
Building cinematic tension for a countdown scene. Pulsing single-note sub bass,
slow heartbeat-like kick, sustained tremolo strings that swell gradually.
Sense of approaching danger without any melodic theme.
88 BPM, instrumental, no vocals.

中文版:
电影感紧张推进，用于倒计时/危险逼近。单音脉冲低音，心跳式底鼓，
渐强的弦乐颤音，压迫感逐步累积。无旋律主题。
88 BPM，纯器乐无人声。
```

### ③ 爆点冲击 — Impact Hit

**用在哪**：真相揭晓、反转、关键道具特写
**BPM**：不设节奏　**配器**：低频冲击、反向镲、大混响

```
Suno style（英文）:
cinematic impact hit, braams, low sub drop, reverse cymbal swell,
large hall reverb, no rhythm, instrumental, no vocals

描述版:
A single dramatic impact hit for a reveal moment. Deep low braam,
sub bass drop, reverse cymbal swell leading in, massive hall reverb tail.
No rhythm, no melody — just one decisive sonic event.
Instrumental, no vocals.

中文版:
单次电影冲击音效式配乐，用于真相揭示。低沉 braam 铜管冲击，
超低频下坠，反向镲渐入，大空间混响余韵。无节奏、无旋律，
只要一次决定性的重击。
纯器乐无人声。
```

### ④ 情感留白 — Emotional Pad

**用在哪**：回忆、悲伤、独白、人物内心
**BPM**：无节拍　**配器**：弦乐长音、钢琴、淡淡木管

```
Suno style（英文）:
emotional cinematic pad, sustained strings, soft piano, warm air,
melancholic, no percussion, instrumental, no vocals

描述版:
A warm, melancholic sustained pad for an emotional memory scene.
Sustained string ensemble, very soft piano chords, airy reverb.
No percussion, no strong melody — a bed of feeling.
Instrumental, no vocals.

中文版:
抒情电影氛围垫底，用于回忆/独白。弦乐长音铺底，轻柔钢琴和弦，
空旷温暖的空间感。无打击乐、无明显旋律，只提供情绪底色。
纯器乐无人声。
```

### ⑤ 冷峻推进 — Cold Drive

**用在哪**：调查、对峙、推进剧情、行走
**BPM**：100–112　**配器**：稳定的合成器琶音、克制鼓组

```
Suno style（英文）:
cold cinematic drive, steady synth arpeggio, restrained percussion,
minimal, modern thriller underscore, instrumental, no vocals, 104 bpm

描述版:
A restrained modern-thriller underscore with forward motion.
Steady low synth arpeggio, tight minimal percussion, cold pads.
Forward-moving but emotionally flat — good for procedural or investigative scenes.
104 BPM, instrumental, no vocals.

中文版:
冷峻推进型现代悬疑配乐。稳定的低音合成器琶音，克制的极简鼓组，
冷色调铺垫。有推进力但情绪不张扬，适合调查、对峙、行走段落。
104 BPM，纯器乐无人声。
```

### ⑥ 高燃爆发 — Epic Surge（爽文必备）

**用在哪**：打脸、逆袭、爆发、翻盘
**BPM**：140–152　**配器**：弦乐齐奏、大鼓、上升音

```
Suno style（英文）:
epic trailer buildup, rising string ostinato, big drums, braams,
heroic payoff, instrumental, no vocals, 146 bpm

描述版:
An epic trailer-style surge for a turning-point moment. Rising string ostinato,
big cinematic drums, brass braams, clear build to a powerful payoff.
This is the one place where melody is allowed. 146 BPM, instrumental, no vocals.

中文版:
史诗预告片式爆发音乐，用于打脸/逆袭/翻盘。上行弦乐固定音型，
大编制电影鼓，铜管 braam，明确推向高潮点。
**这是唯一允许有旋律的档位。** 146 BPM，纯器乐无人声。
```

### ⑦ 片尾钩子 — Cliffhanger

**用在哪**：每集最后 3–5 秒、留悬念
**BPM**：无节拍　**配器**：单音悬停、不解决的和弦

```
Suno style（英文）:
cliffhanger ending, unresolved suspended chord, single sustained tone,
eerie ambience, no resolution, instrumental, no vocals

描述版:
An unresolved ending cue. A single suspended tone that never resolves,
faint eerie ambience, abrupt stop possible at the end.
Deliberately leaves the listener hanging.
Instrumental, no vocals.

中文版:
悬念收尾配乐。单音悬停、不解决的和弦，诡异环境音，
刻意不给终止感。可在结尾处戛然而止。
纯器乐无人声。
```

---

## 2. 本剧专用（年代悬疑 · 胶片暗房）

《胶片暗房的十七秒》的道具与场景：**暗房、安全灯、显影液、16mm 胶片、
齿孔、倒计时沙漏、父辈的胶片遗产**。

生成时把这些具体意象写进去，音乐的"质感"会更贴：

```
Suno style（英文）:
dark cinematic mystery, 1980s analog film studio atmosphere,
synthesized tape loops, mechanical clock ticking, low drone,
dusty vintage texture, felt piano, instrumental, no vocals, 68 bpm

描述版:
A dark mystery underscore evoking an 1980s film archive basement.
Analog tape loop textures, faint mechanical ticking, low sustained drone,
dusty felt piano. Red safelight atmosphere — enclosed, tense, patient.
68 BPM, instrumental, no vocals.

中文版:
暗色悬疑配乐，营造 1980 年代电影资料库地下室的氛围。
模拟磁带循环质感，轻微机械滴答声，低沉持续音，蒙尘的钢琴单音。
红光暗房般的密闭感，压抑、克制、缓慢。
68 BPM，纯器乐无人声。
```

**建议按这个顺序生成 4 条**，覆盖单集结构：

| 位置 | 用哪个档位 | 时长目标 |
|---|---|---|
| 开场 0–10 s | ① 悬念铺底（本剧专用版） | 30 s+ |
| 中段推进 | ⑤ 冷峻推进 或 ② 压迫逼近 | 40 s+ |
| 爆点 | ③ 爆点冲击 | 10 s 就够 |
| 片尾 3–5 s | ⑦ 片尾钩子 | 15 s |

---

## 3. 拿到 BGM 之后的接入规范

生成完把文件丢给我，我接进链路。接入时的参数：

| 项 | 值 | 说明 |
|---|---|---|
| BGM 音量 | **−19 到 −21 dB**（相对人声） | 人声必须始终清晰压过 BGM |
| 段落音量 | 旁白密集处再压 2–3 dB | 有台词时 BGM 让路 |
| 淡入淡出 | 进 1.5 s / 出 2.0 s | 硬切进音乐会突兀 |
| 响度总控 | 成品统一到 **−14 LUFS** | 平台标准；这一步已经在链路里 |
| 拼接点 | 选**无旋律段**衔接 | 两首曲子的旋律段接一起会打架，所以第 0 节说"旋律要弱" |

**文件要求**：wav 或 320kbps mp3，44.1/48 kHz 都行，命名带上档位
（如 `mystery_bed.wav`、`tension_build.wav`），我按名字自动归类。

---

## 4. 一句话总结

> **要的是"空气"，不是"歌曲"。** 拿不肯定哪条合适，就用 ① 悬念铺底 ——
> 它最通用，80% 的解说漫剧场景都能用。
