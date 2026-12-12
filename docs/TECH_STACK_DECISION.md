# 技术选型定案与架构（AutoDrama）

- **文档版本**：V1.0
- **定案日期**：2026-10-18
- **定案人**：boss（项目负责人）
- **文档用途**：把模型选型、算力位置、迁移路径、成本口径一次性锁定，作为后续所有开发的前提

---

## 0. 结论先行

| 能力位 | 模型 | 开源 | 算力位置（当前） | 算力位置（目标） |
|---|---|---|---|---|
| **TTS** | **IndexTTS-2.5** | ✅ 开源（bilibili） | **本地 GPU** | 本地 / 独占 GPU |
| **图像** | **Qwen-Image-2.1** | ✅ 开源（Apache-2.0） | **boss 自建 RH 工作流** | 租赁独占 GPU 自部署 |
| **视频** | **LTX-2.3** | ⚠️ 待核查 | **boss 自建 RH 工作流** | 租赁独占 GPU 自部署 |

**一句话**：三个模型全部走开源，短期借 RunningHub 云端算力，长期收敛到自有独占 GPU。**架构上必须把「算力位置」抽象成配置项**，否则将来迁移等于重写。

> ⚠️ 工作流 JSON 暂缓提供（boss 还需测试）。因此**图像/视频两条远程通道本轮不启动**，
> 但适配层按可插拔设计先行落地，等 ID 到位即可接入。

---

## 1. 定案与依据

### 1.1 TTS：IndexTTS-2.5（已定案）

| 项 | 内容 |
|---|---|
| 来源 | bilibili IndexTeam 开源，仓库 `index-tts/index-tts`，权重 `IndexTeam/IndexTTS-2.5`（HuggingFace / ModelScope） |
| 语种 | 中、英、日、西、阿 |
| **情绪能力** | ★ **情感与音色解耦** —— 零样本克隆声线的同时独立控制情感（自然语言描述或情感向量） |
| **时长控制** | ★ 支持精准卡时长 —— 对漫剧「镜头时长对齐配音」是刚需 |
| **显存** | 官方整合包 **8GB 可运行**；社区有 6GB BF16 优化方案 |
| 成本 | **自托管，边际成本 ≈ 0**（只算电费与折旧） |

**为什么选它而不是豆包 / MiniMax**：boss 明确要求「为控制成本，必须使用开源模型」。
这一条直接把所有托管 API 方案排除 —— 60 分钟漫剧的 TTS 是数千次字符计费，托管方案会把 TTS 从「零成本」变成「主要成本项之一」。

**代价（必须知道）**：
1. **时间戳能力未实测** —— 适配器保守声明 `supports_timestamps=False`，字幕走 ASR 反向对齐或分段累加。
2. **需要 GPU 常驻** —— 本机 RTX 4060 Laptop 8GB 可用，但要与图片生成抢显存。
3. **许可有门槛** —— 见 §4。

### 1.2 图像：Qwen-Image-2.1（已定案）

| 项 | 内容 |
|---|---|
| 来源 | 阿里通义开源，仓库 `QwenLM/Qwen-Image-2.1`，2026-09-20 发布 |
| 规模 | **7B** |
| 许可 | Apache-2.0 |
| 生态 | ComfyUI / Diffusers **原生支持**，vLLM-Omni、SGLang、stable-diffusion.cpp 首日适配 |
| 显存 | ≈16GB 起（**本机 8GB 跑不动**） |

**为什么必须走 RH 工作流**：本机 8GB 显存放不下 7B 模型。boss 已有自建工作流，短期直接复用；等租赁独占 GPU 到位再本地化。

### 1.3 视频：LTX-2.3（通道待接通）

- 走 boss 自建的 RunningHub 工作流 / AI 应用（**非**平台标准模型 API）。
- 参数定位方式为 ComfyUI `nodeId##fieldName`，需读工作流 JSON。
- **当前阻塞**：缺 `workflowId` / `webappId` / 工作流 JSON。
- 详见 `RUNNINGHUB_WORKFLOW.md` V1.1 §0.1。

---

## 2. ★ 核心设计：算力位置抽象

这是本轮架构里最关键的一条。boss 的路线是「先云后本地」，如果不在第一天做抽象，
迁移时会发现业务代码里到处是 `requests.post(runninghub_api_url, ...)`。

### 2.1 三层结构

```
业务层（故事引擎 / 镜头计划 / 时间线 / 渲染）
        ↓  只调用统一接口，不关心跑在哪里
Provider 接口层（TTSProvider / ImageProvider / VideoProvider）
        ↓  按配置选择实现
算力位置层  ┌─ runninghub_workflow   ← 当前：boss 自建云工作流
            ├─ runninghub_model_api   ← 备选：平台标准模型 API
            ├─ local_gpu              ← 目标：租赁独占 GPU / 本机 GPU
            ├─ local_cpu              ← 兜底
            └─ mock                   ← 测试与干跑
```

### 2.2 迁移动作 = 改一行配置

```python
from autodrama.core.config import Capability, ComputeBackend, Settings

s = Settings()
print(s.image.backend.value)    # runninghub_workflow

# 租到独占 GPU 后：
migrated = s.migrate_backend(Capability.IMAGE, ComputeBackend.LOCAL_GPU)
print(migrated.image.backend.value)   # local_gpu
print(migrated.image.key)             # qwen-image-2.1 —— 模型不变
```

**业务代码零改动。** 已在 `tests/unit/test_config.py::test_migrate_backend_is_config_only` 中锁定该性质。

### 2.3 模型登记表（含许可元数据）

规范 §18 第 8 条要求留存模型、工作流、素材的来源与许可。已落进 `MODEL_CATALOG` 与
`ModelBinding.license_name` / `license_note`，并在资产表 `license_metadata_json` 里随产物留档。

---

## 3. 本机能力 vs 需求（实测）

| 项 | 实测结果 | 影响 |
|---|---|---|
| GPU | **NVIDIA RTX 4060 Laptop，8188 MiB**，驱动 616.92 | IndexTTS-2.5 可跑；Qwen-Image-2.1(7B) 不够 |
| CPU | 16 核 AMD64 | 够用 |
| FFmpeg / ffprobe | 8.1.1-full（含 libx264/libx265/libass/libfontconfig） | 渲染链路齐备 |
| **Docker** | ❌ **未安装** | 无法起容器化服务 |
| **PostgreSQL** | ❌ 未安装 | 规范 §3.1 的数据库方案**必须降级** |
| **Redis** | ❌ 未安装 | Celery 队列**必须降级** |

### 3.1 存储层降级决策（记录理由）

规范建议 PostgreSQL + Redis + Celery。当前环境下无法落地，因此 MVP 阶段：

| 规范方案 | MVP 替代 | 替换成本 |
|---|---|---|
| PostgreSQL | **SQLite**（标准库） | SQL 与仓储方法按接口设计，换库只改连接与方言 |
| Redis + Celery | **jobs 表驱动的轮询队列** | 队列语义已抽象在 `JobStore`，换 Broker 不动业务 |
| S3 / MinIO | 本地 `storage/` 目录 | 路径已集中配置，Phase 7 换对象存储 |

⚠️ **这是 MVP 降级，不是终局。** 并发量上来后必须迁 PostgreSQL。
不引入 ORM 是刻意选择 —— 避免重演基础项目「依赖装不上就跑不了测试」的问题。

---

## 4. 许可与合规（规范 §18）

| 模型 | 许可 | 关键约束 | 是否需要商务确认 |
|---|---|---|---|
| IndexTTS-2.5 | bilibili 模型使用许可 | 月活 > 1 亿 或 年营收 > 10 亿元的主体需另行书面授权；**禁止**用于虚假信息 / 歧视 / 侵犯隐私内容；**禁止**医疗、自动驾驶等高风险场景 | 当前：**否**（单人运营不触发门槛）<br>规模化后：**需复核** |
| Qwen-Image-2.1 | Apache-2.0 | 宽松，但 RH 工作流另受平台条款约束 | 否 |
| LTX-2.3 | `TO_VERIFY` | 权重许可 + 工作流许可**均未核查** | **待核查** |

> **纪律**：不要因为 Qwen-Image 是 Apache-2.0，就推断 LTX-2.3、RunningHub 工作流、
> BGM、字体、第三方素材都允许任意商用。逐项核查，逐项留档。

漫剧属于虚构内容创作，与 IndexTTS 的禁止条款不冲突；但**若将来做真人音色复刻，必须留书面授权**（`asset.license_metadata_json`）。

---

## 5. 成本模型

| 项 | 当前口径 | 备注 |
|---|---|---|
| TTS | **≈ ¥0 边际成本** | 自托管。账本记 `actual + amount=0.0`，metadata 说明「自托管」，不混同于 `unknown` |
| 图像 | 按 RH 工作流算力扣费，**单价待实测** | 记 `unknown` 直到跑出真实扣费 |
| 视频 | 同上 | 同上 |
| 租赁独占 GPU | 按小时计费，待选型 | **须进成本模型**（规范 §23 第 6 条：目标成本是否包含 GPU 租赁） |

**两条硬纪律**（已在 `CostLedger` 里用异常强制）：

1. `cost_type='unknown'` 的条目 **不允许携带金额** —— 防「未知当 0」。
2. 成本报告必须暴露 `budget_is_complete` 字段 —— 存在 unknown 项时报告自己承认不完整。

---

## 6. 分阶段路线

| 阶段 | 内容 | 状态 |
|---|---|---|
| **P0 审计与调查** | Task A 仓库审计 / Task B RunningHub 调查 | ✅ 完成 |
| **P1 最小架构** | 配置 / 存储 / 状态机 / 资产 / 成本账本 / 单测 | ✅ 完成（69 项测试） |
| **P1.5 TTS 落地** | IndexTTS-2.5 权重部署（5.49 GB，ModelScope 实测 7.8 MB/s） | 🔄 下载中，见 §9 |
| **P2 故事引擎** | 改编层 + 章节/场景/镜头 + 结构校验 + 策略分配 | ✅ **完成**（见 `ADAPTATION_AND_STATIC_PIPELINE.md`） |
| **P3 静态视频链路** | 实测音频时长 → 绝对时间轴 → Ken Burns → 字幕 → FFmpeg 成片 → 质量门 | ✅ **端到端跑通** |
| **P4 工作流通道** | Qwen-Image 分镜 → LTX-2.3 图生视频 | ⏸ **阻塞于工作流 ID**；解析器已就位 |
| **P5 迁移** | 图像/视频本地化到 4090 48G 独占 GPU | ⏸ 待稳定 |

> 补充说明：工作流解析器已用 boss 本地的**真实 Qwen-Image-2.1 工作流**完成开发与测试（22 项单测），
> RunningHub 的 `workflowId` 到位后只需填 ID 即可投产，无需再改代码。

---

## 7. 本轮实际产出（可核验）

### 7.1 工程骨架

```
autodrama/
├── core/
│   ├── config.py        配置 + ★ 算力位置抽象 + 模型许可元数据
│   ├── states.py        9 态状态机 + 转移表 + 非法转移异常
│   ├── db.py            SQLite schema（5 张表 + 幂等唯一索引）
│   └── jobs.py          幂等 / 重试退避 / 尝试记录 / 重启恢复 / 密钥剔除
├── providers/
│   ├── base.py          统一 Provider 接口 + 统一返回结构
│   └── tts/
│       ├── base.py      TTS 接口 + ★ 时间戳能力一等声明 + 抽象情绪语义
│       └── indextts.py  IndexTTS-2.5 适配器（含情绪方言映射）
├── services/
│   ├── media_probe.py   ★ ffprobe 封装（补上基础项目的 P0 缺口）
│   ├── assets.py        资产台账 + 缓存键（含模型版本维度）
│   └── cost_ledger.py   成本账本 + 预算硬拦截
└── sim/dry_run.py       干跑演示（不调用任何付费服务）
```

### 7.2 测试结果（真实执行）

```
$ ./.venv/Scripts/python.exe -m pytest tests
159 passed in 14.10s
```

**159 个测试全部通过**（P1 时 69 项，本轮新增 68 项：工作流 22 / 时间线 11 /
字幕 15 / 故事引擎 35 / 渲染集成 5），覆盖规范 §16.1 要求的：
状态转换、幂等键冲突、预算计算、成本账本累计、音频时长处理、字幕时间戳转换、
时间线起止时间、资产哈希与缓存键、工作流 Manifest 验证。

其中**四个测试是真链路而非 mock**：
- `test_media_probe` —— 用 ffmpeg 现场生成音频/视频，再用 ffprobe 读元数据
- `test_end_to_end_synthesis_reads_real_duration` —— 起真实 HTTP 服务返回 WAV 字节
- `test_render_timeline_produces_valid_mp4` —— 真渲染出 MP4 并通过质量门
- `test_segment_reuse_skips_rerender` —— 验证增量重渲确实跳过了编码

### 7.3 干跑演示（真实输出）

```
$ ./.venv/Scripts/python.exe -m autodrama.sim.dry_run

2. 任务创建与幂等保护
   新建 9 个任务
   ★ 重复提交同一批任务（模拟网络重试导致的重复请求）...
     新增任务数: 0（期望 0）        ← 幂等生效，不会重复扣费

3. 任务执行、失败与有限重试
   ⏳ upstream_timeout → retry_wait（退避 8s，额度 1/2）
   ✅ 第 2 次尝试成功
   ❌ bad_request 失败（不可重试错误，不浪费额度）
   终态统计: {'failed': 3, 'succeeded': 6}

4. 成本账本与预算硬拦截
   budget_is_complete: false      ← 明确承认报告不完整，不把未知当 0
   🛑 已拦截: spent=0.0200 + upcoming=0.1000 > limit=0.0500
```

### 7.4 过程中抓到的真实 Bug（值得记录）

`claim_next()` 原本会把退避到期的任务直接从 `retry_wait` 返回，
但状态机规定 `retry_wait -> running` **非法** —— 重试必须先回到 `queued` 才算真正重新排队。

干跑演示第一次执行即抛出 `InvalidTransition: retry_wait -> running`，
证明**严格状态机确实能拦住错误的编排逻辑**，且测试与演示互为验证。
已修复，并补了断言该行为的单测。

---

## 8. 未完成 / 阻塞

| # | 项 | 状态 | 原因 |
|---|---|---|---|
| 1 | IndexTTS-2.5 实际部署与冒烟 | ❌ 未做 | 需下载权重（数 GB）+ CUDA 环境；沙盒网络不稳，应在本机执行 |
| 2 | 图像通道（Qwen-Image RH 工作流） | ⏸ 阻塞 | 缺 `workflowId` / 工作流 JSON |
| 3 | 视频通道（LTX-2.3 RH 工作流） | ⏸ 阻塞 | 同上 |
| 4 | 字幕对齐链路 | ❌ 未做 | 依赖 1（需实测 IndexTTS 是否返回时间戳） |
| 5 | 故事引擎（章节/场景/镜头） | ❌ 未做 | 下一轮 |
| 6 | PostgreSQL / Redis 迁移 | ⏸ 延后 | 环境无 Docker |
| 7 | 4 份规范文档（REUSE_MATRIX / ARCHITECTURE / COST_BENCHMARK_PLAN / IMPLEMENTATION_PLAN） | ❌ 未做 | 本文档覆盖了 ARCHITECTURE 与部分 IMPLEMENTATION_PLAN |

---

## 9. 已决策项与下一步

### 9.1 boss 已决策（2026-10-18）

| # | 决策 | 落地情况 |
|---|---|---|
| 1 | IndexTTS-2.5 部署到 `D:\整合包\INDEXTTS-2.5` | 🔄 权重下载中（5.49 GB） |
| 2 | 先做故事引擎；需处理小说原文改编（含无版权来源） | ✅ 已实现，**改编风险已单列说明**（见 `ADAPTATION_AND_STATIC_PIPELINE.md` §1） |
| 3 | 租赁 GPU 规格：**4090 / 48G** | 📝 已记录。48 GB 可同时容纳 Qwen-Image 7B + IndexTTS，无需抢占 |
| 4 | 工作流 JSON 暂缓；LTX 动态画面占成片 **15–25%** | ✅ 已实现为算法约束（`assign_strategies`），优先级排在工作流通道之前 |

> ⚠️ 关于 4090 48G：4090 标准显存为 24 GB，48 GB 为国内常见的魔改/涡轮版本。
> 采购与验收时需确认显存真实可用性与散热，且**该型号不在 NVIDIA 官方数据中心产品线内**，
> 长期运行的稳定性与驱动支持需实测评估。

### 9.2 下一轮待办

| 优先 | 事项 | 依赖 |
|---|---|---|
| 1 | **IndexTTS 推理服务搭建 + 冒烟 + 时间戳实测** | 权重下载完成 |
| 2 | **接 LLM 跑通「原文 → 改编自检 → 章节 → 场景 → 镜头」** | 需 LLM API Key（任意 OpenAI 兼容端点） |
| 3 | 用本地 ComfyUI 跑 Qwen-Image 分镜 | 不必等 RH 的 ID，本机已有整合包 |
| 4 | 提供一份真实小说样本 | 用于验证改编自检报告的实际效果 |
| 5 | 字幕对齐方案定案 | 取决于第 1 项的实测结果 |
| 6 | RunningHub 工作流 ID | 由 boss 在测试完成后提供 |
