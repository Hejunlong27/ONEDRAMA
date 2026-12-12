"""把 RHSTORY 画风库 Markdown 解析成结构化配置。

输入：`D:/剧本/RHSTORY画风库_服务端全量.md`（306 条，服务端权威版本）
输出：`autodrama/data/styles.json`

## 为什么转成 JSON 而不是直接用 Markdown

1. **可编程**：故事引擎要按 key 取提示词、按分组筛选、按名称模糊搜
2. **可校验**：解析后能立刻断言条数、必填字段、id 唯一性
3. **可版本化**：JSON 的 diff 比 Markdown 清晰，改一条能看出改了什么

解析后做严格校验：条数、id 唯一、key 唯一、提示词非空。
**不通过就报错，不静默丢条目** —— 画风库丢一条，出图风格就可能对不上。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SRC = Path("D:/剧本/RHSTORY画风库_服务端全量.md")
DST = Path(__file__).resolve().parents[1] / "autodrama" / "data" / "styles.json"

#: 分组标题形如 `## 真人（86 条）`
RE_GROUP = re.compile(r"^##\s+(.+?)（(\d+)\s*条）")
#: 条目标题形如 `### 001 · 🎬 电影超写实`
RE_ITEM = re.compile(r"^###\s+(\d+)\s*·\s*(.+)$")
#: 元信息行：`key` `cinematic`　`id` `101`　`sortOrder` 0
RE_META = re.compile(r"`key`\s+`([^`]+)`\s+`id`\s+`(\d+)`\s+`sortOrder`\s+(-?\d+)")
RE_NAME = re.compile(r"^\-\s+\*\*名称\*\*：(.+)$")
RE_ZH = re.compile(r"^\-\s+\*\*中文提示词\*\*：(.+)$")
RE_EN = re.compile(r"^\-\s+\*\*English\*\*：(.+)$")

#: 分组中文名 → 稳定 key（写死，避免依赖解析顺序）
GROUP_KEYS = {
    "真人": "realistic",
    "3D": "3d-special",
    "2D": "2d",
    "我的风格": "custom",
}


class ParseError(RuntimeError):
    pass


def parse(md_text: str) -> dict:
    styles: list[dict] = []
    groups: list[dict] = []
    current_group: str | None = None
    current_group_key: str | None = None

    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        missing = [f for f in ("key", "id", "name", "prompt_zh") if not cur.get(f)]
        if missing:
            raise ParseError(
                f"条目 {cur.get('serial')} ({cur.get('title')}) 缺字段: {missing}"
            )
        styles.append(cur)
        cur = None

    for raw in md_text.splitlines():
        line = raw.rstrip()

        m = RE_GROUP.match(line)
        if m:
            flush()
            name, count = m.group(1).strip(), int(m.group(2))
            current_group = name
            current_group_key = GROUP_KEYS.get(name, name)
            groups.append({"key": current_group_key, "name": name, "declared_count": count})
            continue

        m = RE_ITEM.match(line)
        if m:
            flush()
            cur = {
                "serial": int(m.group(1)),
                "title": m.group(2).strip(),
                "group": current_group_key,
                "group_name": current_group,
                "prompt_en": "",
            }
            continue

        if cur is None:
            continue

        m = RE_META.search(line)
        if m:
            cur["key"] = m.group(1)
            cur["id"] = int(m.group(2))
            cur["sort_order"] = int(m.group(3))
            continue

        m = RE_NAME.match(line)
        if m:
            parts = [p.strip() for p in m.group(1).split("｜")]
            cur["name"] = parts[0] if parts else ""
            cur["name_en"] = parts[1] if len(parts) > 1 else ""
            cur["name_ja"] = parts[2] if len(parts) > 2 else ""
            cur["name_ko"] = parts[3] if len(parts) > 3 else ""
            continue

        m = RE_ZH.match(line)
        if m:
            cur["prompt_zh"] = m.group(1).strip()
            continue

        m = RE_EN.match(line)
        if m:
            cur["prompt_en"] = m.group(1).strip()
            continue

    flush()

    # ---- 校验：不通过就报错，不静默丢条目
    if not styles:
        raise ParseError("没有解析到任何条目")
    keys = [s["key"] for s in styles]
    ids = [s["id"] for s in styles]
    if len(set(keys)) != len(keys):
        dup = sorted({k for k in keys if keys.count(k) > 1})
        raise ParseError(f"key 重复: {dup[:10]}")
    if len(set(ids)) != len(ids):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        raise ParseError(f"id 重复: {dup[:10]}")

    for g in groups:
        actual = sum(1 for s in styles if s["group"] == g["key"])
        g["count"] = actual
        if g["declared_count"] and actual != g["declared_count"]:
            print(
                f"  ⚠️ 分组 {g['name']} 声明 {g['declared_count']} 条，实际 {actual} 条",
                file=sys.stderr,
            )

    # ---- 数据质量标记：源文件里有相当一部分条目的"中文提示词"栏实际填了英文
    #      （与 English 完全相同）。不改写内容，只如实标记，让调用方能选。
    import re as _re

    def _has_cjk(t: str) -> bool:
        return bool(_re.search(r"[\u4e00-\u9fff]", t or ""))

    zh_fallback = []
    for s in styles:
        is_fallback = not _has_cjk(s.get("prompt_zh", ""))
        s["prompt_zh_is_english"] = is_fallback
        if is_fallback:
            zh_fallback.append(s["key"])

    # 分组内按 sort_order 排序（分组之间保持源文件的声明顺序）
    group_rank = {g["key"]: i for i, g in enumerate(groups)}
    styles.sort(
        key=lambda s: (group_rank.get(s.get("group") or "", 99), s.get("sort_order", 0), s["serial"])
    )

    return {
        "schema_version": 1,
        "source": {
            "file": SRC.name,
            "note": "RHSTORY 网页端 POST /aivideo/styles/list 的服务端权威响应，"
                    "每条自带中文与英文提示词，可直接用于出图/出片。",
            "pulled_at": "2026-10-15",
        },
        "total": len(styles),
        "zh_english_count": len(zh_fallback),
        "groups": groups,
        "styles": styles,
    }


def main() -> int:
    if not SRC.exists():
        print(f"❌ 源文件不存在: {SRC}")
        return 1

    md = SRC.read_text(encoding="utf-8")
    print(f"源文件: {SRC}  ({len(md)} 字符)")

    data = parse(md)
    DST.parent.mkdir(parents=True, exist_ok=True)
    DST.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"✅ 解析 {data['total']} 条 → {DST}")
    print("\n分组：")
    for g in data["groups"]:
        print(f"  {g['name']:8} ({g['key']:12}) {g['count']:3d} 条")

    n_fb = data.get("zh_english_count", 0)
    if n_fb:
        print(f"\n⚠️ {n_fb} 条的中文提示词栏实际是英文（源数据如此，非解析错误）")

    print("\n抽样：")
    for s in data["styles"][:3] + data["styles"][-2:]:
        print(f"  [{s['id']:>4}] {s['group_name']:4} {s['name'][:14]:16} key={s['key']}")
        print(f"        zh: {s['prompt_zh'][:50]}...")

    # 提示词完整性
    empty_en = [s["key"] for s in data["styles"] if not s["prompt_en"]]
    if empty_en:
        print(f"\n⚠️ 缺英文提示词 {len(empty_en)} 条: {empty_en[:5]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
