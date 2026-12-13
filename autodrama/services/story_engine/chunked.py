"""分卷分析：把长篇原文切成多卷，逐卷跑故事引擎，再合并成一份全局故事包。

## 为什么必须有这一层

`stage1_analyze` 对原文有硬截断：

```python
def stage1_analyze(self, source_text, *, max_chars: int = 14000):
    ... source_text[:max_chars] ...
```

20 万字的小说，**只有前 7% 会被读过**。14000 字大约对应 8 分钟成片，
所以不做分卷，无论怎么调参都做不出 30 分钟以上的片子 —— 而目标是最长 120 分钟。

## 分卷的四个硬约束

1. **切点落在结构边界**：章节标题 > 空行 > 段落 > 句号。绝不把一个段落劈两半，
   否则模型会在两卷里各读到半句话，重复生成同一场戏。
2. **跨卷要带上文**：每卷都把「上一卷末尾若干字」作为 `context` 传给 S1，
   让角色称呼、地点、正在进行的事件有连续性。不带上下文的逐卷分析，
   结果会像 14 个互不相关的短片。
3. **合并要有确定规则**：角色按**名字**归并（不是按 id，id 是各卷自己生成的），
   地点同理；章节/场景/镜头统一重新编号，并回填所有引用。
4. **单卷失败不能毁掉整篇**：14 卷里第 9 卷 LLM 超时，前 8 卷的结果必须保住。
   失败卷记 issue 后跳过；全部失败才算失败。

## 为什么合并放在 dict 层而不是 dataclass 层

各卷的产物是独立的 `StoryPackage`，但合并需要按名字做模糊归并（重名、别名、
缺字段），dataclass 的不可变字段会让这件事变啰嗦。先 `asdict` 成普通字典，
合并完直接就是 `story.json` 的形状，production 那边零转换。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

__all__ = [
    "Chunk",
    "ChunkedResult",
    "split_source",
    "run_chunked",
    "merge_chunks",
    "MAX_SOURCE_CHARS_PER_CHUNK",
]

#: 与 `stage1_analyze` 的默认 `max_chars` 对齐。改这里必须同步改那边，
#: 否则会把超过模型实际能读的内容塞进去（多出来的部分被静默截断，
#: 于是「分卷了」但每卷仍然只读了一半 —— 比不分卷更难发现）。
MAX_SOURCE_CHARS_PER_CHUNK = 14000

#: 每卷带给下一卷的上文字数。800 字约等于 4~6 个镜头的叙事量，够建立连续性，
#: 又不会挤占本卷的可读预算。
CONTEXT_TAIL_CHARS = 800

#: 章节标题：第X章 / 第X节 / 第X回 / Chapter X
_CHAPTER_RE = re.compile(
    r"^[ \t　]*(第[零一二三四五六七八九十百千0-9０-９]+[章节回卷幕]|Chapter\s+\d+)[^\n]{0,40}$",
    re.MULTILINE,
)


@dataclass(slots=True)
class Chunk:
    index: int
    text: str

    @property
    def chars(self) -> int:
        return len(self.text)

    @property
    def head(self) -> str:
        return self.text[:40].replace("\n", " ")


@dataclass(slots=True)
class ChunkedResult:
    """分卷结果。

    `payload` 已经是 story.json 的形状（bible / chapters / shots / coverage …），
    调用方直接落盘即可。`issues` 里会记录失败卷与预算耗尽，调用方自己决定
    是「带残缺继续」还是「停下来看」。
    """

    payload: dict[str, Any]
    chunks: int = 0
    ok_chunks: int = 0
    failed_chunks: list[int] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.ok_chunks > 0 and bool(self.payload.get("shots"))


# ---------------------------------------------------------------------- 切分


def _split_at_chapters(text: str) -> list[str]:
    """按章节标题切。没有标题就返回空列表。"""
    marks = [m.start() for m in _CHAPTER_RE.finditer(text)]
    if len(marks) < 2:
        return []
    if marks[0] > 0:
        marks = [0] + marks
    marks.append(len(text))
    return [text[marks[i] : marks[i + 1]] for i in range(len(marks) - 1)]


def _split_by_paragraphs(text: str, max_chars: int) -> list[str]:
    """按空行分段后贪心装箱。单段超长时按句号硬切。"""
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    out: list[str] = []
    buf: list[str] = []
    size = 0
    for para in paras:
        p = para.strip()
        if len(p) > max_chars:
            # 单段就超预算：先把它前面攒的吐出去，再把这一段按句子切
            if buf:
                out.append("\n\n".join(buf))
                buf, size = [], 0
            out.extend(_split_by_sentences(p, max_chars))
            continue
        if size + len(p) > max_chars and buf:
            out.append("\n\n".join(buf))
            buf, size = [], 0
        buf.append(p)
        size += len(p) + 2
    if buf:
        out.append("\n\n".join(buf))
    return out


def _split_by_sentences(text: str, max_chars: int) -> list[str]:
    """最末一级兜底：按句子切。仍超预算的单句只能硬切（极少见）。"""
    parts = re.split(r"(?<=[。！？…”」』\.!?])", text)
    out: list[str] = []
    buf = ""
    for part in parts:
        if not part:
            continue
        if len(buf) + len(part) > max_chars and buf:
            out.append(buf)
            buf = ""
        if len(part) > max_chars:
            for i in range(0, len(part), max_chars):
                out.append(part[i : i + max_chars])
            continue
        buf += part
    if buf:
        out.append(buf)
    return out


#: 额度/计费类错误的特征词。命中就不该继续跑后续卷 —— 后面每一卷都会以同样的
#: 原因失败，还会各重试 3 次、各等一轮退避，白花十几分钟。
_QUOTA_HINTS = (
    "usage limit",
    "quota",
    "insufficient",
    "balance",
    "billing",
    "402",
    "429",
)


def is_fatal_llm_error(exc: BaseException) -> bool:
    """判断这个异常是不是「再跑也没用」的额度/计费错误。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in text for hint in _QUOTA_HINTS)


def split_source(
    text: str,
    *,
    max_chars: int = MAX_SOURCE_CHARS_PER_CHUNK,
) -> list[Chunk]:
    """把原文切成若干卷，每卷不超过 `max_chars`。

    策略（从粗到细，逐级降级）：
        章节标题 → 空行分段装箱 → 句子切 → 硬切

    为什么会走三级：真实小说里三种形态都有 —— 有明确章节的、只有空行分段的、
    以及整段贴在一起的长文。只按空行切，遇到 3 万字一整个章节就会切不开。
    """
    body = (text or "").strip()
    if not body:
        return []
    if len(body) <= max_chars:
        return [Chunk(index=1, text=body)]

    # 第一级：章节。一个章节本身仍超预算时，再对章节内部走空行分段。
    chapters = _split_at_chapters(body)
    pieces: list[str] = []
    if chapters:
        for chapter in chapters:
            if len(chapter) <= max_chars:
                pieces.append(chapter)
            else:
                pieces.extend(_split_by_paragraphs(chapter, max_chars))
    else:
        pieces = _split_by_paragraphs(body, max_chars)

    # 相邻小片合并：章节切完可能出现很多 2000 字的小片，单独跑一卷
    # 会让 LLM 调用次数暴涨（每卷都要重读 bible、重算角色），成本翻几倍。
    merged: list[str] = []
    buf = ""
    for piece in pieces:
        if not buf:
            buf = piece
        elif len(buf) + len(piece) + 2 <= max_chars:
            buf = buf + "\n\n" + piece
        else:
            merged.append(buf)
            buf = piece
    if buf:
        merged.append(buf)

    return [Chunk(index=i, text=t) for i, t in enumerate(merged, start=1)]


# ---------------------------------------------------------------------- 合并


def _character_key(c: dict[str, Any]) -> str:
    name = str(c.get("name") or "").strip()
    return name or str(c.get("character_id") or "")


def _merge_named(
    items: list[dict[str, Any]],
    *,
    id_field: str,
    id_prefix: str,
    key_map: dict[tuple[int, str], str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """按名字归并角色/地点，并给每卷的旧 id → 全局 id 建立映射。

    `id_field` 是旧 id 的字段名（character_id / location_id）。
    返回 (全局条目列表, 每卷映射 {chunk_index: {旧 id: 新 id}})。

    ## 归并规则（都取「先出现的赢、后出现的补空」）

    - 名字相同即同一实体。小说里同一个人在不同卷被写成不同 id 是常态。
    - `aliases` 取并集：第 3 卷才出现的别名也要能被后面几卷认出来。
    - `appearance` / `authority` 之类的字典：逐 key 补空，已有值不覆盖 ——
      同一角色在前卷被定妆后，后卷不该把他改成另一个人。
    - `voice_id`：取第一个非空值。音色一旦定了就不能因为后卷重新分析而变，
      否则观众会听到同一个人换嗓子。
    """
    merged: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    mapping: dict[str, dict[str, str]] = {}

    for item in items:
        chunk_index = int(item.pop("__chunk", 0))
        name = _character_key(item)
        # ★ 优先按**原始名**做键：各卷的 S2 会给人物改成不同的原创名
        #   （实测 10 万字：源文 6 个角色 → 7 卷产出 42 个），
        #   但每卷的 character_mapping 都记着「原名 → 新名」，
        #   用原名对齐是确定性的，不靠字形相似度猜。
        # 模型偶尔把 prompt 里的占位符当角色名回显（实测输出里有名为 PLACEHOLDER 的角色）。
        # 它不是人，进了角色表就会白生成一条音色。
        if not name or name.strip().upper() in {"PLACEHOLDER", "NAME", "角色名", "原名"}:
            continue
        key = (key_map or {}).get((chunk_index, name)) or name
        old_id = str(item.get(id_field) or "")
        target = by_key.get(key)

        if target is None:
            new = dict(item)
            new[id_field] = f"{id_prefix}_{len(merged) + 1:02d}"
            merged.append(new)
            by_key[key] = new
            target = new
        else:
            for name, value in item.items():
                if name in (id_field, "name", "__chunk"):
                    continue
                if name == "aliases":
                    existing = list(target.get("aliases") or [])
                    for alias in value or []:
                        if alias and alias not in existing:
                            existing.append(alias)
                    target["aliases"] = existing
                elif name == "locked_traits":
                    existing = list(target.get("locked_traits") or [])
                    for trait in value or []:
                        if trait and trait not in existing:
                            existing.append(trait)
                    target["locked_traits"] = existing
                elif isinstance(value, dict):
                    slot = target.setdefault(name, {})
                    for k, v in value.items():
                        if v and not slot.get(k):
                            slot[k] = v
                elif isinstance(value, list):
                    if not target.get(name):
                        target[name] = value
                elif value and not target.get(name):
                    target[name] = value

            # 各卷给同一个人起了不同名：后出现的名字记进 aliases，不丢信息
            incoming = str(item.get("name") or "").strip()
            canonical = str(target.get("name") or "").strip()
            if incoming and canonical and incoming != canonical:
                aliases = target.setdefault("aliases", [])
                if incoming not in aliases:
                    aliases.append(incoming)

        if old_id:
            mapping.setdefault(chunk_index, {})[old_id] = str(target[id_field])

    return merged, mapping


def merge_chunks(
    packages: list[tuple[int, dict[str, Any]]],
) -> dict[str, Any]:
    """把多卷的故事包合并成一份全局故事。

    参数是 `[(chunk_index, payload_dict), …]`，payload 由各卷 pipeline 产出。

    合并顺序决定编号：章节、场景、镜头都按卷序 → 卷内序排列，
    因此最终 `order_index` 与阅读顺序一致 —— 后续 cast / images / videos
    全部依赖这个顺序，不能乱。
    """
    characters_raw: list[dict[str, Any]] = []
    locations_raw: list[dict[str, Any]] = []
    prepared: list[tuple[int, dict[str, Any]]] = []

    for index, payload in packages:
        chunk = dict(payload)
        bible = dict(chunk.get("bible") or {})
        for c in bible.get("characters") or []:
            characters_raw.append({**c, "__chunk": index})
        for loc in bible.get("locations") or []:
            locations_raw.append({**loc, "__chunk": index})
        prepared.append((index, chunk))

    # 各卷 S2 的 character_mapping 是 [{"from": 原名, "to": 新名}]。
    # 反推成 (chunk, 新名) → 原名，用它做跨卷对齐 —— 这是「同一个人被改了三个名字」
    # 唯一不靠猜的解法。
    char_key_map: dict[tuple[int, str], str] = {}
    for index, chunk in prepared:
        for pair in chunk.get("character_mapping") or []:
            src = str(pair.get("from") or "").strip()
            dst = str(pair.get("to") or "").strip()
            if src and dst:
                char_key_map[(index, dst)] = src

    characters, char_map = _merge_named(
        characters_raw, id_field="character_id", id_prefix="char", key_map=char_key_map
    )
    loc_key_map: dict[tuple[int, str], str] = {}
    for index, chunk in prepared:
        for pair in chunk.get("location_mapping") or []:
            src = str(pair.get("from") or "").strip()
            dst = str(pair.get("to") or "").strip()
            if src and dst:
                loc_key_map[(index, dst)] = src

    locations, loc_map = _merge_named(
        locations_raw, id_field="location_id", id_prefix="loc", key_map=loc_key_map
    )

    chapters: list[dict[str, Any]] = []
    shots: list[dict[str, Any]] = []
    originality: dict[str, Any] = {}
    usage = {"total_tokens": 0, "calls": 0}

    for index, chunk in prepared:
        cmap = char_map.get(index, {})
        lmap = loc_map.get(index, {})
        chunk_shots = chunk.get("shots") or {}
        scene_to_chapter: dict[str, str] = {}

        for chapter in chunk.get("chapters") or []:
            chapter_order = len(chapters) + 1
            new_chapter_id = f"ch_{chapter_order:02d}"
            new_chapter = {
                **chapter,
                "chapter_id": new_chapter_id,
                "order_index": chapter_order,
                # 各卷的 LLM 都会从「第1章」开始编号，原样留着会出现 14 个「第1章」
                "title": f"{chapter_order:02d} · {str(chapter.get('title') or '').strip() or '未命名'}",
            }
            new_scenes = []
            for scene in chapter.get("scenes") or []:
                scene_order = len(new_scenes) + 1
                new_scene_id = f"sc_{chapter_order:02d}_{scene_order:02d}"
                old_scene_id = str(scene.get("scene_id") or "")
                scene_to_chapter[old_scene_id] = new_chapter_id
                new_scenes.append(
                    {
                        **scene,
                        "scene_id": new_scene_id,
                        "order_index": scene_order,
                        "location_id": lmap.get(str(scene.get("location_id") or ""), ""),
                        "character_ids": [
                            cmap.get(str(cid), "")
                            for cid in (scene.get("character_ids") or [])
                            if cmap.get(str(cid))
                        ],
                    }
                )
                # 先把这一场（旧 id）的镜头接进来：按场景 id 单次匹配，
                # 不要在场景循环里回头扫 shots —— 那会漏掉章节里没登记的场景
                for plan in chunk_shots.get(old_scene_id) or []:
                    shot_order = len(shots) + 1
                    shots.append(
                        {
                            **plan,
                            "shot_id": f"shot_{shot_order:04d}",
                            "order_index": shot_order,
                            "chapter_id": new_chapter_id,
                            "scene_id": new_scene_id,
                            "location_id": lmap.get(str(plan.get("location_id") or ""), ""),
                            "character_ids": [
                                cmap.get(str(cid), "")
                                for cid in (plan.get("character_ids") or [])
                                if cmap.get(str(cid))
                            ],
                        }
                    )
            new_chapter["scenes"] = new_scenes
            chapters.append(new_chapter)

        # 兜底：shots 里出现了章节没登记的场景 id（LLM 偶尔漏场景），
        # 这些镜头不能丢 —— 镜头是后续所有产物的主键，丢一镜等于少一段戏。
        for scene_id, plans in chunk_shots.items():
            if scene_id in scene_to_chapter:
                continue
            for plan in plans:
                shot_order = len(shots) + 1
                shots.append(
                    {
                        **plan,
                        "shot_id": f"shot_{shot_order:04d}",
                        "order_index": shot_order,
                        "chapter_id": scene_to_chapter.get(scene_id, ""),
                        "scene_id": scene_id,
                        "location_id": lmap.get(str(plan.get("location_id") or ""), ""),
                        "character_ids": [
                            cmap.get(str(cid), "")
                            for cid in (plan.get("character_ids") or [])
                            if cmap.get(str(cid))
                        ],
                    }
                )

        for flag in (chunk.get("originality") or {}).get("flags") or []:
            originality.setdefault("flags", []).append(flag)
        chunk_usage = chunk.get("llm_usage") or {}
        usage["total_tokens"] += int(chunk_usage.get("total_tokens") or 0)
        usage["calls"] += int(chunk_usage.get("calls") or 1)

    first_bible = dict((prepared[0][1].get("bible") if prepared else {}) or {})
    bible = {
        "title": first_bible.get("title", ""),
        "logline": first_bible.get("logline", ""),
        "genre": first_bible.get("genre", ""),
        "themes": list(first_bible.get("themes") or []),
        "characters": characters,
        "locations": locations,
        "source_note": first_bible.get("source_note", ""),
        "originality": first_bible.get("originality") or {},
    }

    return {
        "bible": bible,
        "chapters": chapters,
        "shots": shots,
        "originality": originality,
        "llm_usage": usage,
    }


# ---------------------------------------------------------------------- 执行


def run_chunked(
    pipeline: Any,
    source_text: str,
    *,
    total_chapters: int | None = None,
    max_chars: int = MAX_SOURCE_CHARS_PER_CHUNK,
    max_chunks: int = 200,
    deadline_seconds: float | None = None,
    context_tail: int = CONTEXT_TAIL_CHARS,
    on_progress: Callable[[int, str], None] | None = None,
) -> ChunkedResult:
    """逐卷跑流水线并合并。

    ## 有界（C5）

    - `max_chunks`：卷数上限。超过就报错而不是闷头跑 —— 一个 300 万字的文件
      会切出 200+ 卷，那已经不是「做片子」而是「烧钱」，必须停下来让人确认。
    - `deadline_seconds`：墙钟上限。到点就停止后续卷，已完成的卷保留，
      在结果里标记 `budget_exhausted`。
    - 单卷失败：重试一次，仍失败则跳过并记 issue。

    ## 每卷为什么只分到 1~3 章

    章多了，每章的镜头预算就被摊薄（`planner` 每章只给固定数量的场景），
    结果是「章很多、每章 3 个镜头」，节奏碎得像预告片。按字数分配章节数
    （约 4000 字一章）能让每章有足够篇幅展开。

    ## 上下文怎么传

    每卷把上一卷末尾 `context_tail` 字作为「前情提要」传给 S1。这不是把两卷
    拼在一起（那会把原文再读一遍、成本翻倍），只是给模型一个接续的锚点。
    """
    started = time.time()
    chunks = split_source(source_text, max_chars=max_chars)
    if not chunks:
        return ChunkedResult(payload={}, issues=["原文为空，没有可分析的卷"])

    if len(chunks) > max_chunks:
        return ChunkedResult(
            payload={},
            chunks=len(chunks),
            issues=[
                f"原文切成 {len(chunks)} 卷，超过上限 {max_chunks}。"
                f"先拆分文件，或调大 max_chunks 后重跑（这会显著增加 LLM 成本）。"
            ],
        )

    total_chars = sum(c.chars for c in chunks)
    if total_chapters is None:
        # 约 4000 字一章：这是「一章里有 2~4 场戏」的经验值
        total_chapters = max(1, round(total_chars / 4000))

    packages: list[tuple[int, dict[str, Any]]] = []
    issues: list[str] = []
    failed: list[int] = []
    context = ""

    for chunk in chunks:
        if deadline_seconds is not None and (
            deadline_seconds < 0 or time.time() - started > deadline_seconds
        ):
            issues.append(
                f"到达墙钟上限（{deadline_seconds:.0f}s），第 {chunk.index} 卷起停止。"
                f"已完成 {len(packages)}/{len(chunks)} 卷。"
            )
            break

        share = chunk.chars / max(1, total_chars)
        n_chapters = max(1, round(total_chapters * share))
        if on_progress:
            on_progress(
                int((chunk.index - 1) / len(chunks) * 100),
                f"第 {chunk.index}/{len(chunks)} 卷 · {chunk.chars} 字 · {n_chapters} 章",
            )

        pkg = None
        for attempt in (1, 2):
            try:
                pkg = pipeline.run(chunk.text, n_chapters=n_chapters, context=context)
                if not pkg.ok:
                    problems = "; ".join(
                        f"{i.code}: {i.detail}" for i in pkg.issues if i.severity == "error"
                    )
                    raise ValueError(problems or "结构校验未通过")
                break
            except Exception as exc:  # noqa: BLE001 - 单卷失败不该毁掉整篇
                pkg = None
                if attempt == 2:
                    issues.append(f"第 {chunk.index} 卷失败（重试后仍失败）: {type(exc).__name__}: {exc}")
                    failed.append(chunk.index)
                elif is_fatal_llm_error(exc):
                    # 额度用尽：重试没有意义，而且后续每卷都会以同样原因失败。
                    # 直接停止并把已有卷交出去 —— 已经跑完的 6 卷是有效产出。
                    issues.append(
                        f"第 {chunk.index} 卷遇到额度/计费错误，已停止后续 {len(chunks) - chunk.index} 卷："
                        f"{type(exc).__name__}: {str(exc)[:200]}"
                    )
                    failed.append(chunk.index)
                    deadline_seconds = -1  # 让下一轮循环立刻 break
                    break

        if pkg is None:
            continue

        from dataclasses import asdict

        payload = {
            "bible": asdict(pkg.bible),
            "chapters": [asdict(c) for c in pkg.chapters],
            "shots": {
                scene_id: [asdict(plan) for plan in plans]
                for scene_id, plans in pkg.shots.items()
            },
            "originality": pkg.originality,
            "llm_usage": pkg.llm_usage,
            # ★ 必须带上：合并阶段靠它把「同一人的不同改写名」对齐
            "character_mapping": list(getattr(pkg, "character_mapping", []) or []),
            "location_mapping": list(getattr(pkg, "location_mapping", []) or []),
        }
        packages.append((chunk.index, payload))

        # 下一卷的上下文：本卷解说的最后若干字（解说词比原文更适合做前情提要，
        # 因为它是被压缩过的、去掉了冗余描写的版本）
        tail = _tail_context(payload, context_tail)
        if tail:
            context = tail

    if not packages:
        return ChunkedResult(
            payload={},
            chunks=len(chunks),
            failed_chunks=failed,
            issues=issues or ["所有卷都失败了"],
            elapsed_seconds=round(time.time() - started, 1),
        )

    payload = merge_chunks(packages)
    if len(chunks) > len(packages):
        payload["coverage"] = {
            "source_chars": len(source_text),
            "analyzed_chars": sum(c.chars for c in chunks[: len(packages)]),
            "ratio": round(
                sum(c.chars for c in chunks[: len(packages)]) / max(1, len(source_text)), 4
            ),
            "truncated": True,
            "chunks": len(chunks),
            "ok_chunks": len(packages),
        }
    else:
        payload["coverage"] = {
            "source_chars": len(source_text),
            "analyzed_chars": len(source_text),
            "ratio": 1.0,
            "truncated": False,
            "chunks": len(chunks),
            "ok_chunks": len(packages),
        }

    if on_progress:
        on_progress(100, f"{len(packages)}/{len(chunks)} 卷 · {len(payload['shots'])} 个镜头")

    return ChunkedResult(
        payload=payload,
        chunks=len(chunks),
        ok_chunks=len(packages),
        failed_chunks=failed,
        issues=issues,
        elapsed_seconds=round(time.time() - started, 1),
    )


def _tail_context(payload: dict[str, Any], limit: int) -> str:
    """拼出本卷结尾的解说词，作为下一卷的前情提要。"""
    texts: list[str] = []
    for plans in (payload.get("shots") or {}).values():
        for plan in plans:
            text = str(plan.get("narration") or "").strip()
            if text:
                texts.append(text)
    if not texts:
        # 没有解说词时退回场景脚本
        for chapter in payload.get("chapters") or []:
            for scene in chapter.get("scenes") or []:
                script = str(scene.get("script_text") or "").strip()
                if script:
                    texts.append(script)
    body = "".join(texts)
    return body[-limit:] if body else ""
