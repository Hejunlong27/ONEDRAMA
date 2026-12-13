# 仙宫云（4090D 24G / 56G RAM / Linux）部署手册

> 目标机器的形态：**单机、单卡、分集慢慢跑**。
> 这份文档只写「从空机器到能出片」需要做的动作，以及 Windows → Linux 会踩到的差异。

## 0. 先读这一段：能期待什么，别期待什么

| 项 | Windows 4060 Laptop（8G / 15G RAM） | 4090D（24G / 56G RAM） |
|---|---|---|
| 单镜固定开销 | **约 80 s**（权重 19.4 GB 在 15 GB 内存里放不下，只能从 NVMe 流式读） | 预期大幅下降 `[待实测]`：56 GB 内存足以让权重常驻，剩下的只是 host→VRAM 传输 |
| 1088p 每秒成片耗时 | 120 s（实测） | 更快 `[待实测]`，不要按显卡型号猜倍数 |
| 120 分钟全片 480p | 107 h | 会明显低于这个数 `[待实测]` |
| 显存 | 6.9 GB 峰值（8 GB 卡已很勉强） | 24 GB 有余量，可把 `TELA_VRAM_BUDGET` 调到 22gb |

**为什么「固定开销会下降」是有依据的**：本机日志里出现过
`weight_spill reason=tight_host_ram` —— 卡的不是显存，是**主机内存**。
19.4 GB 权重在 15.2 GB 内存的机器上只能常驻 15/50 个块，其余靠 NVMe 读。
56 GB 内存可以把权重整体驻留，这是那 80 s 的主要来源。

**但提升多少必须实测**，测量方法见第 7 节。不要用「4090 是 4060 的几倍」推算产能，
这种推算在历史上错过一次（本次之前把「降到 4 步能提速」当结论，实测反了）。

---

## 1. 目录布局

模型区与工作区**必须分开**（`autodrama/core/zones.py` 的设计前提：模型只读、产物可写）。

```
/opt/onedrama              代码（git clone 或解压）
/opt/tela                  tela 二进制 + presets（含我们自己写的 preset）
/data/tela/models          tela 权重（diffusion_models/ text_encoders/ vae/ loras/）
/data/tela/cache           tela 的编译缓存 / spill（**必须在数据盘**）
/data/onedrama/work        工作区（项目产物，持续增长）
/data/onedrama/output      成片根目录（IndexTTS 那条链路用）
/data/models/indextts-2.5  IndexTTS 权重
/opt/onedrama/aux          TTS 辅助组件（wetext / index-tts 代码 / 参考音频）
```

一条硬约束：**`/data/models/indextts-2.5` 与 `/opt/onedrama/aux` 必须是纯 ASCII 路径**。
`wetext` 底层的 `kaldifst` 是 C++ 实现，不认非 ASCII 路径，中文目录下会报
`Error opening input stream`，而 Python 进程本身毫无异常 —— 这个错误极难定位。

```bash
sudo mkdir -p /opt/onedrama /opt/tela /data/tela/{models,cache} \
              /data/onedrama/{work,output} /data/models
sudo chown -R "$USER":"$USER" /opt/onedrama /opt/tela /data/tela /data/onedrama /data/models
```

---

## 2. 系统依赖

```bash
# Python 3.11+、ffmpeg、中文字体、fontconfig
sudo apt-get update
sudo apt-get install -y python3.11 python3.11-venv python3.11-dev \
                        ffmpeg fontconfig fonts-noto-cjk git curl unzip
```

`fonts-noto-cjk` **不是可选项**。ASS 字幕里写的是字体族名，libass 找不到就回退到
不含汉字的字体，成片字幕会整片变成方框。程序会自己探测可用字体
（`services/subtitle.py: default_font()`，优先 `Noto Sans CJK SC`），
但字体得先装上。

想指定字体就设 `ONEDRAMA_FONT="Noto Sans CJK SC"`（必须与 `fc-list : family` 输出一致）。

---

## 3. 装代码与依赖

```bash
cd /opt/onedrama
git clone https://github.com/Hejunlong27/ONEDRAMA.git .
python3.11 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt
```

依赖清单见 `requirements.txt`（工作台只依赖 FastAPI / pydantic / httpx / pytest；
出图与配音的依赖都在它们自己的环境里，不进这份 requirements）。

---

## 4. 装 tela

```bash
cd /tmp
# 版本以 Releases 页面为准；本机实测可用版本是 v0.5.20，cu128 与驱动 621.14 匹配
curl -LO https://github.com/sfumato-ai/tela/releases/download/v0.5.20/tela-linux-x86_64-cu128.tar.gz
tar -xzf tela-linux-x86_64-cu128.tar.gz -C /opt/tela
chmod +x /opt/tela/bin/tela
/opt/tela/bin/tela --version
```

> 二进制包名与资产名以 Releases 页面为准，本文写的是 `linux-x86_64-cu128`
> `[待核实: 首次部署时用 curl -sI 确认 200]`。

### 4.1 必须自己写的 preset

`/opt/tela/presets/onedrama.txt` —— **`spark=on` 只能写在这里**，v0.5.20 的
`render` 子命令没有 `--spark` 开关，用 CLI 传会退回 dense 注意力：

```
checkpoint=minimax_h3_fl2va_pruned_int8_convrot.safetensors
lora=minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors:1.0:fold
knots=1.0,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0.0
spark=on
```

`knots` 这 9 个值是 8 步蒸馏配套的 sigma 阶梯，不要换成 `--steps` 让 tela 自己生成。

---

## 5. 模型清单

放在 `/data/tela/models/`，目录结构必须能被 tela 的模型发现找到。

| 文件 | 大小 | 来源 | 必需 |
|---|---|---|---|
| `diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 20.97 GB | `Comfy-Org/MiniMax-H3` | ✅ |
| `text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors` | 14.73 GB | `sfumato-ai/MiniMax-H3-INT4` | ✅ **不要用 nvfp4** |
| `vae/minimax_h3_video_vae_int8_convrot.safetensors` | 2.81 GB | `Comfy-Org/MiniMax-H3` | ✅ |
| `vae/minimax_h3_audio_vae_fp32.safetensors` | 0.61 GB | `Comfy-Org/MiniMax-H3` | ✅ |
| `loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors` | 1.96 GB | `Comfy-Org/MiniMax-H3` | ✅ |

两条会踩的坑：

1. **text encoder 不能用 nvfp4**。`nvfp4`/`nvfp4a8` 在 tela 里硬性要求 `sm_120`/`sm_121`
   （Blackwell）。4090D 是 `sm_89`，只能走 W4A8（int4）。ComfyUI 能用 nvfp4 是因为
   它加载后会反量化，tela 是原生 CUDA kernel 直读量化格式，没有反量化回路。
2. **LoRA 文件名没有 `768p`**。官方文档写的是
   `..._8step_v1.0_768p_comfyui_bf16`，仓库里实际是 `..._8step_v1.0_comfyui_bf16`，
   照文档下载会 404。

下载用 hf-mirror（国内直连 huggingface 会超时）：

```bash
export HF_ENDPOINT=https://hf-mirror.com
# 例：text encoder
curl -L --retry 5 -C - -o /data/tela/models/text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors \
  https://hf-mirror.com/sfumato-ai/MiniMax-H3-INT4/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors
```

USB 移动硬盘拷权重比重复下载快得多，也可以直接用。

### 5.1 IndexTTS 权重（配音）

`/data/models/indextts-2.5` 需含：`config.yaml`、`gpt.pth`、`s2mel.pth`、`codec.pth`、
`feat1.pt`、`feat2.pt`、`qwen0.6bemo4-merge/`、`hf_cache/`（合计约 11 GB）。
推理代码放 `/opt/onedrama/aux/index-tts-code`，并提供 `/opt/onedrama/aux/ref4.wav` 作为默认旁白音色。

---

## 6. 环境变量

写进 `/opt/onedrama/.env`（systemd 里用 `EnvironmentFile` 载入），或用 `export`。

```bash
# ---- 分区（模型只读 / 工作可写）
ONEDRAMA_MODELS=/data/onedrama/models
ONEDRAMA_WORK=/data/onedrama/work

# ---- tela
TELA_HOME=/opt/tela
TELA_MODELS=/data/tela/models
TELA_CACHE=/data/tela/cache
TELA_PRESET=onedrama
TELA_VRAM_BUDGET=22gb          # 24 GB 卡留 2 GB 给 CUDA context
# TELA_EXE=/opt/tela/bin/tela  # 一般不用设，按平台自动取 bin/tela

# ---- 字幕字体（留空则自动探测；探测结果必须与 fc-list 一致）
# ONEDRAMA_FONT="Noto Sans CJK SC"

# ---- TTS
IDX_AUX=/opt/onedrama/aux
IDX_WEIGHTS=/data/models/indextts-2.5
IDX_OUTPUT=/data/onedrama/output
IDX_TTS_URL=http://127.0.0.1:9880

# ---- LLM（analyze / 对白归属 必需）
LLM_API_KEY=sk-...
LLM_BASE_URL=https://maas.qianwenaiapi.com/compatible-mode/v1
LLM_MODEL=qwen-plus
```

---

## 7. 部署自检（开跑前必做）

```bash
cd /opt/onedrama
./.venv/bin/python scripts/preflight.py --work /data/onedrama/work
```

它检查 12 项：Python 版本、代码可 import、ffmpeg/ffprobe、**中文字体**、
GPU 与显存、主机内存、tela 二进制/preset/权重、工作区可写、磁盘余量、LLM 凭据、端口。
退出码 0 表示无阻断项。机器可读版：`--json`。

### 7.1 实测产能（把「待实测」变成数字）

跑一条 73 帧的基准，记录 `[tela:perf]` 里的 `total` 与 `peak_mib`：

```bash
cd /opt/onedrama
TELA_MODELS=/data/tela/models TELA_CACHE=/data/tela/cache COMFYUI_MODELS=off \
/opt/tela/bin/tela render --preset onedrama \
  --quant dit=int8 --quant text=w4a8 --quant vae-video-dec=int8 \
  --sampler euler --cfg 1.0 --shift 6/3 \
  --first-frame /path/first.png --size 1088x1920 --frames 73 \
  --audio generate --seed 42 --vram-budget 22gb --preview off \
  --prompt "test" -o /tmp/bench.mp4 2>&1 | grep -E "tela:perf|weight_spill"
```

三个要记录的数：

- `total=…`（总耗时）→ 换算成「每秒成片耗时」
- `weight_spill reason=…` → **如果还出现 `tight_host_ram`，说明 56 GB 也不够，
  固定开销不会下降**，此时产能预期要按 Windows 的口径算
- `peak_mib=…` → 决定 `TELA_VRAM_BUDGET` 能否再调高

把实测值回填到 `autodrama/services/project_plan.py` 的
`VIDEO_SECONDS_PER_OUTPUT_SECOND` 与 `SECONDS_PER_SHOT_OVERHEAD`，
方案预览的工时估算就跟着变准（改一处全链路生效）。

---

## 8. 启动

```bash
cd /opt/onedrama
./.venv/bin/python launcher.py --port 8765 --no-browser --host 0.0.0.0
```

`launcher.py` 支持 `--host / --port / --no-browser`（见 `launcher.py:82`）。
`--host 0.0.0.0` 时控制台会打印局域网访问地址。

systemd 示例（掉线自恢复）：

```ini
[Unit]
Description=ONEDRAMA studio
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/onedrama
EnvironmentFile=/opt/onedrama/.env
ExecStart=/opt/onedrama/.venv/bin/python launcher.py --port 8765 --no-browser
Restart=on-failure
RestartSec=5
# 渲染是长任务，别让 OOM killer 随手杀
OOMScoreAdjust=-500

[Install]
WantedBy=multi-user.target
```

**IndexTTS 是独立进程**（配音阶段用），不随工作台启动：

```bash
cd /opt/onedrama
IDX_WEIGHTS=/data/models/indextts-2.5 IDX_AUX=/opt/onedrama/aux \
./aux/idx-venv/bin/python scripts/indextts_server.py      # 监听 9880
```

显存上，IndexTTS 与 tela **不能同时驻留**（4090D 24 GB 上 IndexTTS 约 5 GB，
tela 需要 20 GB+）。配音完成后再跑视频，或用 GPU 串行队列（已内置）让它自己排队。

---

## 9. 分集跑法（120 分钟的正确姿势）

单机慢慢跑的核心是**按集闭环**，而不是一口气跑全片：

1. 导入原文 → 分析（长篇自动分卷，见第 10 节）
2. **方案预览**：确认集数、每集时长、GPU 工时与占盘
3. 项目设置：分辨率、画风、**单集时长 8 分钟**、导出方式 `episodes`
4. 一集一集往下跑：资产 → 音色 → 画面 → 配音 → 导出

导出方式三选一（项目设置或导出页）：`single` 整段 / `episodes` 分集 / `both`。

**断点续跑**：每个阶段的产物按文件名判存在并跳过，所以中断后重跑不会重做已完成的部分。
`episode_01.mp4` 出完后重跑只补缺的集；分段缓存（`render/work/<shot>.v.mp4`）跨集复用。

一集不满意时用**单镜重做**（画面页每个镜头右下角的 `↻`）：删掉该镜产物再重跑，
其余镜头命中缓存 —— 不要整阶段重跑。

---

## 10. 分卷分析（长篇必需）

原文超过 14000 字时，`analyze` **自动分卷**（`services/story_engine/chunked.py`）：

- 切分：章节标题 → 空行分段 → 句子 → 硬切，逐级降级，绝不丢字
- 逐卷分析，每卷把上一卷末尾解说词（≤800 字）作为「前情提要」传给下一卷
- 合并：角色/地点按**名字**归并（别名取并集、外观取首次、音色不变），
  章节/场景/镜头统一重编号并回填所有引用
- 容错：单卷失败重试一次，仍失败则跳过并记录；**全部失败才算失败**
- 有界：`max_chunks` 默认 200，超了直接报错（一个 300 万字文件会切出 200+ 卷，
  那已经是烧钱而不是做片子）

可选参数（`POST /api/projects/{slug}/run/analyze` 的 `options`）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `chunked` | 自动（原文 > 14000 字则开） | 强制开/关 |
| `n_chapters` | 0（按约 4000 字/章推算） | **全篇**目标章数，各卷按字数比例分 |
| `max_chunks` | 200 | 卷数上限 |

分卷结果会写进 `story.json` 的 `coverage` 与 `chunk_meta`，方案预览页会把
「失败卷数 / 覆盖比例」报出来。看到 `coverage.ratio < 1` 就说明有卷失败了。

---

## 11. Windows → Linux 的差异清单（都已改好，但你要知道为什么）

| 项 | 处理 |
|---|---|
| tela 可执行文件 | `bin/tela.exe` → `bin/tela`，按平台自动取，也可 `TELA_EXE` 显式指定 |
| 字幕字体 | 默认改为**自动探测**（`fc-list`），优先 Noto Sans CJK SC；可用 `ONEDRAMA_FONT` 强制 |
| tela 权重/缓存路径 | 默认值按平台给（Linux `/data/tela/...`），全部可用 env 覆盖 |
| IndexTTS 路径 | `core/paths.py` 改为平台默认 + env 覆盖 |
| 模型目录映射 | Windows 用 `mklink /J` junction；Linux 直接指向同一个目录即可（或 `ln -s`） |
| 显存预算 | Windows 默认 7.5gb（8 GB 卡），Linux 默认 22gb（24 GB 卡），`TELA_VRAM_BUDGET` 可覆盖 |

---

## 12. 常见问题

| 现象 | 原因 | 处置 |
|---|---|---|
| 字幕是一排方框 | 缺中文字体 / 字体名与系统不一致 | `apt install fonts-noto-cjk`，`fc-list : family \| grep -i noto` 核对，必要时设 `ONEDRAMA_FONT` |
| `找不到 tela 可执行文件` | 下载的是 Windows 包 | 换 `linux-x86_64-cu128` 包，确认 `chmod +x bin/tela` |
| `unknown option 'metadata'` / 无 `--spark` | v0.5.20 没实现 | 去掉 `--metadata`；`spark` 写进 preset |
| 日志 `attention dense` | preset 里没写 `spark=on` | 补进 preset，重跑 |
| `weight_spill reason=tight_host_ram` | 主机内存不够 | 56 GB 应可避免；若仍有，减少并发或接受流式开销 |
| `weight_spill reason=tight_vram` | `TELA_VRAM_BUDGET` 设太高 | 降到 20gb 或 18gb |
| 视频尺寸报错 | 宽高不是 32 的倍数（如 1080） | 用 1088×1920；程序已前置拦截并提示 |
| `Error opening input stream` | IndexTTS 走了中文路径 | 把 aux / 权重挪到纯 ASCII 路径 |
| 分析只覆盖开头 | 原文 > 14000 字且分卷被关 | 去掉 `chunked=false`，或看 `coverage.ratio` |

---

## 13. 备份与回滚

- **代码**：`git -C /opt/onedrama log --oneline` 记下当前提交；回滚 `git checkout <sha>` 后重启服务。
- **产物**：只需备份 `/data/onedrama/work/projects/<slug>`；`render/work/` 是缓存，可以不备。
- **配置**：`.env`、`config/zones.toml`、`/opt/tela/presets/onedrama.txt` 三样。
- **灰度**：新版本先在 `/opt/onedrama-next` 跑一个 3 分钟的小项目，通过后再切 symlink。

---

## 14. 还缺什么（部署后要补的）

| 缺口 | 影响 | 状态 |
|---|---|---|
| tela `--shots` 批量 | 每镜白付一次模型加载；长篇里这是最大的单笔浪费 | 未实现 |
| 单镜失败跳过 + 汇总 | 一镜失败会让整阶段 `raise`；1385 镜按 1% 失败率也有 14 次中断 | 未实现 |
| 分级分辨率（主体高/过渡低） | 全片同档会让过渡镜头也付 1088p 的钱 | 未实现 |
| BGM 曲库 | 目前只有 1 首 mystery，长片全片一个调 | 素材缺口 |
| 成本记账 | 付费调用未落 `costs/ledger.csv` | 未接 |
