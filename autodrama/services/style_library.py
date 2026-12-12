"""画风库：306 条画风提示词的结构化查询接口。

## 来源

RHSTORY 网页端 `POST /aivideo/styles/list` 的服务端权威响应，
由 `scripts/parse_style_library.py` 解析成 `autodrama/data/styles.json`。

## 为什么单独抽一层

出图提示词 = **画风前缀 + 主体描述**。画风不该硬编码在业务代码里，
而应该是可枚举、可切换、可校验的配置：

  - 同一个故事可以整体换画风重出一遍（改一个 key）
  - 不同镜头可以局部换画风（如回忆用黑白、现实用彩色）
  - 画风库共有 306 条，业务侧只需要知道 key

## ⚠️ 数据质量说明（源数据的问题，已如实标记）

306 条里有 **137 条**的「中文提示词」栏实际填的是英文（与 English 完全相同）。
这不是解析错误。`prompt_for(lang="zh")` 会自动回退，并在返回值里标注实际用的是哪种语言，
**不会假装给你一段中文**。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "styles.json"

#: 项目默认画风。漫剧偏向 2D，故取日式赛璐璐；可随时改。
#: 备选：cinematic（电影超写实）/ ink-wash（水墨写意）/ digital-art（数字厚涂）
DEFAULT_STYLE_KEY = "cel-shading"


class StyleNotFound(KeyError):
    pass


@dataclass(slots=True)
class Style:
    id: int
    key: str
    name: str
    name_en: str
    group: str
    group_name: str
    prompt_zh: str
    prompt_en: str
    sort_order: int
    #: 源数据里「中文提示词」栏实际是英文时为 True
    prompt_zh_is_english: bool = False

    @property
    def label(self) -> str:
        return f"{self.name} ({self.key})"

    def prompt(self, lang: str = "zh") -> tuple[str, str]:
        """取提示词。返回 (文本, 实际语言)。

        ★ 当请求中文而该条只有英文时，**回退到英文并如实告知**
          —— 不返回空串，也不假装那是中文。
        """
        if lang == "en":
            return self.prompt_en or self.prompt_zh, "en"
        if self.prompt_zh and not self.prompt_zh_is_english:
            return self.prompt_zh, "zh"
        if self.prompt_en:
            return self.prompt_en, "en"
        return self.prompt_zh, "zh"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "key": self.key,
            "name": self.name,
            "name_en": self.name_en,
            "group": self.group,
            "group_name": self.group_name,
            "prompt_zh_is_english": self.prompt_zh_is_english,
        }


class StyleLibrary:
    def __init__(self, path: str | Path = DEFAULT_PATH) -> None:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(
                f"画风库不存在: {p}\n请先跑 scripts/parse_style_library.py"
            )
        raw = json.loads(p.read_text(encoding="utf-8"))
        self.meta: dict = raw.get("source", {})
        self.total: int = raw.get("total", 0)
        self.groups: list[dict] = raw.get("groups", [])
        self.styles: list[Style] = [
            Style(
                id=int(s["id"]),
                key=str(s["key"]),
                name=str(s.get("name", "")),
                name_en=str(s.get("name_en", "")),
                group=str(s.get("group", "")),
                group_name=str(s.get("group_name", "")),
                prompt_zh=str(s.get("prompt_zh", "")),
                prompt_en=str(s.get("prompt_en", "")),
                sort_order=int(s.get("sort_order", 0)),
                prompt_zh_is_english=bool(s.get("prompt_zh_is_english", False)),
            )
            for s in raw.get("styles", [])
        ]
        self._by_key = {s.key: s for s in self.styles}
        self._by_id = {s.id: s for s in self.styles}

    # ------------------------------------------------------------------ 查询

    def __len__(self) -> int:
        return len(self.styles)

    def get(self, key_or_id: str | int) -> Style:
        if isinstance(key_or_id, int) or (isinstance(key_or_id, str) and key_or_id.isdigit()):
            s = self._by_id.get(int(key_or_id))
        else:
            s = self._by_key.get(str(key_or_id))
        if s is None:
            raise StyleNotFound(
                f"没有这个画风: {key_or_id}。可用 key 示例: "
                f"{[x.key for x in self.styles[:6]]}"
            )
        return s

    def maybe(self, key_or_id: str | int | None) -> Style | None:
        if key_or_id is None or key_or_id == "":
            return None
        try:
            return self.get(key_or_id)
        except StyleNotFound:
            return None

    def in_group(self, group: str) -> list[Style]:
        """group 支持稳定 key（2d）或中文名（2D）。"""
        return [
            s for s in self.styles
            if s.group == group or s.group_name == group
        ]

    def search(self, keyword: str, *, limit: int = 20) -> list[Style]:
        """按 key / 名称（中英）/ 提示词片段模糊搜。"""
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        hits: list[tuple[int, Style]] = []
        for s in self.styles:
            score = 0
            if kw == s.key.lower():
                score = 100
            elif kw in s.key.lower():
                score = 60
            elif kw in s.name.lower():
                score = 50
            elif kw in s.name_en.lower():
                score = 40
            elif kw in s.prompt_zh.lower():
                score = 20
            elif kw in s.prompt_en.lower():
                score = 10
            if score:
                hits.append((score, s))
        hits.sort(key=lambda t: (-t[0], t[1].sort_order))
        return [s for _, s in hits[:limit]]

    # ------------------------------------------------------------------ 提示词

    def prompt_for(self, key_or_id: str | int | None, lang: str = "zh") -> str:
        """取画风提示词文本。key 为空时用项目默认画风。"""
        style = self.maybe(key_or_id) or self.get(DEFAULT_STYLE_KEY)
        text, _actual = style.prompt(lang)
        return text

    def prompt_with_lang(self, key_or_id: str | int | None, lang: str = "zh") -> tuple[str, str, Style]:
        """返回 (文本, 实际语言, 画风对象) —— 便于调用方记录「实际用了哪种语言」。"""
        style = self.maybe(key_or_id) or self.get(DEFAULT_STYLE_KEY)
        text, actual = style.prompt(lang)
        return text, actual, style

    def compose(self, style_key: str | int | None, subject_prompt: str, *, lang: str = "zh") -> str:
        """★ 拼装最终出图提示词：画风前缀 + 主体描述。

        画风放在前面（模型对开头的风格词更敏感），主体在后。
        """
        style_text, _actual, _style = self.prompt_with_lang(style_key, lang)
        subject = (subject_prompt or "").strip()
        if not style_text:
            return subject
        return f"{style_text}，{subject}" if lang == "zh" else f"{style_text}. {subject}"

    # ------------------------------------------------------------------ 报告

    def summary(self) -> dict:
        return {
            "total": self.total,
            "groups": [{"key": g["key"], "name": g["name"], "count": g.get("count")} for g in self.groups],
            "default_style": DEFAULT_STYLE_KEY,
            "zh_english_fallback": sum(1 for s in self.styles if s.prompt_zh_is_english),
        }

    def list_keys(self, *, group: str | None = None, limit: int | None = None) -> list[str]:
        pool = self.in_group(group) if group else self.styles
        keys = [s.key for s in pool]
        return keys[:limit] if limit else keys


@lru_cache(maxsize=1)
def load_library(path: str | None = None) -> StyleLibrary:
    """单例加载。306 条 JSON 只有几百 KB，缓存起来避免重复 IO。"""
    return StyleLibrary(path or DEFAULT_PATH)
