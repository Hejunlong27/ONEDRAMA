# 本地 ComfyUI 出图链路（已跑通）

- **日期**：2026-10-18
- **目标**：用本地 ComfyUI + Qwen-Image-2.1 生成分镜图，替换当前的占位色块
- **结论**：**链路已跑通，出图质量可直接用于漫剧**

---

## 0. 实测结果

```
ComfyUI 实例  D:\Comfy-Desktop\ComfyUI-Installs\Minimax H3 低显存专用\ComfyUI
GPU          RTX 4060 Laptop 8.59 GB
健康检查     ✅ /system_stats 200 · device cuda:0

链路验证      56.4s   1 张
真实镜头 ×3   50.1s / 48.1s / 46.1s
横版 16:9     46.1s   2016×1152

成功率 4/4，平均 50.2 秒/张
```

**产出**：`C:\idx-img\`（含 `link_test` / `shot_ch01_sc01_0001~0003` / `widescreen`）

**质量评价**：竹帘斜影、铁皮箱、胶片、手指按压曝光卡——画面高度贴合提示词，
写实摄影质感，构图专业。**可直接作为漫剧分镜使用。**

---

## 1. ★ 工作流解析（字段名全部实测读取，非猜测）

工作流文件是 **API 格式**（`{"2": {...}, "5": {...}}`）——**可以直接 POST 给 ComfyUI**，
不需要 UI 格式转换。

| 节点 | class_type | 关键字段 | 值 |
|---|---|---|---|
| **6** | `PrimitiveStringMultiline` | **`value`** | ★ **正向提示词在这里** |
| 11 | `TextEncodeQwenImage21` | `prompt` / `negative_prompt` / `resolution` | prompt 由 node 6 连入 |
| **13** | `ResolutionSelector` | **`aspect_ratio`** / `megapixels` / `multiple` | 默认 `2:3 (Portrait Photo)` / 2.2 / 32 |
| 10 | `Seed (rgthree)` | `seed` | -1（随机） |
| 5 | `KSampler` | `steps`/`cfg`/`sampler_name`/`scheduler`/`denoise` | 8 / 1 / euler / simple / 1 |
| 16 | `TESpeedQwenImage21` | 加速节点 | te_predictor / kitchen_int8 |
| 17 | `LoraLoaderModelOnly` | `lora_name` | `Qwen-Image-2.1-viggle-turbo-4step-lora-r64` |
| 2 | `SaveImage` | `filename_prefix` | `LQ-` |

**⚠️ 一个易踩的坑**：正向提示词**不在** `TextEncodeQwenImage21` 上，
而在独立的 `PrimitiveStringMultiline`（节点 6）。改错节点等于没改。

### 为什么这么快

三件事叠加：
1. **INT8 量化**：unet `qwen_image_2.1_int8_convrot`、clip `qwen3vl_8b_int8_convrot` → 8 GB 显存放得下
2. **4-step turbo LoRA**：`viggle-turbo-4step-lora-r64`，采样降到 8 步、cfg=1
3. **TE 加速节点**：`TESpeedQwenImage21`（predictor 缓存）

所以 46–56 秒能出一张 2.2 MP 图。

---

## 2. ★★ 一个重要发现：分辨率不匹配

工作流默认 **`2:3 (Portrait Photo)`** → 产出 **1248×1856 竖版**。

**但我们的成片是 1920×1080 横版。** 竖版图直接塞进横版画面会：
- 左右大量留黑，或者
- 需要裁切（裁掉构图上下部分，画面主体可能被切）

**解法**：把 `ResolutionSelector.aspect_ratio` 改成 `16:9 (Widescreen)`。

实测：`16:9` + 2.2 MP → **2016×1152**，比成片的 1920×1080 略大，
**正好留出轻微推拉/平移的余量**（Ken Burns 需要一点富余，否则边缘会露黑）。

支持的比例（实测枚举）：
```
1:1 (Square) · 2:3 (Portrait Photo) · 3:2 (Photo) · 3:4 (Portrait Standard)
4:3 (Standard) · 9:16 (Portrait Widescreen) · 16:9 (Widescreen) · 21:9 (Ultrawide)
```

> **建议**：分镜图统一用 `16:9` + `megapixels≈2.5`，得到约 2133×1200，
> 比成片大 10% 左右，运动时不露边。

---

## 3. 客户端实现

`autodrama/providers/image/comfyui.py`

| 方法 | 作用 |
|---|---|
| `health()` | `/system_stats` + `/queue`，报告设备与显存 |
| `queue_prompt(api_workflow)` | POST `/prompt`，**ComfyUI 会当场做节点校验**，参数名错了直接 400 + node_errors，不会静默排队 |
| `wait_for(prompt_id)` | 轮询 `/history/{id}` |
| `extract_images(entry)` | 取出全部输出图 |
| `download_image(img, dest)` | `/view` 下载 |
| `upload_image(path)` | `/upload/image`，图生图/角色参考用 |
| `override_inputs(wf, {node_id: {field: value}})` | ★ **参数注入，带字段存在性校验** |

**`override_inputs` 为什么必须校验字段**：
如果字段名写错还静默写入，ComfyUI 会忽略它并用**默认值**出图 ——
你以为是新参数生效了，实际上出的还是旧图。这种静默错配比报错难查得多。

---

## 4. 与 RunningHub 的关系

两条通道（本地 ComfyUI / RunningHub 工作流）**共用同一套 Manifest 思路**：

| | 本地 ComfyUI | RunningHub |
|---|---|---|
| 工作流形态 | API 格式 JSON，整份 POST | `workflowId` + `nodeInfoList` |
| 参数定位 | `override_inputs(wf, {node_id: {field: value}})` | `{nodeId, fieldName, fieldValue}` |
| 上传图片 | `/upload/image` → `name` | `upload/binary` → **`fileName`**（不是 download_url） |

**结论**：本地先跑通，等于把 RunningHub 那套的语义先验证了一遍。
等 RH 的 `workflowId` 到位，只需换传输层，参数映射逻辑是同一份。

---

## 5. 产能估算

| 项 | 单张 | 17 镜头 | 60 分钟成片（约 900 个静态镜头） |
|---|---|---|---|
| 出图 | 50 s | **约 14 分钟** | 约 12.5 小时 |

⚠️ **12.5 小时是单卡串行**。要压到可接受范围，需要：
- 提高并发（跑两个 ComfyUI 实例，或多卡）
- 减少镜头数（增大平均镜头时长）
- 或者部分镜头复用（相似景别复用同一张图 + 不同运动）

**这是分镜图成为真正瓶颈的地方**，比 TTS（RTF≈0.9）和渲染都慢得多。

---

## 6. 怎么跑

```bash
# 1. 启动 ComfyUI（模型加载约 30s）
cd "D:/Comfy-Desktop/ComfyUI-Installs/Minimax H3 低显存专用/ComfyUI"
./.venv/Scripts/python.exe main.py --port 8188 --listen 127.0.0.1

# 2. 跑出图测试（链路验证 + 3 个真实镜头）
./.venv/Scripts/python.exe -m autodrama.sim.e2e_image
```

---

## 7. 下一步

| # | 事项 |
|---|---|
| 1 | 把 `e2e_full.py` 里的**占位色块换成真实分镜图** |
| 2 | 分镜图统一 `16:9` + 2.5 MP（留运动余量） |
| 3 | 角色一致性：用 `upload_image` + 图生图工作流锁住角色外观 |
| 4 | 出图结果进资产表（缓存键含提示词+模型版本+比例） |
| 5 | 并发出图（当前串行，是最大的产能瓶颈） |
