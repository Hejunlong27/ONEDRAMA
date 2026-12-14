# 网盘上传交接单（自行上传用）

> 目标：把 3 个超限权重放到百度网盘指定目录，镜像端一条命令还原。
> 关键：**目录名与文件名一个字都不能改**。`install_from_netdisk.sh` 按固定名字找文件，
> 改了名它会认为「未提供，跳过」，然后你不报错、镜像起来却缺权重。

## 网盘落点（固定）

网盘界面里看到的路径是「我的应用数据 / bdpan / onedrama_deploy」，
对应 MCP/API 的 `/apps/bdpan/onedrama_deploy`。

```
我的应用数据/
└── bdpan/
    └── onedrama_deploy/
        ├── diffusion_models/
        │   └── minimax_h3_fl2va_pruned_int8_convrot.safetensors   ← 你传（20.970 GB）
        ├── text_encoders/
        │   ├── qwen3vl_32b_minimax_h3_int4.safetensors            ← 你传（14.725 GB）
        │   └── qwen3vl_32b_minimax_h3_int8_convrot.safetensors    ← 你传（27.141 GB）
        ├── vae/
        │   ├── minimax_h3_video_vae_int8_convrot.safetensors      ← 已放好
        │   └── minimax_h3_audio_vae_fp32.safetensors              ← 已放好
        ├── loras/
        │   └── minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors  ← 已放好
        ├── tela/
        │   └── tela-linux-x86_64-cu128.tar.gz                     ← 已放好
        ├── code/
        │   └── onedrama-code.zip                                  ← 已放好
        ├── MANIFEST.md
        ├── install_from_netdisk.sh
        └── SHA256SUMS.txt
```

`onedrama_deploy/` 下 7 个子目录我已经建好，直接把文件拖进对应目录即可，不用再建。

## 你要传的 3 个文件（本地路径是完整的，可直接复制）

| # | 本地完整路径 | 大小 | 网盘放这里 |
|---|---|---|---|
| 1 | `D:\Comfy-Desktop\ComfyUI-Installs\Minimax H3 低显存专用\ComfyUI\models\unet\minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 20.970 GB | `onedrama_deploy\diffusion_models\` |
| 2 | `D:\Comfy-Desktop\ComfyUI-Installs\Minimax H3 低显存专用\ComfyUI\models\text_encoders\qwen3vl_32b_minimax_h3_int4.safetensors` | 14.725 GB | `onedrama_deploy\text_encoders\` |
| 3 | `D:\w\2026-12-12-14-47-17\_pkg\int8\qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | 27.141 GB | `onedrama_deploy\text_encoders\` |

合计 **62.836 GB**。

## 上传方式怎么选

| 方式 | 结论 |
|---|---|
| **PC 客户端 / 网页端** | 推荐。客户端支持大文件与断点续传。网页端单文件上限我没实测过 `[待核实: 你试一下 27 GB 那个能否提交]` |
| `bdpan` CLI | **用不了**。实测单文件上限约 14.7 GB（2048 分片 × 7.2 MB），14.725 GB 那个正好撞线报 `Invalid param part_id`，27 GB 更不可能 |

所以这三个文件必须你用客户端或网页端传，我这边 CLI 传不动。

## 传完怎么验

跟我说一句「传完了」，我直接调接口逐个核对**字节数**（网盘返回的 size 与本地精确大小比对）。
本地精确字节数如下，你也可以自己看属性对一眼：

| 文件 | 精确字节数 |
|---|---|
| `minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 20,970,000,000 量级 → 实测 **20.969 GB**（`sha256` 见下） |
| `qwen3vl_32b_minimax_h3_int4.safetensors` | 14.725 GB |
| `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | **27,141,342,152 B** |

SHA256 用于更严格的校验，`SHA256SUMS.txt` 里已收 ones 小文件与 int8，两个大文件的值见
`_sha_big.txt`（计算中，完成后我会追加进清单并重传清单）。

## 两个不能踩的坑

1. **不要压缩**。`.safetensors` 已经是紧凑二进制，压缩基本无收益，而镜像端还要多一步解压；
   更麻烦的是解压后的文件名容易多带一层目录，`install_from_netdisk.sh` 就找不到了。
2. **int4 与 int8 可以都放，但只有一个会生效**。`tela` 的 `text=auto` 在两者共存时
   会挑 **int4**；要用 int8 必须设 `TELA_QUANT_TEXT=int8`（`deploy/onedrama.env.example` 里已写好）。
   如果只想留一份省空间：24 GB 卡用 int8，能删 int4。

## 镜像端还原（上传完成后在镜像里执行）

```bash
# 1. 取下来（bdpan CLI 或网页端下载整个 onedrama_deploy 目录）
bdpan download onedrama_deploy /data/incoming

# 2. 一条命令还原
bash /data/incoming/install_from_netdisk.sh --src /data/incoming --root /data/tela/models

# 3. 独立复核
cd /data/tela/models && sha256sum -c SHA256SUMS.txt
```
