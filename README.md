# ONEDRAMA · AI 解说漫工作台

把一本小说做成一条竖屏解说漫：**分析 → 解说稿 → 拆句 → 分镜 → 出图 → 出视频 → 配音 → 拼接烧字幕**。

一个本地 FastAPI 服务 + 单页可视化界面，双击 `ONEDRAMA.exe` 即用。

---

## 能力分工（这是实测出来的，不是猜的）

| 环节 | 谁来做 | 为什么是它 |
|---|---|---|
| 分析小说 / 解说稿 / 分镜 | 任意 OpenAI 兼容 LLM | 你自带 API key |
| 分镜出图 | Qwen-Image 2.1（ComfyUI） | 本地、可多机并行 |
| 视频片段 | MiniMax H3（ComfyUI） | 首帧图生视频，结构化提示词 |
| **音色设计** | **Qwen3-TTS VoiceDesign** | 唯一能「按文字描述凭空造音色」 |
| **配音量产** | **IndexTTS 2.5** | 克隆 + 情绪控制，RTF 1.06 |
| 拼接 / 字幕 | FFmpeg | 字幕按**逐句实测时间戳**烧录 |

单句实测（RTX 4060 Laptop 8GB，同一句 30 字）：

| | IndexTTS 2.5 | Qwen3-TTS 1.7B |
|---|---|---|
| 单句耗时 | **5.44 s** | 30.20 s |
| RTF | **1.06** | 2.49 |
| 能否凭空造音色 | 否 | **是** |
| 显存 | 8GB 卡分块跑 | 4.18 GB |

结论：**Qwen3-TTS 只负责造音色（一条音色生成一次），量产全交给 IndexTTS。**
混着用会把一集 60 句的配音时间从 5 分钟拉到 30 分钟。

---

## 快速开始

```bash
# 1. 依赖
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt

# 2. 配置模型区 / 工作区（唯一需要改的文件）
notepad config/zones.toml

# 3. 启动
.venv/Scripts/python.exe launcher.py
# 浏览器自动打开 http://127.0.0.1:8765
```

局域网多机访问（另一台机器开界面）：

```bash
python launcher.py --host 0.0.0.0 --port 8765
```

打包成 exe：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1
# 产物：dist/ONEDRAMA/ONEDRAMA.exe（双击即用，配置与产物落在 exe 同级目录）
```

---

## 模型区 / 工作区分离（跨机器的关键）

两个根，**三级优先级**：环境变量 > `config/zones.toml` > 项目内默认。

```
模型区（只读，可共享 / 可指向别处现有权重）
  ONEDRAMA_MODELS   →  几十 GB 权重，多台机器可以指同一个网络路径

工作区（可写，本机）
  ONEDRAMA_WORK     →  work/projects/<项目>/ 下的全部产物
```

`zones.toml` 里每条模型可以写**相对路径**（跟着模型区根走，换机器只改根）
或**绝对路径**（权重已经躺在整合包 / ComfyUI 实例里，不用搬）。

自检一条命令：

```bash
python -m autodrama.core.zones
```

```
模型区: D:\ai-models  (只读)
工作区: D:\onedrama-work
  [OK ] indextts_25    D:\整合包\INDEXTTS-2.5
  [缺失] qwen_image_21 D:\ai-models\qwen-image-2.1
```

> **硬约束**：`ascii_path_required = true` 的条目必须放纯英文路径。
> `wetext` 底层的 `kaldifst` 是 C++ 实现，中文路径下报
> 「Error opening input stream」，而 Python 层完全看不出异常。

---

## 多镜像并行

`config/machines.yaml` 登记任意多台 ComfyUI：

```yaml
instances:
  - id: local-4060
    name: 本机 RTX 4060
    endpoint: http://127.0.0.1:8188
    capabilities: [image, video]
    max_concurrent: 1        # 8GB 卡，图像视频共用必须为 1
    priority: 10

  - id: xgpu-4090d
    name: 仙宫云 4090D
    endpoint: http://127.0.0.1:18188   # SSH 转发后的地址
    capabilities: [video]
    max_concurrent: 2
    priority: 50
    auth_mode: bearer
    token_env: XGPU_TOKEN             # token 从环境变量读，不落盘
```

调度规则：

1. 只选 `enabled` 且声明了对应能力的实例
2. 按「在跑 + 排队」深度升序；深度相同再看 `priority`（大者优先）
3. 连续失败 3 次进入 120s 熔断冷却，期间不再派活
4. 单台失败自动换下一台，全部失败才报错（错误信息列出每台的失败原因）

---

## 阶段与产物

| 阶段 | 产物 | 说明 |
|---|---|---|
| `ingest` | `source/text.md` | 原文，≥200 字 |
| `analyze` | `story/story.json` | 故事 bible + 每个镜头的 narration/emotion |
| `script` | `script/lines.json` | 解说稿（按镜头展平，可直接改） |
| `segment` | `script/segments.json` | 逐句拆段 = 配音单元 = 字幕单位 |
| `images` | `images/<shot>.png` | 已有文件自动复用 |
| `videos` | `videos/<shot>.mp4` | H3 图生视频 |
| `voices` | `work/voices/` | 音色库（设计或导入） |
| `tts` | `audio/*.wav` + `audio/timeline.json` | **句级实测时间戳在这里产生** |
| `render` | `render/final.mp4` | 拼接 + 烧字幕 + 质量门 |

每个阶段独立可重跑，下游产物存在即复用。状态只在 `project.json` 一份，原子写。

### 字幕为什么能对齐

默认的镜头级字幕会把「一个镜头里的三句话」均分成三份，必然对不齐。
本项目改成：**逐句合成 → ffprobe 实测每句时长 → 累加得到绝对起止 → 直接写 ASS**。

实测输出（demo 项目）：

```
Dialogue: 0,0:00:00.00,0:00:03.40,Hook  ...雨夜，老城区第七人民医院的招牌只剩半边亮着。
Dialogue: 0,0:00:03.52,0:00:06.32,Fast  ...她数着脚步，第七步，灯重新亮起。
```

第二句起点 3.52s = 第一句实测 3.4s + 0.12s 间隔，不是估算。

---

## 音色设计服务（独立进程）

Qwen3-TTS 的推理代码是 transformers 4.57 时代写的，而 ComfyUI 主环境是 5.x，
两者**不能共处一个进程**：

```
transformers 4.57.3  要求 huggingface-hub < 1.0
diffusers 0.41      要求 huggingface-hub >= 1.32   ← ComfyUI 核心依赖
```

所以音色设计跑在单独解释器里，用 `sys.path` 前置一个隔离目录：

```bash
# 一次性准备隔离环境（只装三个包，不动主环境）
pip install --target .isolated/tts457 --no-deps \
    transformers==4.57.3 tokenizers==0.22.2 huggingface_hub==0.36.2

# 启动（端口 9890）
set QWEN_TTS_ISOLATED=.isolated/tts457
set QWEN_TTS_MODEL=D:\...\Qwen3-TTS-12Hz-1.7B-VoiceDesign
set QWEN_TTS_CODE=D:\...\custom_nodes\Comfyui-HAIGC-QwenTTS
python tools/qwen3tts_server.py
```

界面里「设计新音色」→ 填描述 → 生成并入库，一次约 60s（首次含加载）。
产出的 wav 直接进音色库，IndexTTS 量产时当参考音频用。

---

## H3 工作流怎么接

ComfyUI 只有前端能导出 API 格式。两种给法：

**A. 界面导出（推荐）**
ComfyUI 打开工作流 → 菜单「导出 (API)」→ 存为 `workflows/video/minimax_h3.api.json`

**B. 脚本转换（顺手生成参数映射草稿）**

```bash
python scripts/ui2api.py "minimax h3 文生视频.json" --name minimax_h3
```

产出两个文件：

- `workflows/video/minimax_h3.api.json` —— 可直接 POST /prompt
- `workflows/video/minimax_h3.mapping.json` —— 语义键 → `node_id.field`，**每条都带 `_reason` 说明猜的依据，猜错的自己改**

mapping 示例：

```json
{
  "prompt":  { "node_id": "2",  "field": "integrated_multimodal_description" },
  "seed":    { "node_id": "11", "field": "noise_seed" },
  "duration":{ "node_id": "10", "field": "value" },
  "output_nodes": ["7"],
  "required_models": ["minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors"]
}
```

> H3 的提示词是**三段式结构**（画面 / 环境声 / 配乐），不是普通 prompt。
> 分镜阶段产出的 `video_prompt` 要按这个结构组织，否则声音轨会空。

---

## 目录结构

```
autodrama/
  core/          zones（分区）· instances（多镜像）· config · db · jobs · states
  providers/     llm · image（comfyui/dreamina）· video（comfy_video）· tts（indextts/qwen3tts）
  services/      production（阶段编排）· voice_library · story_engine · timeline · subtitle · render 相关
  render/        ffmpeg 封装 · 像素标准化 · 流水线
  api/           FastAPI 应用
web/index.html   单页界面（无构建链）
tools/           qwen3tts_server.py（音色设计独立服务）
scripts/         ui2api · build_exe · 各历史实验脚本
config/          zones.toml · machines.yaml
tests/           327 项
```

---

## 已知边界（不粉饰）

- `analyze` 阶段依赖你自带的 LLM API，本仓库不含任何内置模型
- `images` / `videos` 需要你本地或远程的 ComfyUI 实例 + 对应工作流
- `tts` 需要 IndexTTS 推理服务（`scripts/indextts_server.py`，端口 9880）
- 音色设计需要单独启 `tools/qwen3tts_server.py`（端口 9890）
- 三处服务都不在时，界面会明确报「未就绪 + 启动命令」，不会假装成功

---

## 许可

- 本项目代码：MIT
- Qwen3-TTS 权重：Apache-2.0
- IndexTTS 2.5 权重：bilibili Model Use License（月活 > 1 亿或年营收 > 10 亿元需单独书面授权）
- Qwen-Image / MiniMax H3 权重许可请以官方仓库为准
