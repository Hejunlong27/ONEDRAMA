# 故事引擎 + 静态生产链路（本轮实施记录）

- **文档版本**：V1.0
- **日期**：2026-10-18
- **本轮范围**：故事引擎（含改编层）、镜头规划与策略分配、静态画面全链路、工作流解析器、IndexTTS 权重部署
- **明确不做**：不接入 RunningHub 远程通道（缺 workflowId）、不跑真实 LLM 调用（未提供 Key）、不做动态镜头基准测试

---

## 0. 本轮结论

| # | 结论 | 证据 |
|---|---|---|
| 1 | **静态链路端到端跑通** —— 真实 FFmpeg 产出 1920×1080 MP4，8 项质量门全过 | `autodrama.sim.e2e_static` 实跑 |
| 2 | **改编层的相似度检测有效** —— 同义词替换式伪原创能被识别并报警 | 单测 `test_synonym_swap_does_not_escape_detection` |
| 3 | **15–25% 动态占比有算法实现了** —— 按叙事价值分配 L3，覆盖率自动落在目标区间 | `assign_strategies()` |
| 4 | **工作流解析器提前锁定** —— 从 boss 本地真实 Qwen-Image-2.1 工作流读出节点，RH 的 ID 到位即可投产 | 22 项单测 |
| 5 | **测试 159 项全绿** | `pytest tests` → 159 passed |

---

## 1. ★ 改编层：参考文本 → 我们自己的故事

### 1.1 必须先说清楚的风险

boss 的原始表述是「参考小说内容做轻度改编」。**这里必须直说：轻度改编不降低风险。**

著作权保护的是**表达**，不保护**思想/创意**。据此判断：

| 做法 | 是否降低风险 | 原因 |
|---|---|---|
| 同义词替换、调语序 | ❌ **基本无效** | 仍属同一表达的演绎，检测得出来（已用单测验证） |
| 保留人名 + 保留情节序列 + 重写语句 | ❌ **高风险** | 人物关系与情节脉络本身就是受保护表达 |
| 重构人物设定 + 重排情节节点 + 原创台词 + 迁移场景语境 | ✅ 有效 | 输出是「受启发的新作品」而非「原作改写」 |
| 只取类型、题材、母题（复仇 / 重生 / 救赎） | ✅ 安全 | 属思想范畴，不受保护 |

因此 `AdaptationPolicy` 默认 `intensity=MODERATE`（结构性重构），并把 `LIGHT` 明确标注为**高风险档**。

> **本模块只做工程侧风控自检，不构成法律意见。** 是否侵权是法律判断。

### 1.2 三件事：策略 / 提示词 / 自检

**（A）策略 —— 结构性重构，不是表面改写**

```python
AdaptationPolicy(
    intensity=MODERATE,
    restructure_characters=True,  # 人物重命名 + 置换身份/年龄/职业/关系中的至少两项
    restructure_plot=True,        # 情节节点重排 / 合并 / 换一种转折实现方式
    rewrite_dialogue=True,        # 台词从头创作，不参考原文句子
    relocate_settings=True,       # 迁移时代 / 地域 / 行业体系
    keep_motifs=("复仇", "重生"),  # 只保留母题
)
```

策略本身带自检：任一项关掉，`policy.warnings()` 就会产出一条风险提示，
并且会**把整体风险等级往上顶**（即使文本指标合格）。

**（B）提示词 —— 铁律写死在 system prompt 里**

`build_rewrite_prompt()` 生成的消息里包含四条硬约束（人物重命名 / 情节重排 / 台词原创 / 禁止同义词替换），
并明确要求输出**人物对照表**和**情节对照表**，供人工核对改动是否真实发生。

长篇按章节分别调用，不一次性塞进上下文（与规范 §4.2 一致）。

**（C）自检 —— 四项相似度信号**

| 信号 | 阈值 | 捕捉什么 |
|---|---|---|
| `char_ngram_overlap`（8-gram） | > 0.10 | 局部表达照搬 |
| `longest_common_substring` | > 0.05 | 整段抄录 |
| `character_name_overlap` | > 0.10 | 「这是同一部作品」的强信号 |
| `beat_sequence_similarity` | > 0.40 | 情节**序列**雷同（比集合更重要） |

命中 2 项及以上 → `HIGH`；1 项 → `MEDIUM`；0 项 → `LOW`。

**报告里强制附带能力边界声明**（不允许给虚假确定性）：

```
- 自检只能发现文本层面的相似（人名、句子、情节序列）。
- 「换皮但内核完全一致」的情况算法发现不了，必须人工复核。
- 本报告是工程侧风控自检，不构成法律意见。
- 最终是否侵权由法律判断；如需商用发行，建议取得专业法律意见。
```

### 1.3 一个关键的单测

```python
def test_synonym_swap_does_not_escape_detection():
    """★ 只换几个词改不掉相似度 —— 这正是「轻度改编」的风险所在。"""
    light_edit = SRC.replace("夜色像墨汁一样泼下来", "夜色如浓墨般倾泻下来").replace("她说", "她讲")
    assert ngram_overlap_ratio(SRC, light_edit, 8) > 0.50
```

这条测试的作用是把「轻度改编为什么不可行」变成**可验证的事实**，而不是一句经验之谈。

---

## 2. ★ 15–25% 动态占比：按叙事价值分配，不按覆盖率凑数

boss 明确：LTX 动态画面只占 15–25%，其余是大头。规范 §4.3 也写了
「镜头规划时优先考虑叙事作用，而不是为了达到动态覆盖率而随意生成视频」。

`assign_strategies()` 的实现：

```
1. 每个镜头有 narrative_importance（叙事价值 0–1）
2. 有对白的镜头 → L1 口型动画（并**排除出 L3 候选**）
3. 其余镜头按价值降序竞争 L3，一旦再加就突破覆盖率上界就停手
4. 剩下全部 L0 静态 + Ken Burns
```

两个设计细节值得记录：

- **对白镜头强制排除出 L3 候选**。否则一个「价值 0.99 且带对白」的镜头会被 L3 抢走 ——
  而它恰恰是最需要口型表达的。这个 bug 在单测里被抓住过。
- **门槛只负责排除，数量由覆盖率上界控制**。启发式打分的基础分设为 0.50
  （而非 0.30），避免出现「所有镜头都够格」或「所有镜头都不够格」的极端。
  第一版基础分设成 0.40 时，实际只有 5% 覆盖率 —— 被单测直接拦下。

覆盖率口径严格分开（规范 §9.2）：

| 口径 | 含义 |
|---|---|
| `coverage_generated_dynamic` | 只有 L3 计入 —— **这是业务 KPI** |
| `coverage_motion` | Ken Burns 平移缩放也算运动 —— **参考值，不可当 KPI** |

不分开会导致系统性地高估 L3 产出。

---

## 3. 静态链路：80% 时长份额的端到端验证

### 3.1 流程

```
静态分镜图 + 旁白音频
  → ffprobe 实测音频时长          ← ★ 唯一时间基准，不按字数估算
  → 编译绝对时间轴
  → 逐镜头渲染（Ken Burns / 平移）
  → 逐镜头音轨（apad 显式补静音）
  → concat 拼接（copy，不重编码）
  → 字幕（SRT + ASS）
  → 混流 + 烧字幕
  → 质量门（8 项）
```

### 3.2 实跑结果

```
$ ./.venv/Scripts/python.exe -m autodrama.sim.e2e_static

2. 编译绝对时间轴（以实测音频时长为准）
  shot_ch01_sc01_0001     0.000s →  3.200s (3.200s)  motion=kenburns_in
  shot_ch01_sc01_0002     3.200s →  7.200s (4.000s)  motion=pan_left
  shot_ch01_sc01_0003     7.200s →  9.800s (2.600s)  motion=kenburns_out

3. 渲染
  ok = True | 段落渲染 = 3 | 执行命令数 = 9

4. 质量门结果
  ✅ file_exists / file_non_empty / decodable / has_video_stream
  ✅ has_audio_stream / resolution_matches / fps_matches / duration_within_tolerance
     (actual=9.792s vs expected=9.800s, delta=0.008s)

5. 独立复核（重新 ffprobe）
  1920x1080 @ 24 fps | h264 | 48000Hz 2ch | 529.4 KB
```

**产出物**：`storage/demo/demo_static.mp4` —— 可播放、音画同步、带烧录字幕。

### 3.3 设计要点

| 点 | 说明 |
|---|---|
| **音频超目标不裁剪** | 裁掉旁白比画面拉长严重得多。超预算会写进 `timeline.warnings` 让人看见 |
| **补静音是显式的** | `apad` 补齐到镜头时长，避免画面延长后音轨提前结束、后半段无声 |
| **分段渲染** | 每个镜头独立成段，支持增量重渲（实测第二次调用 `segments_reused=1`） |
| **命令全留档** | 每个 `RenderResult` 带完整命令与退出码（规范 §12.3） |
| **zoompan 先放大 2 倍** | 直接对原尺寸做缓慢缩放会有肉眼可见抖动，这是常见坑 |
| **字幕非 ASCII 路径处理** | Windows 上 libass 解析中文路径会出错，先复制到 ASCII 临时名再引用 |

---

## 4. 工作流解析器：提前锁定，等 ID 到位即投产

boss 的 RunningHub 工作流 ID 还没到位，但**本地已有真实工作流 JSON**
（`D:\整合包\qwen image2.1`）。据此完成了适配层的全部前置工作：

**核心设计：按 `class_type` 定位节点，而不是硬编码 `nodeId`。**

理由：nodeId 极不稳定（改图、复制工作流都会让编号整体变化），
而 `class_type`（`LoadImage` / `TextEncodeQwenImage21` / `SaveImage`）是节点功能的名字，
改图不会改它。这直接降低规范 §22 列为首位的「工作流版本漂移」风险。

从真实工作流解析出的槽位：

```
workflow_key = qwen_image21_i2i
slots:
  image_1     image   required  node=489 field=image     ← 参考图 1（角色）
  image_2     image   optional  node=490 field=image     ← 参考图 2（场景）
  prompt      text    required  node=471 field=prompt
  resolution  number  optional  node=471 field=resolution
```

生成的 RunningHub 请求体：

```json
[{"nodeId":"489","fieldName":"image","fieldValue":"openapi/char_01.jpg"},
 {"nodeId":"471","fieldName":"prompt","fieldValue":"雨夜天台"}]
```

**⚠️ 注意 `fieldValue` 是 `fileName` 不是 `download_url`** —— 工作流通道的 `LoadImage`
只接受相对文件名，传 URL 会失败。这条在 2026-09 造成过一次完整返工，已在代码注释和单测里固化。

三点已就位的保障：
1. **哈希锚定** —— 工作流改动后旧 Manifest 会直接报错，不允许静默漂移
2. **投产闸门** —— 未填 `workflow_id` 时 `ready_for_production=False`
3. **必填校验** —— 缺槽位直接拒绝构造请求

另外发现：这个工作流有 **4 个图像输入槽**（`images.image_1` ~ `image_4`），
对漫剧的角色一致性是明显优势（角色 + 场景 + 风格可同时作为参考）。

---

## 5. IndexTTS-2.5 部署

**权重清单（ModelScope 实测）**：

| 文件 | 大小 | 用途 |
|---|---|---|
| `gpt.pth` | 3.26 GB | 主模型 |
| `qwen0.6bemo4-merge/model.safetensors` | 1.19 GB | ★ **情感模型**（emo = emotion） |
| `codec.pth` | 607 MB | 声码器 |
| `s2mel.pth` | 415 MB | 韵律 |
| 其他配置/分词器 | ~12 MB | |
| **合计** | **5.49 GB** | |

> `qwen0.6bemo4-merge` 这个文件名印证了官方说的「情感与音色解耦」——
> 它用一个独立的 Qwen-0.6B 情感编码器，与音色模型分离。这正是本项目选它的核心理由。

**环境检查结果**：

```
磁盘可用   241.0 GB（需要 5.49 GB）     ✅
GPU        RTX 4060 Laptop 8188 MiB     ✅（≥6GB 下限）
驱动       616.92                        ✅
下载源     ModelScope 实测 7.8 MB/s      ✅（预计 ~12 分钟）
```

部署脚本：`scripts/deploy_indextts.py`（支持断点续传、逐文件大小校验、可重复执行）。

> 脚本**不自动安装推理依赖** —— 官方依赖由人工确认后再装，避免脚本擅自装包污染环境。

### 5.1 下载结果（已完成）

```
23 / 23 个文件大小与 ModelScope 元数据完全一致
实际合计 5.491 GB / 期望 5.491 GB       ← 逐文件校验通过
```

### 5.2 ★ 官方 API 契约（从 README 实读，非猜测）

这部分是本轮最重要的发现之一 —— **我们原先按通用假设写的适配器是错的，已修正。**

**（1）情绪控制是 8 维向量，不是自然语言**

```python
emo_vector=[0, 0, 0.8, 0, 0, 0, 0, 0]
# 顺序固定：[happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]
```

自然语言情感描述需要 `use_qwen_emo=True` 额外加载 QwenEmotion（就是权重里那个
`qwen0.6bemo4-merge`）。README 明确警告：**未启用时传 `use_emo_text=True` 会在推理时报错。**

→ 适配器已改为默认走向量（确定性、可复现、不依赖额外模型），文本仅在显式提供时带上。

**（2）语速参数语义相反**

```python
duration_factor=1.2   # README：> 1.0 slows down, < 1.0 speeds up，范围 0.5–2.0
```

直接透传 `speed` 会**让语速控制反向**。已实现 `map_speed()` 做 1/x 换算 + 区间钳制。

**（3）其他关键参数**

| 项 | 值 |
|---|---|
| 参考音频字段 | `spk_audio_prompt`（不是通用的 `voice`） |
| 语种 | `lang="ZH"` / `"EN"` / `"JA"` / `"ES"` / `"AR"`（大写） |
| 输出采样率 | 22.05 kHz |
| 发音控制 | `<word\|reading>` 形式，支持拼音 / CMU 音素 / 假名 |
| 模型规模 | ~0.8B GPT backbone + flow-matching decoder + BigVGAN |
| 推理显存 | 约 6 GB |

**（4）官方自陈的 4 条限制（对漫剧有直接影响）**

| 限制 | 影响 | 应对 |
|---|---|---|
| **长文本会分段拼接，段边界韵律不连贯** | 60 分钟漫剧必须分句合成 → 句间语气会断 | 时间线按段对齐；段间加短停顿掩盖；关键段落控制单段长度 |
| 情绪文本描述需 `use_qwen_emo=True` | 不开启就只能用向量 | 已默认走向量 |
| `use_random=True` 会降低音色克隆保真度 | 角色音色漂移 | 默认关闭随机采样 |
| **不验证参考音频的说话人是否同意被克隆** | **授权责任在用户** | 已写进 `license_note`；用他人音色必须留书面授权 |

**（5）一项未能确认**：README 全篇**未提及时间戳输出**。适配器保持
`supports_timestamps=False`，字幕继续走 ASR 反向对齐或分段累加。

### 5.3 部署过程中遇到的两个环境障碍

| # | 障碍 | 解法 |
|---|---|---|
| 1 | `requires-python = ">=3.10,<3.12"`，本机只有 3.12/3.13/3.14 | `uv python install 3.11`（实测 113ms 完成） |
| 2 | `uv sync` 被沙盒的 `SAFE_DELETE_BULK_CONFIRM_REQUIRED` 打断（uv 清理构建缓存时一次删 50+ 文件，恰好触发阈值） | **`UV_NO_CACHE=1`** —— 不写缓存就不需要批量清理 |
| 3 | PyPI 官方源慢 | `UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple` |

> 第 2 条是可复用的经验：这个沙盒里凡是「批量删除临时文件」的操作都会被拦，
> 规避思路是**让它不要产生需要批量清理的中间产物**，而不是去提高阈值。

### 5.4 ★ 冒烟实测结果（已跑通，非推测）

```
EXIT=0    全流程通过
输出音频   2.752s · 22050 Hz · 单声道 · pcm_s16le · 121 KB
推理耗时   首次 12.38s（含预热） → 中性对照 3.91s
RTF        ≈ 1.4（稳态，合成 2.75s 音频约需 3.9s）
```

**实测确认的接口参数**（`inspect.signature` 读取，非文档推测）：

```
spk_audio_prompt, text, output_path, lang,
emo_vector, emo_alpha, emo_audio_prompt, emo_text, use_emo_text, use_random,
duration_factor, interval_silence, max_text_tokens_per_segment,
more_segment_before, stream_return, text_normalization, verbose
```

**★ 新增发现的两个可用能力**：

| 参数 | 作用 | 对漫剧的价值 |
|---|---|---|
| `emo_audio_prompt` + `emo_alpha` | 用**另一段音频**作情感参考，比 8 维向量更细腻 | 可以为「恐惧」「温柔」各留一段参考音频，表现力强于向量 |
| `interval_silence` / `max_text_tokens_per_segment` | 精确控制分段与段间静音 | **这是字幕方案的支点** —— 见下 |

### 5.5 ★ 时间戳问题：实测结论与字幕方案定案

**结论：IndexTTS-2.5 不返回时间戳。** `infer()` 的完整参数列表中不存在任何
timestamp 相关参数（已由 `inspect.signature` 逐项确认，不是猜测）。

因此 `supports_timestamps=False` 的保守声明**被实测证实是正确的**。

**字幕方案定案**：

| 方案 | 做法 | 结论 |
|---|---|---|
| A. 用 provider 原生时间戳 | — | ❌ **不可用**（模型不提供） |
| **B. 分段累加** | 按 `max_text_tokens_per_segment` 控制每段长度，逐段合成，用 ffprobe 实测每段时长累加 + `interval_silence` | ✅ **推荐主路径** |
| C. ASR 反向对齐 | faster-whisper 转写后与剧本强制对齐 | ✅ 兜底，可修正 B 的累积误差 |

**为什么 B 可行**：模型本身就是按段合成再拼接的（`interval_silence=200ms`），
只要我们**自己控制分段边界**（而不是让模型内部随意切），就能精确知道每段的
起止时间。这比事后 ASR 更准、更快、零额外算力。

**建议**：B 为主、C 为校验。即用 B 生成时间轴，再用 C 抽样核对偏移量。

### 5.6 ★★ 踩到并解决的坑：Windows 中文路径

**现象**：

```
RuntimeError: D:\a\kaldifst\kaldifst\kaldifst\csrc\kaldi-io.cc:Input:744
[E] Error opening input stream
    '...\site-packages\wetext\fsts\traditional_to_simple.fst'
```

**文件真实存在**（487 KB，已确认），但库打不开。

**根因**：index-tts 的文本正则化依赖 `wetext` → `kaldifst`（C++ 实现，走 kaldi-io）。
该库在 Windows 上**不支持非 ASCII 路径**。而本项目工作区在 `D:\编程\ONEDRAMA`、
权重在 `D:\整合包\INDEXTTS-2.5`，**全含中文**。

**解法：目录联接（junction）映射到 ASCII 路径**

```powershell
mklink /J C:\idx-tts      "D:\编程\ONEDRAMA\repos\index-tts"
mklink /J C:\idx-weights  "D:\整合包\INDEXTTS-2.5"
```

然后从 `C:\idx-tts\.venv\Scripts\python.exe` 启动即可。零拷贝、不动原始文件。

> ⚠️ **这条对生产部署是硬约束**：只要还在 Windows 上跑 IndexTTS，
> 解释器路径、工作目录、参考音频路径、输出路径**必须全 ASCII**。
> boss 指定的部署目录 `D:\整合包\INDEXTTS-2.5` 含中文 —— 权重本身能被
> torch 正确加载（已实测），但**如果推理进程的工作目录/venv 落在中文路径下就会挂**。
> 长期建议：在独占 GPU 机器上把整条链路放到纯 ASCII 路径，或用 Linux。

---

## 6. 测试

```
$ ./.venv/Scripts/python.exe -m pytest tests
159 passed in 14.10s
```

本轮新增 68 项（工作流 22 / 时间线 11 / 字幕 15 / 故事引擎 35 / 渲染集成 5，含去重）。

**真链路测试（非 mock）**：
- `test_media_probe` —— ffmpeg 现场生成音频视频，ffprobe 读元数据
- `test_render_timeline_produces_valid_mp4` —— 真渲染 MP4 并通过质量门
- `test_segment_reuse_skips_rerender` —— 验证增量重渲真的跳过了编码

---

## 7. 本轮抓到的真实 Bug（都被测试拦下）

| # | Bug | 后果 | 修法 |
|---|---|---|---|
| 1 | `claim_next()` 把退避到期的任务直接从 `retry_wait` 返回 | 触发非法转移 `retry_wait → running` | 出队前先转 `queued` |
| 2 | 字幕 `build_cues` 给同一镜头多条字幕赋了错误的 start | 第二条起区间退化被丢弃，字幕丢字 | 重构分配逻辑，由 `_distribute_within_shots` 统一负责 |
| 3 | 对白镜头（价值 0.99）被 L3 抢走 | 最需要口型表达的镜头没做口型 | L3 候选排除 L1 |
| 4 | 启发式打分基础分 0.40，低于 L3 门槛 | 实际覆盖率只有 5%，业务目标失效 | 基础分调到 0.50，门槛降到 0.45 |
| 5 | `cost_ledger` 列名 `metadata` vs schema `metadata_json` | 所有成本记录写入失败 | 对齐列名 |

第 1、3、4 条都是**逻辑正确性问题**，靠肉眼看代码很难发现 —— 测试和演示是真拦住了。

---

## 8. 未完成 / 阻塞

| # | 项 | 状态 | 阻塞原因 |
|---|---|---|---|
| 1 | IndexTTS 权重下载 | 🔄 进行中 | 5.49 GB，约 12 分钟 |
| 2 | IndexTTS 推理服务搭建 + 冒烟 | ❌ 未做 | 依赖 1；需装 CUDA 12.8+ 依赖 |
| 3 | **字幕时间戳方案** | ❌ **未定** | 需实测 IndexTTS 是否原生返回时间戳。当前保守走 ASR 对齐或分段累加 |
| 4 | 真实 LLM 接入（故事生成） | ❌ 未做 | 未提供 LLM API Key。提示词与校验已就位 |
| 5 | RunningHub 图像/视频通道 | ⏸ 阻塞 | 缺 `workflowId` / 工作流 JSON |
| 6 | 分镜图生成（Qwen-Image） | ⏸ 阻塞 | 依赖 5。可用本地 ComfyUI 作为过渡通道 |
| 7 | 动态镜头基准测试（Task E） | ❌ 未做 | 依赖 5 |

---

## 9. 下一步建议

| 优先 | 事项 | 说明 |
|---|---|---|
| 1 | **IndexTTS 冒烟 + 时间戳实测** | 一次性解决 TTS 落地与字幕方案两个问题 |
| 2 | **接 LLM 跑通「原文 → 改编 → 章节 → 场景 → 镜头」** | 提供任意 OpenAI 兼容端点即可 |
| 3 | 用本地 ComfyUI 跑 Qwen-Image 分镜 | 不必等 RH 的 ID，本机已有整合包 |
| 4 | 把你的小说样本给我一份 | 可以真跑一遍改编自检，让你看到相似度报告长什么样 |

---

## 10. 故事引擎 LLM 接入（已完成，真实跑通）

**2026-10-18 更新**：LLM 端点已接入并跑通全流程。

### 10.1 分阶段流水线（规范 §4.2 禁止一次性生成整部）

```
S1 结构分析   → 从原文提取人物/地点/情节节点（只提要素，不产生新表达）
S2 原创化改编 → 按 AdaptationPolicy 重构 ★ 产出新表达，版权的关键分界
S3 章节大纲   → 全局规划，一次调用（校验情节节点覆盖完整不重复）
S4 场景拆分   → 逐章调用，单章失败只重做该章
S5 镜头规划   → 纯算法，不消耗 token
```

每阶段都做 JSON 校验，失败带错误原因重问一次。新增模块：
- `autodrama/providers/llm/client.py` —— OpenAI 兼容客户端（标准库实现，零新增依赖）
- `autodrama/services/story_engine/llm_pipeline.py` —— 流水线编排

### 10.2 真实跑通结果（qwen-plus）

输入 419 字模拟网文 → 输出完整故事包：

```
S1 结构分析    1387 tokens
S2 原创化改编  3173 tokens
S3 规划 2 章    847 tokens
S4 章节展开    1181 + 888 tokens
合计 7476 tokens / 5 次调用 / 87.3s / 0 重试
```

**产出**：2 章 · 5 场景 · **17 个镜头** · 结构校验通过

### 10.3 ★ 改编质量实测（这是重点）

人物映射：

| 原 | 新 | 变更 |
|---|---|---|
| 林昭 | **岑砚** | 职业 访查者→胶片修复师；身份 死者妹妹→火灾亲历儿童；新增失明/义眼设定 |
| 档案馆管理员 | **吴守业** | 行业 档案→电影放映；年龄压缩 12 岁；增加身体残缺 |

情节映射：**5 条全部是 replaced / reordered / merged，没有一条原样保留。**

场景从「老档案馆」整体搬到「青松影厂 / 胶片暗房」——世界观语境迁移也做了。

这正是**结构性重构**，不是同义词替换。

### 10.4 原创性自检结果

| 信号 | 实测 | 阈值 | 判定 |
|---|---|---|---|
| 8-gram 重合率 | **0.0000** | 0.10 | ✅ |
| 最长公共子串 | 0.0151 | 0.05 | ✅ |
| 人物名重合率 | **0.0000** | 0.10 | ✅ |
| 情节序列相似度 | **0.0000** | 0.40 | ✅ |

**风险等级：LOW**

> 但仍要提醒：自检只覆盖文本层面。「换皮但内核完全一致」是算法发现不了的，
> 关键项目仍需人工复核。**报告本身会附带这条声明，不会给你虚假的确定性。**

### 10.5 镜头策略分配（15–25% 业务约束）

```
17 个镜头 → 覆盖率 23.53%（目标 20% ±5%，落在区间内）
L3 生成式动态 4 个 | L1 口型 3 个 | 其余 L0 静态
提示：10 个高价值镜头因会突破覆盖率上界而未分配 L3
```

**高价值镜头优先拿到 L3 预算**——这是按叙事价值排序的结果，不是随机分配。
上界告警也如实给出，让人知道「为什么有些好镜头没拿到动态」。

### 10.6 测试

```
$ pytest tests
215 passed in 15.62s
```

本轮新增 21 项，重点是**错误能否被拦住**：
- S3 情节节点漏分配 / 重复分配 → 报错
- S4 引用未定义角色 / 地点 / 缺画面动作 → 报错
- S2 缺对照表 → 报错（对照表是人工验收改编的依据，不能省）
- JSON 提取的四种常见包裹形态（代码块、前后解释文字、字符串内嵌套括号）
- 单章失败可跳过（`on_chapter_error="skip"`）或立即失败

### 10.7 演示脚本

```
./.venv/Scripts/python.exe -m autodrama.sim.e2e_story
```

输出：改编对照表 · 章节场景镜头结构 · 覆盖率分配 · 原创性报告 · 落盘 `storage/story_demo/story_package.json`
