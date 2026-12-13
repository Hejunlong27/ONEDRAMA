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

## 3. 权重与 tela 二进制（合计约 40.6 GB）

目标目录：`/data/tela/models/{diffusion_models,text_encoders,vae,loras}`

| 文件 | 大小 | 直链 |
|---|---|---|
| `diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 20.97 GB | `https://hf-mirror.com/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors` |
| `text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors` | 14.73 GB | `https://hf-mirror.com/sfumato-ai/MiniMax-H3-INT4/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors` |
| `vae/minimax_h3_video_vae_int8_convrot.safetensors` | 2.81 GB | `https://hf-mirror.com/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_video_vae_int8_convrot.safetensors` |
| `vae/minimax_h3_audio_vae_fp32.safetensors` | 0.61 GB | `https://hf-mirror.com/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors` |
| `loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors` | 1.96 GB | `https://hf-mirror.com/Comfy-Org/MiniMax-H3/resolve/main/loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors` |

**两个不能踩的坑**

1. text encoder 不能用 `nvfp4`：tela 对 `nvfp4/nvfp4a8` 硬性要求 `sm_120/sm_121`（Blackwell）。
   4090D 是 `sm_89`，只能用 W4A8（int4）。ComfyUI 能用 nvfp4 是因为它会反量化。
2. LoRA 文件名**没有 `768p`**。官方文档写的是 `..._8step_v1.0_768p_comfyui_bf16`，
   仓库里实际是 `..._8step_v1.0_comfyui_bf16`，按文档下载会 404。

### tela 二进制（v0.5.20，实测可用）

```bash
curl -L --retry 5 -C - -o /tmp/tela.tar.gz \
  https://github.com/sfumato-ai/tela/releases/download/v0.5.20/tela-linux-x86_64-cu128.tar.gz
mkdir -p /opt/tela && tar -xzf /tmp/tela.tar.gz -C /opt/tela
chmod +x /opt/tela/bin/tela && /opt/tela/bin/tela --version
```

资产名已从 Releases API 核实：Linux 包是 `tela-linux-x86_64-cu128.tar.gz`（629.0 MB）。
同版本还有 `cu134` 变体，驱动新可用；以及独立的 `libtela_w4a4-*.so`（W4A4 加速库，
sm_89 可用，非必需）。

### 必须自己写的 preset（`spark=on` 只能放这里）

`/opt/tela/presets/onedrama.txt`：

```
checkpoint=minimax_h3_fl2va_pruned_int8_convrot.safetensors
lora=minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors:1.0:fold
knots=1.0,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0.0
spark=on
```

v0.5.20 的 `render` 子命令**没有** `--spark` 开关，走 CLI 传不进去，会退回 dense 注意力
（日志出现 `attention dense`，长序列明显变慢）。

---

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

## 7. 不依赖脚本的一键下载（可直接粘贴）

```bash
export M=https://hf-mirror.com
mkdir -p /data/tela/models/{diffusion_models,text_encoders,vae,loras}

curl -L --retry 8 --retry-all-errors -C - --speed-limit 20480 --speed-time 90 \
  -o /data/tela/models/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors \
  $M/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors

curl -L --retry 8 --retry-all-errors -C - --speed-limit 20480 --speed-time 90 \
  -o /data/tela/models/text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors \
  $M/sfumato-ai/MiniMax-H3-INT4/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors

curl -L --retry 8 --retry-all-errors -C - --speed-limit 20480 --speed-time 90 \
  -o /data/tela/models/vae/minimax_h3_video_vae_int8_convrot.safetensors \
  $M/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_video_vae_int8_convrot.safetensors

curl -L --retry 8 --retry-all-errors -C - --speed-limit 20480 --speed-time 90 \
  -o /data/tela/models/vae/minimax_h3_audio_vae_fp32.safetensors \
  $M/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors

curl -L --retry 8 --retry-all-errors -C - --speed-limit 20480 --speed-time 90 \
  -o /data/tela/models/loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors \
  $M/Comfy-Org/MiniMax-H3/resolve/main/loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors
```

校验大小（预期：20900 / 14700 / 2800 / 600 / 1900 MB 以上）：

```bash
ls -l --block-size=M /data/tela/models/*/*.safetensors
```
