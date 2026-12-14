# ONEDRAMA 镜像部署清单（离线可用版）

> 这份文件放在网盘，是为了「镜像里连不上 GitHub 时也能照着做完」。
> 网盘不再承载 40.6 GB 权重 —— 那些有公开直链，在镜像里拉比中转两遍快。
> 权重清单与直链见第 3 节，一条命令的版本见 `download_assets.sh`。

---

## 1. 代码

```bash
cd /opt
git clone https://github.com/Hejunlong27/ONEDRAMA.git onedrama
cd onedrama
python3.11 -m venv .venv
./.venv/bin/pip install -U pip && ./.venv/bin/pip install -r requirements.txt
```

GitHub 不通时，改用网盘里的 `onedrama-code.zip`（如有）或向维护者索取打包件。

---

## 2. 系统依赖

```bash
sudo apt-get update
sudo apt-get install -y python3.11 python3.11-venv python3.11-dev \
                        ffmpeg fontconfig fonts-noto-cjk curl unzip tar
```

`fonts-noto-cjk` 不是可选项：ASS 字幕写的是字体族名，libass 找不到会回退到无中文字体，
成片字幕整片变方框。

---

## 3. 权重与 tela 二进制（全部走网盘，约 40.6 GB）

网盘位置：`我的应用数据 / bdpan / onedrama_deploy /`

```
onedrama_deploy/
├── diffusion_models/minimax_h3_fl2va_int8_convrot.safetensors         34.04 GB  ← 底模
├── text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors      27.14 GB  ← 编码器
├── vae/minimax_h3_video_vae_int8_convrot.safetensors                   2.81 GB
├── vae/minimax_h3_audio_vae_fp32.safetensors                          0.61 GB
├── loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors     1.96 GB
├── tela/tela-linux-x86_64-cu128.tar.gz                                0.63 GB
├── code/onedrama-code.zip                                             1.26 MB
├── install_from_netdisk.sh        落位 + 生成 preset（见第 5 节）
├── SHA256SUMS.txt                 校验清单
├── UPLOAD_HANDOFF.md              上传交接单
└── MANIFEST.md                    本文件
```

合计 **67.2 GB**（5 个权重 66.6 GB + tela 0.63 GB）。

### 当前模型组合与取舍

| 角色 | 文件 | 大小 | 量化 |
|---|---|---|---|
| 底模 DiT | `minimax_h3_fl2va_int8_convrot` | 34.04 GB | int8（非 pruned） |
| 文本编码器 | `qwen3vl_32b_minimax_h3_int8_convrot` | 27.14 GB | int8 |
| 视频 VAE | `minimax_h3_video_vae_int8_convrot` | 2.81 GB | int8 |
| 音频 VAE | `minimax_h3_audio_vae_fp32` | 0.61 GB | fp32 |
| turbo LoRA | `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16` | 1.96 GB | bf16 |

**这一组的硬约束：内存。** 底模 34 GB + 编码器 27 GB ≈ **61 GB**，超过 56 GB 物理内存，
会落到 tela 的 spill（默认 `$TELA_CACHE/spill`）。实测前不要假设固定开销与本地一致。

若 spill 导致速度不可接受，有两个不改代码的换法：

| 换法 | 合计常驻 | 代价 |
|---|---|---|
| 底模换回 pruned int8（20.97 GB）+ int8 编码器 | ≈ 48 GB | 少 13 GB 权重，画质可能略降 |
| 保留 34 GB 底模 + 编码器换 int4/w4a8（14.73 GB） | ≈ 49 GB | 编码器精度低一档 |

**两个不能踩的坑**

1. 编码器不能用 `nvfp4`。tela 对 `nvfp4/nvfp4a8` 硬性要求 `sm_120/sm_121`（Blackwell），
   4090D 是 `sm_89`。ComfyUI 能用 nvfp4 是因为它会反量化，tela 是原生 kernel 直读量化格式。
2. LoRA 文件名**没有 `768p`**。官方文档写 `..._8step_v1.0_768p_comfyui_bf16`，
   仓库实际是 `..._8step_v1.0_comfyui_bf16`，照文档下载会 404。

### 3.1 在镜像里把文件取下来

用 bdpan CLI（镜像内需要先装并登录，同本机流程）：

```bash
bdpan download onedrama_deploy /data/incoming
```

或用网页端把整个 `onedrama_deploy` 目录下载到 `/data/incoming`。
下载完成后 `/data/incoming` 的结构应与上面完全一致。

### 3.2 落位

```bash
bash /data/incoming/install_from_netdisk.sh --src /data/incoming --root /data/tela/models
```

脚本做四件事：整文件直拷（或按片号拼接分片）→ SHA256 校验 → 落位到
`diffusion_models/ text_encoders/ vae/ loras/` → 解压 tela 并写
`presets/onedrama.txt`（含 `spark=on`），最后逐项复核大小。

`bdpan upload` 没有续传，且单次请求约 30 分钟超时；实测本机上行 4 MB/s 时
30 分钟只能传约 7.2 GB。本次交付按**整文件直传**，上传用时约 2.6 小时
（14.73 GB ≈ 63 分钟、20.97 GB ≈ 87 分钟）。如果你在镜像里下载时中断，
`bdpan download` 是否支持续传尚未验证 —— 断了大不了重下该文件。

## 4. 环境变量

```bash
cat > /opt/onedrama/.env <<'ENV'
ONEDRAMA_MODELS=/data/onedrama/models
ONEDRAMA_WORK=/data/onedrama/work
TELA_HOME=/opt/tela
TELA_MODELS=/data/tela/models
TELA_CACHE=/data/tela/cache
TELA_PRESET=onedrama
TELA_VRAM_BUDGET=22gb
IDX_AUX=/opt/onedrama/aux
IDX_WEIGHTS=/data/models/indextts-2.5
IDX_OUTPUT=/data/onedrama/output
IDX_TTS_URL=http://127.0.0.1:9880
LLM_API_KEY=在这里填
LLM_BASE_URL=https://maas.qianwenaiapi.com/compatible-mode/v1
LLM_MODEL=qwen-plus
APP_ENV=production
ENV
```

`TELA_CACHE` 必须在数据盘：默认在 `$HOME`，跑几集就把系统盘吃满。
`TELA_VRAM_BUDGET` 24 GB 卡用 `22gb`，留 2 GB 给 CUDA context。

---

## 5. 自检与启动

```bash
cd /opt/onedrama
./.venv/bin/python scripts/preflight.py --work /data/onedrama/work
```

12 项：Python / 代码可 import / ffmpeg / **中文字体** / GPU / 主机内存 /
tela 二进制 / preset / 权重（含大小校验）/ 工作区可写 / 磁盘 / LLM 凭据 / 端口。
退出码 0 = 无阻断项。

```bash
./.venv/bin/python launcher.py --port 8765 --no-browser --host 0.0.0.0
```

---

## 6. 镜像里要确认的三件事

1. `fc-list : family | grep -i "noto sans cjk"` 有输出（否则整片方框）
2. `/proc/meminfo` 的 MemTotal ≥ 32 GB（权重 19.4 GB 要常驻，低于 24 GB 会退化成每镜流式读盘）
3. 跑一条 73 帧基准，日志里**不再出现** `weight_spill reason=tight_host_ram`：

```bash
TELA_MODELS=/data/tela/models TELA_CACHE=/data/tela/cache COMFYUI_MODELS=off \
/opt/tela/bin/tela render --preset onedrama \
  --quant dit=int8 --quant text=w4a8 --quant vae-video-dec=int8 \
  --sampler euler --cfg 1.0 --shift 6/3 \
  --first-frame /tmp/first.png --size 1088x1920 --frames 73 \
  --audio generate --seed 42 --vram-budget 22gb --preview off \
  --prompt "test" -o /tmp/bench.mp4 2>&1 | grep -E "tela:perf|weight_spill"
```

把 `total=` 与 `peak_mib=` 回填到
`autodrama/services/project_plan.py` 的 `VIDEO_SECONDS_PER_OUTPUT_SECOND` /
`SECONDS_PER_SHOT_OVERHEAD`，方案预览的工时估算就跟着变准。

---

（按用户要求，权重不经 hf-mirror，全部走网盘中转；本节原有直链已删除。）
