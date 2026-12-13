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
