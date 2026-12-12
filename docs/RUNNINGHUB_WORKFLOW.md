# RunningHub 工作流调查报告（Task B）

- **项目代号**：AutoDrama
- **文档版本**：**V1.1**（2026-10-18 修订）
- **调查日期**：2026-10-18
- **调查人**：AutoDrama 主程 Agent
- **调查对象**：RunningHub 平台上的 LTX-2.3 图生视频（Image-to-Video）能力
- **本轮范围**：**仅调查**。不写业务代码、不改动任何既有项目、不创建任何付费任务。
- **是否产生费用**：**否**。本轮全部为只读查询 + 参数校验探测 + 一次不计费的媒体上传。所有探测请求均无 `taskId` 返回，未进入生成队列。

### 修订记录

| 版本 | 日期 | 变更 |
|---|---|---|
| V1.0 | 2026-10-18 | 首版。实测锁定标准模型 API 通道的参数契约 |
| **V1.1** | 2026-10-18 | **★ 通道判定修正**：经项目负责人澄清，LTX-2.3 的目标接入对象是**其自建的 AI 应用/工作流**（通道 ②/③），而非标准模型 API。相应地：① 原"规范 §8 节点 ID 部分可整体砍掉"的判定**作废**，规范 §8 全套设计全部恢复；② §0.1 新增通道澄清与阻塞清单；③ §10 Manifest 拆为主通道（待填）与降级备选（已锁定）；④ §11/§12 阻塞项与 TODO 按通道拆分。**本轮平台级实测成果全部保留有效。** |

---

## 0. 结论先行（TL;DR）

| # | 结论 | 证据强度 |
|---|---|---|
| 1 | ⚠️ **【已修正，见 §0.1】** 本轮实测打通的是 RunningHub 的「标准模型 API」通道（`POST /openapi/v2/rhart-video/ltx-2.3/image-to-video`，扁平业务字段，无 nodeId）。**但项目负责人的目标对象不是这条通道**，而是其**自建的 AI 应用 / 工作流**（通道 ②/③）。原判"LTX-2.3 只能走标准模型 API"作废 | 文档 + 实测 + **用户澄清** |
| 2 | **官方文档页的字段名已经过期。** 文档示例写 `98##image` / `200##prompt`，服务端实际要求 `imageUrl` / `prompt`。照抄文档必失败 | 实测（1007 明确报错） |
| 3 | **参数契约已 100% 实测锁定**：5 个必填字段（`imageUrl` `prompt` `resolution` `aspectRatio` `duration`），枚举与范围全部确认 | 实测 |
| 4 | **必须用企业级-共享 API Key**。消费级 Key 直接被拦（`1014`），连参数都不校验 | 实测 |
| 5 | **当前账户无法跑冒烟测试**：企业资金不足（`812 Insufficient corporate funds`）。参数全对、图片已上传，卡在余额 | 实测 |
| 6 | ⚠️ **【已修正】** 规范第 8 章「读工作流 JSON 找节点 ID」**不再是可以砍掉的部分，而是本项目的必经路径**——因为目标通道是自建工作流/AI 应用，nodeId + fieldName 就是参数定位方式 | 用户澄清后修正 |
| 7 | 工作流通道（`workflowId` + `nodeInfoList`）与 AI 应用通道（`webappId` + `nodeInfoList`）在本项目历史上**已验证可用**（MiniMax H3 跑通），**这正是 LTX-2.3 应该走的路**，而非仪表盘上的标准模型 API | 历史实操 + 本轮探测 |

**一句话（修正后）**：本轮实测的价值在于**锁定了 RunningHub 平台级的通用契约**（上传语义、错误码、生命周期、回查结构、鉴权矩阵），这些对三条通道**全部有效**。但**目标通道判定错误**——boss 要接的是他自己在 RunningHub 上搭的 **LTX-2.3 AI 应用 / 工作流**，不是仪表盘上的标准模型 API。因此规范 §8 的工作流 Manifest / 节点 ID / 版本哈希**全部需要恢复**，本轮的工作量不是白做，而是从"砍掉一块"变成"补上一块"。

---

## 0.1 ★ 通道澄清与修正（2026-10-18 负责人澄清）

### 澄清内容

> "runninghub 上的 ltx2.3 图生视频指的是**我自己开发的 AI 应用或其工作流 API**，而非官方发布的大模型 API。"

### 这意味着什么

| 项 | 修正前（本轮实测的对象） | 修正后（boss 的实际目标） |
|---|---|---|
| 通道 | ① 标准模型 API | **② 社区工作流** 或 **③ AI 应用** |
| 端点 | `/openapi/v2/rhart-video/ltx-2.3/image-to-video` | `/task/openapi/create`（workflowId）<br>`/task/openapi/ai-app/run`（webappId） |
| 参数定位 | 字段名（`imageUrl` / `prompt` …） | **ComfyUI `nodeId##fieldName`** |
| 是否需要工作流 JSON | ❌ 不需要 | ✅ **必须**（要读图找节点） |
| 版本管理 | 官方维护，无需自管 | **必须自管**：workflow JSON 哈希 + 版本留档 |
| Manifest 复杂度 | 低 | **高**（回到规范 §8.3 的设计） |
| 计费口径 | 第三方模型成本走**美元钱包**（本轮为负 → 812） | ⚠️ **待探测**：自建工作流可能走**算力点 / RH 币**，美元余额为负**未必阻塞这条通道** |
| Key 要求 | 企业级共享 | 消费级即可（历史已验证） |

### 仍然有效的实测成果（不受通道修正影响）

以下均为**平台级**行为，三条通道通用，本轮成果继续有效：

1. ✅ 媒体上传接口与返回结构（`/openapi/v2/media/upload/binary` → `download_url`）
2. ✅ 鉴权矩阵：消费级 Key 与标准模型 API 的权限冲突（`1014`）
3. ✅ 错误码语义与可重试性判定（§7）
4. ✅ 任务回查接口 `POST /openapi/v2/query` 的响应结构
5. ✅ 任务生命周期与轮询节奏（§6）
6. ✅ **两条通道输入语义差异**：模型 API 用 `download_url`，工作流 `LoadImage` 用 `fileName`——这条对目标是工作流的我们**尤其关键**（历史踩过一次完整返工）
7. ✅ 参数校验早于鉴权与计费的探测方法论（零成本探测技巧）

### 因此新增的待确认项（阻塞开发）

| # | 待确认 | 获取方式 | 状态 |
|---|---|---|---|
| 1 | LTX-2.3 工作流的 **`workflowId`**（若发布为社区工作流） | RunningHub 工作流详情页 URL / 分享链接 | ❌ **需要 boss 提供** |
| 2 | 或 LTX-2.3 的 **`webappId`**（若保存为 AI 应用） | AI 应用详情页 URL | ❌ **需要 boss 提供** |
| 3 | 该工作流的**完整 JSON**（用于定位 nodeId） | 工作流编辑器导出 / `getJsonApiFormat` 接口 | ❌ **需要 boss 提供** |
| 4 | 该工作流的**计费口径**（算力点 or 第三方成本） | 提交一次最小任务观察扣费项 | ⏸ 待 1/2 到位 |
| 5 | 该通道下**上传后的引用方式**（`fileName` vs `download_url`） | 冒烟测试 | ⏸ 待 1/2 到位 |
| 6 | 工作流是否**公开可访问**、是否需付费解锁 | 平台页面 | ❌ 需要 boss 确认 |

### 下一步动作（等待 boss 输入）

boss 只需给出**其中一项**即可解锁：

- LTX-2.3 工作流 / AI 应用的**分享链接**（含 `workflowId` 或 `webappId`），**或**
- 导出的**工作流 JSON**（可直接定位节点）

拿到后执行：读取工作流图 → 定位输入/输出节点 → 生成版本化 Manifest → 零成本参数探测（沿用本轮方法论）→ 最小冒烟。

> ⚠️ 在拿到 `workflowId` / `webappId` / 工作流 JSON 之前，**不得用占位节点 ID 继续开发**（规范 §0.1 第 4 条、§8.3）。

---

## 1. 调查方法

| # | 方法 | 具体做法 | 是否计费 |
|---|---|---|---|
| 1 | 官方文档抓取 | 抓 `runninghub-api-doc-en`（Apifox 托管）对应页面，并解析页面内嵌的 OpenAPI schema（拿到枚举值映射） | 否 |
| 2 | 参数契约探测 | 用企业级共享 Key 发**故意不合法**的请求，让服务端把规则吐出来。RunningHub 的**参数校验早于鉴权与计费**，因此校验失败不会产生 `taskId`、不会扣费 | 否 |
| 3 | 权限矩阵验证 | 同一端点分别用消费级 Key 与企业级共享 Key 提交，对比错误码 | 否（均被拦） |
| 4 | 媒体上传验证 | 真实上传 1 张本地 JPG，确认返回结构与字段语义 | 否（上传不计费） |
| 5 | 历史任务回查 | 用 `POST /openapi/v2/query` 回查本项目既有 taskId，确认结果与计费字段的完整结构 | 否（只读） |
| 6 | 站点可达性 | `www.runninghub.cn` / `www.runninghub.ai` / `pre.runninghub.cn` / `story.runninghub.ai` 逐一探测 | 否 |
| 7 | 既有实操资产复用 | 复用 `D:\编程\短剧自动化工具` 下 2026-09 至 2026-10 的真实运行台账、工作流图、成本模型与踩坑记录 | — |

> **方法论说明（重要）**：方法 2 有一个已知陷阱——**参数校验在鉴权之前**。所以「拿到 1007 参数错误」**不能**推断「通道可用」。本项目 2026-10-04 就踩过这个坑：用不合法的请求探参数全部返回 1007，误判为可用，直到参数凑齐才撞到 `1014 权限不足`。本报告因此额外做了方法 3 与一次真实参数提交（方法 4 后紧接一次完整参数提交），才敢下「参数契约正确」的结论。

---

## 1.5 规范第 8.2 节 12 项调查任务：逐项回答

| # | 规范要求确认的事项 | 结论 | 证据 |
|---|---|---|---|
| 1 | 目标 LTX-2.3 工作流是否可访问 | ✅ **可访问**，但形态是「标准模型 API」而非工作流 | 端点返回业务错误码（1007/812/1014），说明路由存在 |
| 2 | 工作流版本与创作者信息 | ⚠️ **不适用**。无工作流，模型标识为 `ltx-2.3`；官方文档页最后修改 2026-07-30 | 文档页 footer |
| 3 | 提交任务的真实接口 | ✅ `POST /openapi/v2/rhart-video/ltx-2.3/image-to-video` | 实测 |
| 4 | 输入图片的上传方式 | ✅ 先 `POST /openapi/v2/media/upload/binary`（multipart `file`），取 `download_url` 传给 `imageUrl` | 实测上传成功 |
| 5 | 提示词和参数对应的实际节点 | ⚠️ **无节点**。文档页写的是 `98##image`/`200##prompt` 等节点格式，但服务端已改为业务字段 `imageUrl`/`prompt` | 实测 1007 明确要求替换 |
| 6 | 异步任务 ID 的获取方式 | ✅ 提交响应顶层 `taskId`（兼容 `task_id`） | 文档 + 本项目历史实测 |
| 7 | 任务状态查询方式 | ✅ `POST /openapi/v2/query {taskId}` | 实测回查历史任务成功 |
| 8 | 输出视频的获取方式 | ✅ `results[].url`（兼容 `outputUrl`），`outputType=mp4` | 实测 |
| 9 | 任务失败时的响应结构 | ✅ `status=FAILED` + `errorCode` + `errorMessage` + `failedReason{}` | 实测（812/1014 即此结构） |
| 10 | 真实计费规则 | ❌ **`TODO: VERIFY`**，需资金到位后实测 | 见 §8.2 |
| 11 | 是否存在并发限制或排队 | ⚠️ **未实测**。同账号在 H3 免费 SKU 上历史撞过 `1520`（并发上限 5）；LTX 是否同样受限未知 | 2026-10-04 实操记录 |
| 12 | 是否有工作流版本变化通知 | ❌ **无此机制**。官方不提供 webhook 通知参数契约变更，只能靠定期回归 | 文档未提及 |

**未确认项一律标 `TODO: VERIFY`，本报告未用任何虚构节点或虚构价格填充。**

---

### 2.1 站点

| 站点 | 用途 | 本轮探测 |
|---|---|---|
| `www.runninghub.ai` | 主站（国际） | `200`，0.69s |
| `www.runninghub.cn` | 主站（国内） | `200`，0.65s |
| `pre.runninghub.cn` | 预发文档站 | `200` |
| `story.runninghub.ai` | RH 剧场（产品线，非 API） | `200`，模型清单接口免登录 |

### 2.2 ★ 站点错配陷阱（历史实测，必读）

2026-09-18 真实事故：

```
base_url = https://www.runninghub.cn
上传接口返回: code=1  API Key不存在
```

根因：**账号在 `.ai` 站，`.cn` 站不认这把 Key**。同一把 Key 换到 `.ai` 后立刻跑通（`taskId=2100834255920775170`，SUCCESS）。

**结论**：`base_url` 必须与 Key 所属站点一致，且必须做成配置项，不能硬编码。上线前先跑一次 `accountStatus` 探活，能返回余额才算站点与 Key 匹配。

### 2.3 鉴权

```
Authorization: Bearer <32 位 API Key>
Content-Type: application/json
```

部分老接口（`/task/openapi/*`）仍用 body 里的 `apiKey` 字段，两套并存，需在适配器里区分。

### 2.4 权限矩阵（实测 + 官方能力表）

| API 类型 | 消费级-会员 | **企业级-共享** | 企业级-独占 |
|---|---|---|---|
| 工作流 API | ✅ | ✅ | ✅ |
| AI 应用 API | ✅ | ✅ | ✅ |
| **模型 API（含 LTX-2.3）** | ❌ `1014` | ✅ | ❌ |
| LLM API | ❌ | ✅ | ❌ |

本轮实测（LTX-2.3 端点，参数完全合法）：

```
消费级 Key → errorCode 1014
  "Access Denied: Standard Model API is restricted to Enterprise-Shared API Keys only."
  "访问被拒绝：标准模型API仅限企业级-共享API Key调用。"

企业级共享 Key → errorCode 812
  "Insufficient corporate funds, please top up"
```

**两条 Key 同属一个账号**（余额一致）。因此适配器必须支持**双 Key 配置**：工作流/AI 应用走消费级，模型 API 走企业级。

---

## 3. LTX-2.3 的三条可能通道（横向对比）

| 维度 | ① 标准模型 API | ② 社区工作流 ★**目标** | ③ AI 应用 ★**目标** |
|---|---|---|---|
| 端点 | `POST /openapi/v2/rhart-video/ltx-2.3/image-to-video` | `POST /task/openapi/create` | `POST /task/openapi/ai-app/run` |
| 请求体 | **扁平业务字段** | `{apiKey, workflowId, nodeInfoList}` | `{apiKey, webappId, nodeInfoList}` |
| 参数定位方式 | 字段名 | **ComfyUI nodeId + fieldName** | 同左 |
| 需要读工作流 JSON | ❌ | ✅ | ✅ |
| 版本漂移风险 | 低（官方维护） | **高**（作者改图即失效） | 高 |
| LTX-2.3 是否现成 | ✅ 已上线 | ⚠️ **boss 自建，需提供 ID** | ⚠️ **boss 自建，需提供 ID** |
| 本机 Key 要求 | 企业级共享 | 消费级即可 | 消费级即可 |
| 本项目历史验证 | 本轮实测（至 812 资金阻塞） | ✅ MiniMax H3 跑通 | ✅ MiniMax H3 跑通 |

**判定（修正后）**：LTX-2.3 走 **通道 ② 或 ③**（boss 自建）。通道 ① 虽然在平台上现成可用、参数也已实测锁定，但**不是本项目要接的对象**，仅在需要"免搭建快速出片"时作为降级备选。

> **规范 §8 的地位修正**：上一版报告曾判定"规范第 8 章的社区工作流 + nodeInfoList + 读工作流 JSON 找节点 ID 这套前提对 LTX-2.3 不成立，可整体砍掉"。
> **该判定已作废。** 恰恰相反——因为目标是自建工作流/AI 应用，规范 §8 的**全套设计（Manifest 版本化、工作流哈希、节点 ID 定位、输入槽位映射、结构变更时冒烟测试）全部必须实现**，一字不能省。
> 本轮实测的**平台级契约**（上传语义、错误码、生命周期、回查结构）仍然有效并被复用，这部分工作量没有浪费。

---

## 4. ★ LTX-2.3 图生视频：实测参数契约

### 4.1 端点

```
POST https://www.runninghub.ai/openapi/v2/rhart-video/ltx-2.3/image-to-video
Authorization: Bearer <企业级共享 Key>
Content-Type: application/json
```

相关端点（同一模型族）：

| 端点 | 说明 |
|---|---|
| `/openapi/v2/rhart-video/ltx-2.3/image-to-video` | **图生视频（本报告主对象）** |
| `/openapi/v2/rhart-video/ltx-2.3/image-to-video-lora` | 同上 + 最多 3 个 LoRA 适配器 |
| `/openapi/v2/query` | 统一任务查询 |
| `/openapi/v2/media/upload/binary` | 媒体上传（multipart，字段名 `file`） |

### 4.2 请求字段（全部实测）

| 字段 | 类型 | 必填 | 取值 | 实测证据 |
|---|---|---|---|---|
| `imageUrl` | string | ✅ | 公网 URL / `data:image/...;base64,` / `asset-xxx` | `field 'imageUrl' is required`；非法值返回 `Invalid image format. Must be a valid URL, Base64 string, or asset ID (asset-xxx).` |
| `prompt` | string | ✅ | 自由文本 | `field 'prompt' is required` |
| `resolution` | string | ✅ | **`480p` / `720p` / `1080p`** | `allowed values: 480p, 720p, 1080p` |
| `aspectRatio` | string | ✅ | **`9:16` / `16:9`**（仅两个！） | `allowed values: 9:16, 16:9` |
| `duration` | int | ✅ | **5 – 20**（整数秒） | `greater than the maximum value 20` / `less than the minimum value 5` |
| 未知字段 | — | — | **被静默忽略** | 传 `foo=bar` 无报错 |

**字段校验顺序**（实测）：`imageUrl → prompt → resolution → aspectRatio → duration`。可用于快速定位缺失项。

### 4.3 ★ 文档与实现不一致（本轮最重要的发现）

官方文档页 `api-448184389` 给出的请求示例是：

```json
{
  "98##image": "fb33830583509648fe6e1b505654970daddcca84efa184a8fc1af493f68f3b18.png",
  "200##prompt": "One-point perspective composition: ...",
  "245##select": "1",
  "240##select": "2",
  "222##value": 5
}
```

照抄提交，服务端返回：

```json
{"errorCode":"1007","errorMessage":"parameter '98##image' is not allowed, please use 'imageUrl' instead"}
```

即：**文档用的是 ComfyUI 内部节点格式（`nodeId##field`），服务端已经切到业务字段格式，但文档页没有同步更新**（页面最后修改时间 2026-07-30）。

同时从页面内嵌 schema 解析出的枚举映射，与实际业务字段的枚举**完全一致**，可确认两者是同一套能力的两种表示：

| 文档节点字段 | 文档枚举 | 实际业务字段 | 实际枚举 |
|---|---|---|---|
| `245##select` | `1`→480p / `2`→720p / `3`→1080p | `resolution` | `480p` / `720p` / `1080p` |
| `240##select` | `1`→9:16 / `2`→16:9 | `aspectRatio` | `9:16` / `16:9` |
| `222##value` | integer 5–20 | `duration` | integer 5–20 |

**教训**：本项目所有第三方接口必须以**服务端实测**为准，文档只作参考。规范第 0.1 节第 3 条（「以实际文档、工作流 JSON 或实测结果为准」）在这一条上体现得非常直接。

### 4.4 完整可用请求体（已验证到「只差钱」这一步）

```json
{
  "imageUrl": "https://rh-hk-images-switch.xiaoyaoyou.com/input/openapi/b35f8461....jpg",
  "prompt": "A young woman turns her head slowly toward the camera, cinematic soft light",
  "resolution": "720p",
  "aspectRatio": "16:9",
  "duration": 5
}
```

返回：

```json
{"taskId":"","status":"","errorCode":"812","errorMessage":"Insufficient corporate funds, please top up",
 "results":null,"clientId":"","promptTips":"","failedReason":{},"usage":null,
 "parentTaskId":null,"taskUsageList":null}
```

`errorCode=812` 说明**参数校验全部通过**，请求已走到扣费环节。这是本轮能拿到的最强证据：契约正确，阻塞项是余额。

### 4.5 LoRA 版端点（供参考，未实测）

`/openapi/v2/rhart-video/ltx-2.3/image-to-video-lora` 在上述 5 个字段之外，额外支持 3 组 LoRA 槽位：

```
254##lora_name / 254##strength_model
257##lora_name / 257##strength_model
258##lora_name / 258##strength_model
```

文档示例中 `lora_name` 默认 `framee_4000.safetensors`、`strength_model` 默认 `0`。**该端点字段名是否也已切换为业务字段，本轮未验证**（`TODO: VERIFY`）。

---

## 5. 媒体输入：两条通道的语义差异（易踩坑）

上传端点（实测）：

```
POST /openapi/v2/media/upload/binary
Authorization: Bearer <Key>
Content-Type: multipart/form-data
field name: file
```

返回：

```json
{"code":0,"msg":"success","data":{
  "type":"image",
  "download_url":"https://rh-hk-images-switch.xiaoyaoyou.com/input/openapi/<sha256>.jpg",
  "fileName":"openapi/<sha256>.jpg",
  "size":"347868"
}}
```

**★ 关键差异**：

| 通道 | 用哪个字段 | 依据 |
|---|---|---|
| **标准模型 API（LTX-2.3）** | `download_url`（完整 URL） | 服务端明确要求 URL / Base64 / asset ID |
| **工作流 / AI 应用（LoadImage 节点）** | `fileName`（相对路径） | 历史实测：`LoadImage.image` 只接受单个文件名，传 URL 会失败 |

这条差异在 2026-09-18 造成过一次完整的返工。适配器必须按通道选择，不能统一。

上传资源有效期：**1 天**；生成结果 URL 有效期：**24 小时**。超过时效必须重新上传/转存，否则任务会因图片 404 失败。

---

## 6. 任务生命周期

```text
① 上传图片        POST /openapi/v2/media/upload/binary      → download_url
② 提交任务        POST /openapi/v2/rhart-video/ltx-2.3/...  → taskId
③ 轮询            POST /openapi/v2/query {taskId}           → status
④ 终态取结果      results[].url                             → 下载
⑤ 校验            文件存在 / ffprobe / 时长 / 分辨率 / 黑帧
⑥ 记账            usage.*                                   → cost_ledger
```

### 6.1 状态机（官方 contract + 实测）

| 状态 | 含义 | 终态 |
|---|---|---|
| `CREATE` | 已创建 | 否 |
| `QUEUED` | 排队 | 否 |
| `RUNNING` | 运行中 | 否 |
| `SUCCESS` | 成功 | ✅ |
| `FAILED` | 失败 | ✅ |
| `CANCEL` / `CANCELLED` | 已取消 | ✅ |

轮询纪律：间隔 5–10s，**必须设上限**（建议 10–30 分钟），超时**返回 taskId 而不是重试**，供人工在后台「调用记录」里复查。本项目历史实测：3s 片段耗时 271s，13s 片段耗时 721s——**生成耗时与时长近似线性，且绝对值远大于时长**。

### 6.2 查询响应完整结构（实测，回查历史 taskId）

```json
{
  "taskId": "2106461261186269186",
  "status": "SUCCESS",
  "errorCode": "",
  "errorMessage": "",
  "results": [{
    "url": "https://....mp4",
    "nodeId": "141",
    "outputType": "mp4",
    "text": null,
    "zindex": null
  }],
  "clientId": "",
  "promptTips": "",
  "failedReason": {},
  "usage": {
    "consumeMoney": null,
    "consumeCoins": null,
    "taskCostTime": "0",
    "thirdPartyConsumeMoney": null
  },
  "parentTaskId": null,
  "taskUsageList": [{
    "taskId": "2106461261186269186",
    "parentTaskId": null,
    "taskStatus": "SUCCESS",
    "usage": {"consumeMoney":null,"consumeCoins":null,"taskCostTime":"0","thirdPartyConsumeMoney":null}
  }]
}
```

**解析规则**：
- URL：`results[].url` 优先，兼容 `outputUrl`
- 文本：`text` / `content` / `output`
- 计费：`usage.consumeMoney`（美元钱包）、`usage.consumeCoins`（RH 币）、`usage.thirdPartyConsumeMoney`（第三方模型成本）、`usage.taskCostTime`
- `results[].nodeId` 在模型 API 通道下无业务意义（固定输出节点），不要拿来做路由

### 6.3 ★ usage 全 null ≠ 免费

本项目 2026-10-04 的关键教训：

- 免费端点返回 `consumeMoney/consumeCoins/thirdPartyConsumeMoney` **全 null**
- 收费端点返回 `thirdPartyConsumeMoney: "0.12"`、`consumeCoins: null`
- **`consumeCoins=null` 只代表「没扣 RH 币池」，不代表免费**——第三方成本可能走美元钱包

因此成本账本必须支持**双轨记账**（RH 币池 / 美元钱包），且**禁止用「usage 全 null」推断零成本**。定性唯一可靠办法：跑前跑后各读一次 `accountStatus` 余额做差值。

---

## 7. 错误码与重试矩阵

| errorCode | 含义 | 是否重试 | 处置 |
|---|---|---|---|
| `1007` | 参数缺失 / 非法 / 枚举不符 | ❌ | 修正参数；**原样重试无意义** |
| `1014` | 权限不足（消费级 Key 调模型 API） | ❌ | 换企业级共享 Key |
| `812` | 企业资金不足 | ❌ | 充值；**不要重试**，会刷日志 |
| `1520` | 并发超限（历史实测于 H3 免费 SKU） | ✅ | 指数退避 8→16→…→90s，不计入熔断 |
| `301` | 参数无效（老接口） | ❌ | 修正 |
| `429` | 限流 | ✅ | 遵守服务端返回的等待时间 |
| `5xx` | 服务端异常 | ✅ | 有限次退避 |
| 网络中断 / 空响应 | 瞬时故障 | ✅ | 最多 3 次，指数退避 |
| **超时且状态未知** | 不确定是否已提交 | ⚠️ | **先查 taskId，禁止盲目重提** |

**禁止重试清单**（来自官方 contract，与本项目规范第 7.4 节一致）：400 参数错、401/403 鉴权、余额不足、内容策略、未知端点、缺必填参数。

---

## 8. 计费与额度现状

### 8.1 当前账户状态（实测）

```
POST /uc/openapi/accountStatus  {apiKey}
→ {"code":0,"data":{
     "remainCoins":"1098",        // RH 币
     "remainMoney":"-4.7670",     // ★ 美元钱包为负
     "currency":"USD",
     "apiType":"SHARED",
     "currentTaskCounts":"0"}}
```

**`remainMoney = -4.7670 USD`（负数）** —— 这直接解释了 `812 Insufficient corporate funds`。标准模型 API 的第三方成本走美元钱包，钱包为负 → 一律拒绝。

> 注：2026-10-04 同一账户的 `remainMoney` 是 `+5.835`，`remainCoins` 是 `5170`。一个月内 RH 币从 5170 降到 1098、美元钱包从 +5.835 变为 -4.767。**具体消耗构成本项目未记账，不做归因**，仅作余额事实记录。

### 8.2 LTX-2.3 单价

**`TODO: VERIFY` —— 本轮未能获取。**

尝试过的路径与结果：

| 路径 | 结果 |
|---|---|
| `GET /api/sku/list` | `code 301 PARAMS_INVALID`（缺参数，未找到正确参数组合） |
| `GET /api/model/detail`、`/uc/api/sku/list` | `403 TOKEN_MISSION`（需登录态） |
| `www.runninghub.cn/ai-detail/ltx-2.3` | 页面壳可访问，Nuxt payload 返回 `404 NOT_FOUND`（该站无此模型详情） |
| RH 剧场模型清单 `story.runninghub.ai/aivideo/runninghub-models/options` | 17 个视频模型，**不含 LTX**（LTX 不在 RH 剧场产品线） |

**参考区间（非承诺，来自本项目历史实测，不可直接套用 LTX）**：

| 通道 | 单段成本 | 来源 |
|---|---|---|
| MiniMax H3 工作流/AI 应用 | ≈145 RH 币 ≈ ¥0.36（12s 左右） | 2026-09 实测台账 |
| MiniMax H3 模型 API 收费版 | ¥0.18 / 秒（公开价表） | 2026-10 实测 |
| RH 币折算 | 1 RH 币 ≈ ¥0.0025（**汇率未经最终确认**） | 2026-09 用户裁定 |

### 8.3 成本模型（历史拟合，仅适用 H3 工作流通道）

```
RH币 ≈ 29.24 + 0.3529 × 帧数
帧数 = max(5, round(时长×24)) + (5 - (max(5, round(时长×24)) % 17)) % 17
```

**仅 2 个样本点拟合 2 个参数，属构造性拟合，未被第三点验证。不要用于 LTX-2.3 预算。**

---

## 9. 与规范假设的差异（需要回写规范）

| 规范原文（第 8 章） | 本轮结论 | 处理建议 |
|---|---|---|
| 「RunningHub 社区工作流 + LTX-2.3 Image-to-Video」 | ⚠️ **成立**。LTX-2.3 走 boss 自建的**工作流/AI 应用**通道（②/③） | **规范原文无需修改，原样执行**。标准模型 API 仅作降级备选 |
| 需要 `workflow_json_sha256` 做版本锚定 | ⚠️ **必需**。自建工作流会因作者改图而漂移 | **保留，按规范执行**；另对降级备选的模型 API 通道，再加 endpoint + 契约快照锚定 |
| Manifest 需要 `inputs.image.node_id` / `field_name` | ⚠️ **必需**。工作流通道的参数定位方式就是 `nodeId##fieldName` | **保留，按规范 §8.3 原样执行**；本报告 §10 的"模型 API 版 Manifest"改标为降级备选 |
| 「读取真实工作流 JSON 后填写，禁止占位值用于生产」 | ⚠️ **完全适用**，且是本轮**阻塞项** | **保留**。当前缺 `workflowId`/`webappId`/工作流 JSON，此项为硬阻塞 |
| 输入图片上传后取 `download_url` | ✅ 正确，但**只对模型 API 通道**；工作流通道的 `LoadImage` 要 `fileName` | 保留，**并强化"工作流通道用 fileName"的警示**（历史踩过返工） |
| 计费看 `usage` | usage 可能全 null；且自建工作流通道的计费口径（算力点 vs 第三方成本）**未探测** | 增加余额/算力点差值验证作为旁证；**该通道计费口径为本轮新发现的待确认项** |

---

## 10. Manifest 形态

### 10.1 主通道（工作流 / AI 应用）—— 遵循规范 §8.3 原样设计

```yaml
# ⚠️ 本 Manifest 的所有 node_id / field_name 必须读取真实工作流 JSON 后填写
#    当前状态：BLOCKED —— 缺 workflowId / webappId / 工作流 JSON
workflow_key: ltx23_i2v_selfbuilt
provider: runninghub
channel: workflow                 # workflow | ai_app
base_url: https://www.runninghub.ai

workflow_id: "TODO_VERIFY"        # 或 webapp_id
workflow_json_sha256: "TODO_VERIFY"
workflow_version_note: "TODO_VERIFY"
endpoint: /task/openapi/create    # ai_app 则为 /task/openapi/ai-app/run

inputs:
  image:
    node_id: "TODO_VERIFY"
    field_name: "TODO_VERIFY"
    source_field: fileName        # ★ 工作流通道用 fileName，不是 download_url
  prompt:
    node_id: "TODO_VERIFY"
    field_name: "TODO_VERIFY"

outputs:
  video:
    node_id: "TODO_VERIFY"

limits:
  timeout_seconds: 900
  max_attempts: 2
```

> 阻塞解除条件：boss 提供 `workflowId` / `webappId` **或**工作流 JSON（见 §0.1）。

### 10.2 降级备选通道（标准模型 API）—— 已实测锁定

> 用途：当自建工作流不可用、或需要快速出片验证时使用。**不是本项目主路径。**

```yaml
workflow_key: ltx23_i2v_model_api
provider: runninghub
channel: model_api                       # 区别于 workflow / ai_app
endpoint: /openapi/v2/rhart-video/ltx-2.3/image-to-video
base_url: https://www.runninghub.ai      # ★ 必须与 Key 站点一致
auth: Bearer                             # 企业级-共享 Key

contract_verified_at: "2026-10-18"
contract_verified_by: "probe:1007-sequence + real-submit(812)"
contract_snapshot_sha256: "<对本文件 inputs/limits 段的哈希>"

inputs:
  imageUrl:
    type: string
    required: true
    accepts: [public_url, data_uri_base64, asset_id]
    source_field: download_url           # 上传返回的哪个字段
  prompt:
    type: string
    required: true
  resolution:
    type: enum
    required: true
    values: ["480p", "720p", "1080p"]
    default: "720p"
  aspectRatio:
    type: enum
    required: true
    values: ["9:16", "16:9"]
    default: "16:9"                      # 本项目画幅
  duration:
    type: int
    required: true
    min: 5
    max: 20
    unit: second

outputs:
  video:
    path: results[].url
    output_type: mp4

limits:
  timeout_seconds: 1800
  max_attempts: 2
  poll_interval_seconds: 10
  key_requirement: enterprise_shared

cost:
  unit_price: TODO_VERIFY
  billing_pools: [rh_coins, usd_wallet]
  verify_method: accountStatus_delta

error_map:
  1007: {retry: false, kind: bad_request}
  1014: {retry: false, kind: auth}
  812:  {retry: false, kind: insufficient_funds, halt_batch: true}
  1520: {retry: true,  kind: concurrency, backoff: [8,16,32,64,90]}
```

---

## 11. 冒烟测试方案（待授权执行）

### 11.1 前置条件（当前**不满足**）

> ⚠️ 下表按**标准模型 API 通道（降级备选）**列。**主通道（自建工作流/AI 应用）的阻塞项不同**——是缺 `workflowId`/`webappId`，且其计费走算力点，**未必受美元余额影响**（待探测）。

| 条件 | 模型 API 通道 | 工作流/AI 应用通道（主） |
|---|---|---|
| API Key | ✅ 企业级共享（`RUNNINGHUB_ENT_API_KEY`） | ✅ 消费级即可（历史已验证） |
| 站点与 Key 匹配 | ✅ `.ai` 站点可用 | ✅ |
| 参数契约确认 | ✅ 本轮完成 | ❌ **缺工作流 JSON** |
| 图片上传链路 | ✅ 本轮验证 | 🟡 上传已验证，但**槽位字段待确认（`fileName`）** |
| **工作流 ID** | 不需要 | ❌ **`workflowId` / `webappId` 未知——硬阻塞** |
| 资金 / 算力点 | ❌ **`remainMoney = -4.7670 USD`** | ⚠️ **未探测**，可能不适用 |

### 11.2 执行方案（资金到位后）

**Step 1 — 单段最小冒烟（1 次调用）**

```
输入：本地已就绪的人物参考图 char_01.jpg
参数：duration=5, resolution=720p, aspectRatio=16:9
prompt：用现有 h3_prompts.json 中某段的真实提示词
```

记录：提交时间、`taskId`、排队时长、生成耗时、`usage` 全字段、`accountStatus` 前后余额、输出视频的 ffprobe 结果（分辨率/帧率/时长/有无音轨）。

**Step 2 — 成本定性**

余额差值 = 冒烟前后 `remainMoney` / `remainCoins` 之差。这是唯一能判定真实单价的可靠方法。

**Step 3 — 30 段基准测试（Task E，本轮不做）**

覆盖：人物近景 / 人物全身 / 场景空镜 / 轻动作 / 明显动作 / 不同提示词复杂度。
统计：首次通过率、P50/P90 耗时、平均尝试次数、每个合格动态秒成本、不同并发下的吞吐。

### 11.3 预估成本

**无法给出可信预估**——LTX-2.3 单价未知。按历史同通道量级粗估：单段 5s/720p 约 **$0.05–0.15**（¥0.35–1.05），**仅为量级参考，不作为预算依据**。

### 11.4 输出视频的未知项（冒烟时一并确认）

- 实际输出分辨率（720p 是 1280×720 还是 1376×768？）
- 帧率（24 / 25 / 30？）
- **是否带音轨**（官方描述称「单次生成匹配的环境音效」，但 API 参数里没有 audio 相关开关）
- 5s 请求的实际输出时长（是否精确 5.0s）

---

## 12. 待验证清单（TODO: VERIFY）

| # | 项目 | 阻塞原因 | 验证方法 |
|---|---|---|---|
| 1 | **`workflowId` / `webappId`**（主通道硬阻塞） | 需 boss 提供分享链接 | 从链接解析 + `getJsonApiFormat` 取图 |
| 2 | **工作流的输入/输出节点 ID 与字段名** | 依赖 1 | 读工作流 JSON，定位 `LoadImage` / 提示词 / 输出节点 |
| 3 | 工作流通道的图片槽位字段（`fileName` vs `download_url`） | 依赖 1 | 零成本参数探测（1007 序列） |
| 4 | 主通道计费口径（算力点 or 第三方成本） | 依赖 1 | 提交 1 段 + 前后余额/算力点差值 |
| 5 | LTX-2.3 真实单价（模型 API 通道，RH 币 / 美元） | 需资金到位 | 跑 1 段 + 余额差值 |
| 6 | 是否存在会员免费时段 | 未查到 LTX 的 `freeStartMinute` 字段 | 登录后看模型详情页 / 抓 `/api/sku/list` 正确参数 |
| 7 | LTX 并发上限 | 未实测 | 并发 2–5 提交，观察是否 `1520` |
| 8 | 输出规格（分辨率/帧率/音轨） | 未生成过 | 冒烟后 ffprobe |
| 9 | LoRA 版端点字段名 | 未实测 | 同 4.5 节，用 1007 序列探测 |
| 10 | 图片 24h/1d 时效的精确边界 | 未实测 | 隔 25h 用旧 URL 提交，看报错 |
| 11 | `asset-xxx` 资产 ID 的生成方式 | 文档提到但无说明 | 查官方文档「资源上传」章节 |

| 12 | 失败任务的计费规则（`FAILED` 是否扣费） | 未实测 | 故意提交不可解码图片 |

> **第 1–4 项已升级为硬阻塞**：在拿到 `workflowId`/`webappId` 之前，主通道开发无法启动，且**禁止用占位节点 ID 开发**（规范 §0.1 第 4 条）。

---

## 13. 本轮未做的事（边界声明）

- ❌ 未创建任何真实生成任务（全部被 `1014` / `812` 拦在扣费前）
- ❌ 未修改任何既有项目代码（`短剧自动化工具`、`payskill-platform` 等仅作只读参考）
- ❌ 未写入任何数据库 / 配置文件
- ❌ 未完成冒烟测试（模型 API 通道被 `812` 资金阻塞；主通道缺 ID）
- ❌ 未获取 LTX-2.3 真实单价
- ❌ **未接入目标通道**：本轮实测的是标准模型 API（降级备选），boss 自建的 LTX-2.3 工作流/AI 应用通道因缺 `workflowId`/`webappId` **未能开始调查**
- ❌ 未做 30 段基准测试（属 Task E，本轮范围外）

---

## 14. 附：本轮实测原始响应留档

全部关键响应已在下表逐条留档。原始 HTML/JSON 落盘副本在本轮结束后已清理（避免污染工作区）；如需复核，按表中请求体重放即可——**所有探测请求均无 `taskId`、不计费，可安全重放**。

关键 12 条探测序列（按时间顺序）：

| # | 请求 | 响应 |
|---|---|---|
| 1 | `{}` | `1007 field 'imageUrl' is required` |
| 2 | `{"98##image":"x.png"}` | `1007 Invalid image format...` |
| 3 | `{"98##image":"asset-0"}` | `1007 parameter '98##image' is not allowed, please use 'imageUrl' instead` |
| 4 | `{"imageUrl":"asset-0"}` | `1007 field 'prompt' is required` |
| 5 | `+prompt` | `1007 field 'resolution' is required` |
| 6 | `resolution=bogus` | `1007 allowed values: 480p, 720p, 1080p` |
| 7 | `+resolution=720p, aspectRatio=16:9` | `1007 field 'duration' is required` |
| 8 | `aspectRatio=bogus` | `1007 allowed values: 9:16, 16:9` |
| 9 | `duration=99` | `1007 greater than the maximum value 20` |
| 10 | `duration=2` | `1007 less than the minimum value 5` |
| 11 | 全参数 + 真实上传 URL（企业级 Key） | **`812 Insufficient corporate funds`** |
| 12 | 全参数 + 真实上传 URL（消费级 Key） | **`1014 Standard Model API is restricted to Enterprise-Shared API Keys only`** |

配套只读请求：`media/upload/binary`（成功，返回 `download_url` + `fileName`）、`openapi/v2/query`（历史 taskId 回查，SUCCESS）、`uc/openapi/accountStatus`（余额）。
