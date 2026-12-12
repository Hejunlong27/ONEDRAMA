# 画风库（306 条）· 结构化配置储备

- **日期**：2026-10-18
- **来源**：`D:/剧本/RHSTORY画风库_服务端全量.md`（RHSTORY 网页端 `POST /aivideo/styles/list` 的服务端权威响应，2026-10-15 拉取）
- **落地形式**：Markdown → `autodrama/data/styles.json`（结构化）+ `autodrama/services/style_library.py`（查询接口）

---

## 0. 一句话

**306 条画风已转成可编程配置，业务侧只传 key（如 `cel-shading`），出图提示词自动拼装。**

---

## 1. 解析结果

```
总条数 306
├── 真人 (realistic)     86 条
├── 3D   (3d-special)    63 条
└── 2D   (2d)           157 条
```

每条包含：`key` / `id` / `sortOrder` / 四语名称 / **中文提示词** / **英文提示词**。

**解析做了严格校验**（不通过直接报错，不静默丢条目）：
- key 唯一、id 唯一
- 每条必须有 key、名称、至少一种提示词
- 分组实际条数与声明条数比对，不一致会告警

---

## 2. ★ 一个必须知道的数据质量问题

**306 条里有 137 条（45%）的「中文提示词」栏实际填的是英文**，与 `English` 字段完全相同。

抽查确认是**源数据如此**，不是解析错位：

```
### 085 · 梦核影像
- **中文提示词**：dreamcore live-action look, empty transitional atmosphere, ...
- **English**：dreamcore live-action look, empty transitional atmosphere, ...
```

**处理方式**：
1. 解析时打标记 `prompt_zh_is_english: true`
2. `prompt(lang="zh")` 遇到这种条目会**回退到英文，并如实返回实际语言**
3. **不假装那是中文**——调用方拿到的 `actual` 会告诉你真相

```python
text, actual = lib.get("tv-drama").prompt("zh")
# actual == "en"   ← 明确告知是英文
```

> 这意味着：如果某条画风你想要中文提示词，得自己补译，或者直接用英文（模型对英文风格词通常更敏感）。

---

## 3. 用法

```python
from autodrama.services.style_library import load_library

lib = load_library()          # 单例，306 条几百 KB

lib.get("cel-shading")        # 按 key
lib.get(101)                  # 按 id
lib.search("水墨", limit=5)   # 模糊搜（key/中英名称/提示词）
lib.in_group("2d")            # 按分组，key 或中文名都行

# 拼装出图提示词（画风在前，主体在后）
lib.compose("cel-shading", "女孩蹲在铁皮箱前，指尖压住曝光卡")
```

**拼装顺序是刻意的**：模型对**开头**的风格词更敏感，所以画风前缀放最前。

---

## 4. 默认画风配置

`Settings` 里新增：

```python
default_style_key: str = "cel-shading"   # 日式赛璐璐，适合 2D 漫剧
style_prompt_lang: str = "zh"
```

**为什么默认选 `cel-shading`**：这是"解说漫剧"，2D 漫画感更贴合。

**换成其他风格的代价是一行配置**，例如：
- `cinematic` 电影超写实 —— 想要电影质感
- `ink-wash` 水墨写意 —— 国风题材
- `cyberpunk` 赛博朋克 —— 科幻题材

同一部片也可以**分段用不同画风**（回忆用黑白、现实用彩色），因为 key 是按镜头传的。

---

## 5. 与镜头规划的集成

`plan_shots()` 新增 `style_key` 参数：

```python
shots = plan_shots(scene, bible, style_key="cel-shading")
```

生成的 `image_prompt` 自动变成：

```
日式赛璐璐，正统日系清新动画，干净利落线条，均匀自然平涂，柔和明暗分界，
简约治愈日系美学，画面干净通透无 AI 糊感，天井，漫射光，主色调 青灰。
角色：岑砚（严格保持既定外观特征）。画面内容：她蹲下，指尖压住曝光卡。...
```

**一个保护**：`style_key` 写错时**不会阻断镜头规划**，只是退化为无画风前缀并继续。
理由：画风是表现层，不该让整条生产链因为一个拼写错误卡住。

---

## 6. 测试

```
$ pytest tests
250 passed in 18.18s
```

画风库相关 23 项，重点覆盖：
- 306 条完整性、分组条数、key/id 唯一
- **语言回退是否如实**（不能假装中文是中文）
- 拼装顺序（画风必须在前）
- planner 集成的画风前缀生效
- **未知 style_key 不阻断规划**

---

## 7. 文件

| 文件 | 作用 |
|---|---|
| `scripts/parse_style_library.py` | Markdown → JSON 解析器（可重跑） |
| `autodrama/data/styles.json` | 结构化数据（306 条） |
| `autodrama/services/style_library.py` | 查询接口 |
| `autodrama/core/config.py` | `default_style_key` 配置 |
| `autodrama/services/story_engine/planner.py` | 画风前缀注入 |

---

## 8. 后续

| # | 事项 |
|---|---|
| 1 | 给 137 条只有英文的画风补中文译名/提示词（可选，英文通常效果更好） |
| 2 | 按题材预设几套「画风 + 提示词后缀」组合（如悬疑=冷调、温情=暖调） |
| 3 | 把画风 key 接进项目配置，让每个项目可独立指定 |
