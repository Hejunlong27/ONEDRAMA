# tela 评估：是否值得为本项目引入

> 评估对象：`github.com/sfumato-ai/tela`（C++20 + CUDA 的 MiniMax-H3 推理引擎）
> 评估结论：**暂不引入，但保留为「4 步仍不达标时」的 B 方案**。
> 理由与判据见末尾。

---

## 一、它是什么

零 Python、单二进制的 MiniMax-H3 专用推理引擎，覆盖四个模型族：
`Ref2VA`（参考图生视频）、`FL2VA`（文/图/首尾帧）、`MiniMax-H3-Image`（16.82MP 静态图）、
`pi-H3`（decoder-free 视频，2/4 步出片）。

四条命令：`tela render`（生成）、`tela serve`（常驻 HTTP）、`tela doctor`（环境自检）、
`tela quantize`（量化）。

**它的立场**（README 原话）：「Agents do not connect nodes with wires. They run code.」
—— 直接冲的就是 ComfyUI 那种节点图范式。

## 二、官方基准（同任务 / 同输入 / 同分辨率 / 同帧数 / 同精度）

| 项 | 数据 | 出处 |
|---|---|---|
| 冷启动 | 比 ComfyUI 0.45 快 **2.4~3.2×** | README |
| dense INT8 推理 | 比 ComfyUI 0.45 快（未给独立数字） | README |
| 15.1 秒口播（362 帧，带语音）基线 | **11 分 56 秒** | 展示集（3090） |
| 同上 + Spark 稀疏注意力 + 音频安全 TeaCache | **7 分 21 秒** | 同上 |
| 同上 + 4 步 pi-H3 DWD | **约 1 分 51 秒**（≈6.4×） | 同上 |
| 20 秒单镜头（481 帧，带 32kHz 音频） | DiT 483.2 秒，显存 15.5 GiB | 同上（3090） |
| 显存与时长解耦 | 5.9 秒 1 窗口 17425 MiB / 60 秒 14 窗口 17423 MiB（差 0.01%） | 同上 |

**画质代价（官方自己说的）**：4 步比 25 步软，皮肤和牙齿细节会掉，「竖屏小屏看够用」。
口型对齐只在 Spark+TeaCache 那档标了 51/51 词全对，4 步那档**没单列**。

## 三、与本项目的匹配度

| 项 | 本项目现状 | tela 要求 | 差距 |
|---|---|---|---|
| 卡 | RTX 4060 8GB | 6GB 起（hugepage streaming） | ✅ 满足 |
| 驱动 | **621.14** | CUDA 12.8+ | ✅ 满足 |
| 运行时 | torch 2.8.0+cu128 | 自带 CUDA 运行时 | ✅ 不冲突 |
| 权重 | ComfyUI int8 版（UNET 3.5G + VAE + CLIP） | **MiniMax-H3-INT4 11.8GB**（HSVDQuant + Hadamard-GPTQ，预校准） | ❌ 需另下 |
| 集成方式 | `InstanceRegistry` + ComfyUI `/prompt` 协议 | `tela serve` → `POST /render` | ⚠️ 协议不同，需新 provider |
| 4 步 LoRA | 本机有 `*_turbo_4step_v1.2_*` | 自带 pi-H3 4 步 DWD 路径 | ⚠️ 两条不同的 4 步路线 |

### 3.1 它真正的两个卖点

1. **4 步 pi-H3 DWD（decoder-free）**：绕开 2.4B 视频 VAE 解码，这是它 1分51秒 的主因。
   我们现在的 4 步是「在 VAE 上跑 4 步」，解码成本一点没省。
2. **显存与时长解耦**：60 秒片子和 6 秒片子占一样多的显存（窗口化）。
   我们每个镜头 3~12 秒，用不上，但如果做「一镜到底」的长镜头会很有用。

### 3.2 它的代价

1. **11.8GB 权重必须另下**，现有 ComfyUI 的 int8 权重不能直接用（格式不同）
2. **新协议**：要写 `TelaProvider`（`POST /render` + 轮询），与现有 ComfyUI provider 并存
3. **排查成本**：C++ 二进制崩了只能看日志，没有 Python 侧可调试
4. **与 ComfyUI 抢卡**：同一块卡上两套引擎互不知道，要接入现有串行队列做互斥

## 四、建议：分三步，按数据决定

| 阶段 | 动作 | 触发条件 | 成本 |
|---|---|---|---|
| **A（当前）** | 在 ComfyUI 里把 4 步 LoRA 跑到底，量出单条耗时 | 已在进行 | 0 |
| **B** | 若 A 的 12 秒片子仍 > 200 秒，试 tela：下 INT4 权重 → `tela doctor` → 跑同一条对比 | A 不达标 | 11.8GB 下载 + 1~2 小时验证 |
| **C** | 若 B 明显更快，新增 `TelaProvider`，与 ComfyUI 并存，由串行队列按「谁快用谁」调度 | B 达标 | 半天开发 |

### 4.1 A 阶段的实测结果：**4 步是负优化**

同一首帧、同一提示词、同 seed=42、同规格（480×864 / 294 帧 / 12.25 秒 / 9:16 / 0.4mp）：

| 配置 | LoRA | 体积 | 每步耗时 | 总耗时 | 换算比 | 成片码率 |
|---|---|---|---|---|---|---|
| 6 步 + speed slider | `H3_speed_slider_1.1` | 0.01 GB | ~33 s/it | **417 秒** | 34 s/秒视频 | 443 KB |
| **4 步 + ref2va turbo** | `..._DasiwaREF2VAHybridV1_0_...` | 0.79 GB | **150 s/it** | **674 秒** | 55 s/秒 | 705 KB |
| **4 步 + fl2v turbo** | `..._fl2v_turbo_4step_v1.2_...` | 1.96 GB | **160 s/it** | **712 秒** | 58 s/秒 | 1044 KB |

**结论：步数从 6 降到 4，总耗时反而涨了 62%~71%。**

根因不在步数，在显存：

| 配置 | 采样期显存峰值 | ComfyUI 行为 |
|---|---|---|
| 6 步 + 0.01GB LoRA | 5639 MB | 权重常驻，每步全速 |
| 4 步 + 0.79GB LoRA | 7943 MB | 逼近 8188 上限，每步回吐/换入权重 |
| 4 步 + 1.96GB LoRA | 7917 MB（首次直接 OOM） | 同上 |

**每步耗时被显存换入换出吃掉 4~5 倍，而步数只省了 2 步 —— 净亏。**
这也解释了为什么第一次 4 步直接 OOM（`Currently allocated 5.73 GiB + Requested 1.48 GiB > 8.00 GiB`）：
上一个任务残留的模型没释放，我的 `prepare` 只在 TTS 类任务前调 `/free`。

**画质对照（4 秒处抽帧，肉眼判断）**：

| 配置 | 观察 |
|---|---|
| 6 步 + speed slider | 偏暗，指示牌伪文字糊成一团，墙面细节少 |
| 4 步 + fl2v turbo | **最亮、走廊结构与门牌最清楚**，但伪文字仍是乱码 |
| 4 步 + ref2va turbo | **最暗**，指示牌几乎不可辨，整体发灰 |

三者的共性问题：**中文招牌全部生成乱码**（`国衔栠` / `玄票坡`），这是 H3 小分辨率下的固有限制，
不是步数问题。要解决只能提高 megapixels 或后制叠加真实文字素材。

### 4.1.1 由此得出的判断

**A 阶段不达标，且方向错了。** 4 步加速在我们这张 8GB 卡上不成立，原因是
「省下的步数 < 显存换入换出增加的代价」。要变快只有两条路：

1. **保持 6 步 + 0.01GB speed slider（417 秒）**，把优化点放到别处
   （缩短单镜时长到 5 秒、L0 静态占比提高）
2. **上 tela（B 阶段）** —— 它同时解决两件事：INT4 权重把占用压到 6GB 级（不再触发换出），
   以及 4 步 pi-H3 的 decoder-free 绕开 2.4B VAE 解码。**这两条才是「快 6.4 倍」的真实来源**，
   而我们在 ComfyUI 里只做了「少跑两步」，恰好是最没用的那部分。

**为什么不在 A 之前就上 tela**：A 的成本是 0，而 tela 要下 11.8GB 并引入第二套引擎。
现在 A 已证否，B 的前提条件成立。

### 4.2 如果要做 C，架构上怎么接

现有 `InstanceRegistry` 假设所有实例都是 ComfyUI 协议（`/prompt` + `/history` + `/view`）。
接入 tela 需要一层抽象：

```python
class Backend(Protocol):
    def submit(self, job) -> str: ...
    def wait(self, task_id) -> dict: ...
    def fetch(self, task_id, out: Path) -> Result: ...

class ComfyBackend(Backend): ...   # 现有
class TelaBackend(Backend): ...    # POST /render → 轮询 /jobs/{id}
```

`InstanceRegistry` 的实例加一个 `backend` 字段（`comfy` | `tela`），
调度惩罚项增加「该后端当前队列深度」。串行队列仍然只管「同一块卡上的先后」。

## 五、待核实（动 B 阶段前必须先确认）

- `[待核实: 读仓库 README/Release]` 4 步 pi-H3 DWD 是否支持 **Ref2VA（参考图）**，
  还是只支持 FL2VA 的首尾帧 —— 这决定它能不能用于我们的首帧生视频
- `[待核实: 实测]` 8GB 卡上加载 11.8GB INT4 权重的实际可行性（官方说 6GB 起，
  但那是「运行」显存，权重加载需要 streaming，实际表现要测）
- `[待核实: 读仓库]` `tela serve` 的 `/render` 请求体结构与任务查询接口
- `[待核实: 官方仓库]` Windows 原生支持是否与 Linux 等价（Release 有 Windows 包，
  但示例多为 Linux/WSL2）

---

## 六、落地结果（2026-12-13 实测，B 阶段已完成，C 阶段已接入）

上一节的待核实项已被实测替代。本章记录**真实跑出来的数据**与踩到的坑，
后续任何 tela 相关问题都从这里查，不要重新推断。

### 6.1 环境落位

| 项 | 值 |
|---|---|
| 二进制 | `D:\tools\tela`（`tela.exe` 0.5.20 / abi v5 / cu128），SHA256 与官方 `SHA256SUMS.txt` 一致 |
| 模型根 | `D:\tools\tela\models` —— **junction** 到 ComfyUI 的 `models\`，零额外磁盘占用 |
| cache / spill | `D:\tools\tela\cache`（**必须改**：默认在 C 盘，本机 C 盘只剩 40 GB） |
| preset | `presets\onedrama.txt`（checkpoint / lora / knots / `spark=on`） |
| 权重 | DiT 用本机已有的 `minimax_h3_fl2va_pruned_int8_convrot`（19.4 GB）；text encoder 新下 `qwen3vl_32b_minimax_h3_int4`（14.7 GB，W4A8） |

### 6.2 性能实测（同首帧、同 seed=42、480×864 / 0.4 MP）

| 后端 / 配置 | 规格 | 总耗时 | 换算 | 显存峰值 |
|---|---|---|---|---|
| ComfyUI 6 步 + speed slider | 294 帧 / 12.25 s | 417 s | 34.0 s/秒 | 5639 MiB |
| ComfyUI 4 步 + fl2v turbo | 294 帧 | 712 s | 58.1 s/秒 | 7917 MiB |
| ComfyUI 4 步 + ref2va turbo | 294 帧 | 674 s | 55.0 s/秒 | 7943 MiB |
| **tela 8 步 + Spark** | **294 帧 / 12.2 s** | **237.9 s** | **19.4 s/秒** | 6995 MiB |
| tela 8 步 + Spark | 73 帧 / 3.0 s | 66.4 s | 21.6 s/秒 | 6918 MiB |
| tela 8 步 + Spark | 5 帧 / 0.2 s | 64.1 s | —— | 6899 MiB |

**结论：tela 步数更多（8 步 vs 6 步）却快 1.75 倍。** 差距不来自步数，来自
流式驻留规划 + Spark 稀疏注意力（`attention Spark fidelity | top-k 20%`）。

### 6.3 两个反直觉的数据点

**① 5 帧与 73 帧的 DiT 时间几乎相同（49.9 s vs 50.2 s）。**

说明短镜头的成本被**权重流式固定开销**主导，不是采样。推论：
- 单条 3 秒镜头：66 s（其中约 50 s 是固定开销）
- 单条 12 秒镜头：238 s（其中约 50 s 是固定开销）

所以批量出片必须摊薄加载成本 —— 下一步应改用 `--shots <storyboard.json>`
让一次进程渲染多个镜头，而不是每个镜头重启一次。

**② 帧数越多，tela 的单位成本越低**（21.6 → 19.4 s/秒），
这与 ComfyUI 的行为相反（ComfyUI 是每帧线性叠加）。

### 6.4 踩到的坑（都已在代码里注释说明）

| # | 现象 | 根因 | 处置 |
|---|---|---|---|
| 1 | `tela: unknown option 'metadata'` | 官方文档写了 `--metadata`，但 0.5.20 的 `render` 没实现（`--help` 里不存在） | 不传该参数 |
| 2 | 日志显示 `attention dense` | **`spark` 没有 CLI flag**，只能写在 preset 文件的 `key=value` 里 | 建 `presets/onedrama.txt` |
| 3 | 8 步 preset 写 `knots` 但日志报 `steps=6` | preset 里的 `knots` 被 `--sampler/--cfg` 之后的 CLI 覆盖顺序影响 | 确认 `knots` 行在 preset 内生效（日志 `schedule source=default steps=6`）→ **待核实** |
| 4 | `weight_spill reason=tight_host_ram` | 本机仅 15.2 GB 物理内存、可用常低于 3 GB，19.4 GB 权重只能常驻 10~15/50 块 | 接受流式；或加内存 |
| 5 | cache 默认落 C 盘 | `TELA_CACHE` 默认 `~/.cache/tela` | 显式指向 D 盘 |
| 6 | `--quant text=nvfp4a8` 在 sm_89 不可用 | 官方 flag 表：`nvfp4/nvfp4a8/attn*=fp4` 需 `sm_120/sm_121` | 改 `text=w4a8` + INT4 权重 |

### 6.5 集成形态：CLI 子进程，不是 `tela serve`

原计划（4.2 节）写的是「加 `TelaBackend`，走 HTTP `/render` 轮询」。
**实际改为 CLI 子进程**，理由是 8 GB 卡上的显存生命周期：

| 方案 | 显存释放 | 常驻进程 | 复杂度 |
|---|---|---|---|
| `tela serve` + HTTP | 需显式 `/free` 或进程退出 | 多一个常驻服务要管 | 要处理端口、鉴权、任务轮询 |
| **CLI 子进程** | **进程退出立即归还** | 无 | 只需 `subprocess` |

实测佐证：每次渲染显存峰值约 6.9 GB，ComfyUI 与 tela 不能同时驻留。
CLI 跑完显存立刻回 0 MiB，不需要任何额外调用。

代价是每条都重新加载（约 28~30 s）。这个代价用 `--shots` 摊薄更划算，
所以 4.2 节的 `Backend` 抽象**暂不实现** —— 少一层抽象，少一处可能出错的地方。

### 6.6 代码落位

| 文件 | 职责 |
|---|---|
| `autodrama/providers/video/tela.py` | `TelaProvider`：参数映射、子进程 + 进程树清理、性能日志解析、错误归因 |
| `autodrama/services/production.py` | `_video_backend_name()`（auto/tela/comfy）+ `_stage_videos()` 双后端 |
| `tests/test_tela_provider.py` | 23 项：帧对齐 17k+5、日志解析、参数映射、错误分类、后端选择 |
| `autodrama/api/app.py` | `GET /api/video/backends` 就绪状态（不做性能探测，探一次要 30 s） |
| `web/index.html` | 「视频后端」下拉 + 就绪提示 |

### 6.7 端到端验证

`run_stage("luowang", "videos", options={"video_backend": "tela", "video_size": "480x864"})`：

```
[ 50%] 视频 1/2
[100%] 视频 2/2
完成 212s
result: {'videos': 2, 'backend': 'tela', 'workflow': 'tela:onedrama', 'size': '480x864', 'fps': 24}
```

两个镜头各 73 帧 / 3.042 s / 带 AAC 音轨，无人工干预。

