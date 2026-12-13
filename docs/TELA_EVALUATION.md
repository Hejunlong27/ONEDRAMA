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

### 4.1 判断 A 是否达标的基线

| 指标 | 现状（6 步 + speed slider） | 目标（4 步） |
|---|---|---|
| 12.25 秒 / 294 帧 / 0.4mp | **417 秒** | < 250 秒算及格，< 150 秒算优秀 |
| 换算比 | 34 秒生成 / 秒视频 | < 20 / < 12 |

**为什么不在 A 之前就上 tela**：A 的成本是 0，而 tela 要下 11.8GB 并引入第二套引擎。
先看免费的那一步能不能达标，这是最省事的顺序。如果 A 已经 < 150 秒，
tela 的边际收益就不足以抵掉它带来的运维复杂度。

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
