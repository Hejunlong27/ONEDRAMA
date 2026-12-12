# 完整生产闭环（已贯通）

- **日期**：2026-10-18
- **里程碑**：从「参考文本」到「可播放 MP4」的整条链路第一次跑通

---

## 0. 结论

```
参考文本（419 字）
  → 故事引擎（LLM 5 阶段）
  → 2 章 / 5 场景 / 17 个镜头
  → 旁白按镜头分配（6 段有旁白 + 11 段纯画面）
  → IndexTTS-2.5 逐段合成（实测时长，0 失败）
  → 编译绝对时间轴
  → 句级字幕
  → FFmpeg 渲染 + 质量门
  → 成片 60.75s / 1920×1080 / h264+aac
```

**质量门 8 项全过，时长误差 0.009 秒。**
成片：`C:\idx-full\auto_drama_cut01.mp4`

---

## 1. 链路与实测数据

| 阶段 | 实现 | 实测 |
|---|---|---|
| 故事生成 | `story_engine/llm_pipeline.py` | 5 次 LLM 调用 / 7476 tokens / 87.3s |
| 镜头规划 | `story_engine/planner.py` | 17 镜头，覆盖率 23.53%（目标 20%±5%） |
| 旁白分配 | `services/shot_speech.py` | 6 段有旁白 + 11 段纯画面 |
| 语音合成 | `providers/tts/indextts.py` + `scripts/indextts_server.py` | 17 段 / **0 失败** / 46.6s |
| 时间线 | `services/timeline.py` | 60.759s（以实测音频为准） |
| 字幕 | `services/subtitle.py` | 句级 SRT + ASS |
| 渲染 | `render/pipeline.py` | 17 段 → 拼接 → 混流 → 成片 60.75s |
| 质量门 | `services/quality_gate.py` | 8/8 通过，时长误差 0.009s |

情绪按叙事价值分配：高价值镜头 `tense`，中价值 `calm`，其余中性 —— 避免全片情绪疲劳。

---

## 2. ★ IndexTTS 服务化

业务侧（`autodrama` venv）与推理侧（`index-tts` venv，含 torch + CUDA）**依赖隔离**，
所以用 HTTP 包装：

```
POST http://127.0.0.1:9880/tts     → {ok, path, duration, sample_rate}
GET  http://127.0.0.1:9880/health  → {ready, weights, cuda}
```

模型常驻内存（避免每次 60 秒加载），GPU 推理串行化（加锁）。

**好处**：业务侧通过 `IndexTTS25Provider` 调用，与未来的远端 provider 走**同一套接口**。
将来迁到独占 GPU 时，只改 `base_url`，业务代码零改动。

启动：
```bash
cd "C:/idx-aux/index-tts-code" && "C:/idx-tts/.venv/Scripts/python.exe" scripts/indextts_server.py
```

---

## 3. ★★ Windows 中文路径：最终解法

这个问题反复出现三次，现在解决了。

**现象**：
```
RuntimeError: ...kaldi-io.cc:Input:744
[E] Error opening input stream '...\wetext\fsts\traditional_to_simple.fst'
```
文件真实存在，但 C++ 库（kaldifst）打不开。

**根因**：`wetext` → `kaldifst` 是 C++ 实现，**不支持非 ASCII 路径**。
而 venv 装在 `D:\编程\ONEDRAMA\...`，且**Python 会把 junction 解析回真实路径** ——
所以 `mklink /J` 那种"看起来是 ASCII"的方案是假的。

**最终解法（两个 ASCII 副本 + sys.path 前置）**：

| 复制对象 | 目标 | 大小 |
|---|---|---|
| `wetext` 包 | `C:/idx-aux/wetext` | 12 MB |
| `indextts` 代码 | `C:/idx-aux/index-tts-code` | 24 MB |

服务脚本里：
```python
sys.path.insert(0, "C:/idx-aux/index-tts-code")  # indextts 从 ASCII 加载
sys.path.insert(0, "C:/idx-aux")                 # wetext 从 ASCII 加载
```

**关键点**：不需要复制 8 GB 的 venv —— 只有**会被 C++ 库读文件的包**需要 ASCII 副本。
venv 本身留在原地没问题。

> ⚠️ 这条对生产部署是硬约束。**建议上独占 GPU / Linux 后彻底避开这个问题**，
> 别在 Windows 中文路径上继续堆补丁。

---

## 4. 抓到的两个真 bug（都由真链路暴露）

### 4.1 `output_path` 字段漏传（严重）

`IndexTTS25Provider` 构造请求时**没有带 `output_path`**，真实服务直接返回
`HTTP 400: text / spk_audio_prompt / output_path required`。

**为什么之前没发现**：单测用的是自己写的假 HTTP 服务，它不校验字段、直接返回
WAV 字节 —— 于是这个 bug 一路绿着通过了所有单测。

**修法**：补上字段 + 新增回归测试（断言 payload 含服务端要求的全部字段）。

> **教训**：mock 服务的宽容度就是测试的盲区。凡是「本地方 mock、线上有真服务」
> 的接口，至少要有一个**真服务冒烟**。这一条对后续 RunningHub 接入同样适用。

### 4.2 静音镜头被判定为「不是镜头」

首轮跑出 17 镜头只有 11 段，因为 6 个有旁白的镜头全失败了（就是上面那个 bug）。
修好之后 17/17 全部产出。

---

## 5. 测试

```
$ pytest tests
225 passed in 17.36s
```

本轮新增 10 项（旁白分配 10 + TTS 字段回归 2）。

---

## 6. 当前产能基线（可据此估算）

| 环节 | 单次成本 | 备注 |
|---|---|---|
| 故事引擎 | ~7500 tokens / 87s | 一次生成一部短片的剧本骨架 |
| TTS | 46.6s / 17 段 | RTF ≈ 0.9（比实时快） |
| 渲染 | ~60s / 60s 成片 | veryfast preset，可调 |
| **合计** | **约 3.5 分钟出一部 60 秒片子** | 不含分镜图（当前是占位图） |

外推到 60 分钟成片：TTS 约 47 分钟 + 渲染约 60 分钟 + 分镜图（待接入）。

---

## 7. 还没接的部分

| # | 项 | 状态 |
|---|---|---|
| 1 | **真实分镜图**（Qwen-Image） | 当前是渐变色占位图。可走本地 ComfyUI 或 RH 工作流 |
| 2 | LTX-2.3 动态镜头 | 等 RH 工作流 ID |
| 3 | 成本账本接入本链路 | 表结构已就绪，尚未逐段记账 |
| 4 | 章节级预览 / 断点续制 | 已有段落复用能力，尚未接编排 |
| 5 | 音画同步质检（ASR 反查） | 未做 |

---

## 8. 怎么自己跑一遍

```bash
# 1. 起 TTS 服务（首次加载模型约 60s）
cd "C:/idx-aux/index-tts-code" && "C:/idx-tts/.venv/Scripts/python.exe" \
    "D:/编程/ONEDRAMA/scripts/indextts_server.py"

# 2. 生成故事包（消耗 LLM token）
./.venv/Scripts/python.exe -m autodrama.sim.e2e_story

# 3. 跑完整闭环，产出 MP4
./.venv/Scripts/python.exe -m autodrama.sim.e2e_full
```

产出：`C:/idx-full/auto_drama_cut01.mp4` + `production_report.json`
