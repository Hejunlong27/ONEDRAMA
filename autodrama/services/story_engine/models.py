"""故事引擎数据结构与结构校验（规范 §4.2 / §5.1）。

规范要求「对生成结果执行 JSON Schema 验证，失败时仅重做当前阶段」。
因此每个结构都提供 `validate()`，返回问题清单而不是抛异常 —— 便于
定位到底哪一章、哪一个镜头不合格并只重做那一段。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

# ---------------------------------------------------------------------- 校验结果


@dataclass(slots=True)
class ValidationIssue:
    path: str
    message: str
    severity: str = "error"  # error | warning

    def __str__(self) -> str:
        return f"[{self.severity}] {self.path}: {self.message}"


class StructureInvalid(ValueError):
    def __init__(self, issues: list[ValidationIssue]) -> None:
        self.issues = issues
        super().__init__(f"{len(issues)} structural issue(s): " + "; ".join(str(i) for i in issues[:5]))


def _need(condition: bool, path: str, message: str, out: list[ValidationIssue]) -> None:
    if not condition:
        out.append(ValidationIssue(path, message))


# ---------------------------------------------------------------------- 故事设定


@dataclass(slots=True)
class Character:
    """人物设定（规范 §10.1 character bible）。"""

    character_id: str
    name: str
    aliases: list[str] = field(default_factory=list)
    age_range: str = ""
    appearance: dict[str, str] = field(default_factory=dict)
    personality: str = ""
    speech_style: str = ""
    #: TTS 音色标识（IndexTTS-2.5 为参考音频或已注册音色）
    voice_id: str = ""
    reference_asset_ids: list[str] = field(default_factory=list)
    #: ★ 明令禁止改变的视觉特征 —— 这是防角色漂移的关键字段
    locked_traits: list[str] = field(default_factory=list)
    continuity_notes: str = ""

    def validate(self, path: str = "character") -> list[ValidationIssue]:
        out: list[ValidationIssue] = []
        _need(bool(self.character_id), path, "character_id 为空", out)
        _need(bool(self.name), path, "name 为空", out)
        _need(bool(self.appearance), f"{path}.appearance", "缺少外观设定，无法保证跨镜头一致性", out)
        _need(
            bool(self.locked_traits),
            f"{path}.locked_traits",
            "未声明不可变视觉特征，角色漂移风险高",
            out,
        )
        return out


@dataclass(slots=True)
class Location:
    """场景设定（规范 §10.2）。"""

    location_id: str
    name: str
    time_of_day: str = ""
    lighting: str = ""
    palette: str = ""
    layout: str = ""
    key_props: list[str] = field(default_factory=list)
    reference_asset_ids: list[str] = field(default_factory=list)

    def validate(self, path: str = "location") -> list[ValidationIssue]:
        out: list[ValidationIssue] = []
        _need(bool(self.location_id), path, "location_id 为空", out)
        _need(bool(self.name), path, "name 为空", out)
        _need(bool(self.lighting), f"{path}.lighting", "缺少光线设定，跨镜头色调易断裂", out)
        return out


@dataclass(slots=True)
class StoryBible:
    """全局故事设定。规范 §4.2 要求长篇必须维护它以防设定漂移。"""

    title: str
    logline: str = ""
    genre: str = ""
    themes: list[str] = field(default_factory=list)
    characters: list[Character] = field(default_factory=list)
    locations: list[Location] = field(default_factory=list)
    #: ★ 参考来源留档（规范 §18 第 8 条）。改编作品必须能回溯来源。
    source_note: str = ""
    #: 原创性自检结果（由 adaptation 模块产出）
    originality: dict[str, Any] = field(default_factory=dict)

    def character(self, character_id: str) -> Character | None:
        return next((c for c in self.characters if c.character_id == character_id), None)

    def location(self, location_id: str) -> Location | None:
        return next((l for l in self.locations if l.location_id == location_id), None)

    def validate(self) -> list[ValidationIssue]:
        out: list[ValidationIssue] = []
        _need(bool(self.title), "story.title", "title 为空", out)
        if not self.characters:
            out.append(ValidationIssue("story.characters", "没有任何人物设定", "error"))
        seen: set[str] = set()
        for i, c in enumerate(self.characters):
            out.extend(c.validate(f"story.characters[{i}]"))
            if c.character_id in seen:
                out.append(
                    ValidationIssue(
                        f"story.characters[{i}].character_id",
                        f"character_id 重复: {c.character_id}",
                    )
                )
            seen.add(c.character_id)
        for i, l in enumerate(self.locations):
            out.extend(l.validate(f"story.locations[{i}]"))
        return out


# ---------------------------------------------------------------------- 章节 / 场景


@dataclass(slots=True)
class Scene:
    scene_id: str
    order_index: int
    location_id: str
    #: 情节节点（beat）序列 —— 也是原创性自检的输入
    beats: list[str] = field(default_factory=list)
    script_text: str = ""
    #: ★ 逐镜头规格 [{visual, narration, pacing}] —— 解说漫剧的核心：
    #: 每个镜头自带解说词与节奏档位，而不是把一段文本再往镜头上分配
    shot_specs: list[dict] = field(default_factory=list)
    character_ids: list[str] = field(default_factory=list)
    #: 前置剧情摘要 —— 长篇防漂移的关键（规范 §4.2）
    continuity_context: str = ""
    status: str = "planned"

    def validate(self, path: str) -> list[ValidationIssue]:
        out: list[ValidationIssue] = []
        _need(bool(self.scene_id), path, "scene_id 为空", out)
        _need(bool(self.location_id), f"{path}.location_id", "未指定场景地点", out)
        _need(bool(self.beats), f"{path}.beats", "没有情节节点，无法拆镜头", out)
        _need(bool(self.character_ids), f"{path}.character_ids", "未指定出场角色", out)
        return out


@dataclass(slots=True)
class Chapter:
    chapter_id: str
    order_index: int
    title: str
    scenes: list[Scene] = field(default_factory=list)
    outline: str = ""
    status: str = "planned"

    def validate(self, path: str) -> list[ValidationIssue]:
        out: list[ValidationIssue] = []
        _need(bool(self.chapter_id), path, "chapter_id 为空", out)
        _need(bool(self.title), f"{path}.title", "title 为空", out)
        if not self.scenes:
            out.append(ValidationIssue(f"{path}.scenes", "章节没有任何场景", "error"))
        for i, s in enumerate(self.scenes):
            out.extend(s.validate(f"{path}.scenes[{i}]"))
        return out


def validate_story(chapters: Iterable[Chapter], bible: StoryBible) -> list[ValidationIssue]:
    """全篇校验。返回全部问题（不早退），便于一次性看到所有待修项。"""
    issues = list(bible.validate())
    chapters = list(chapters)
    if not chapters:
        issues.append(ValidationIssue("chapters", "没有任何章节", "error"))
        return issues

    for i, ch in enumerate(chapters):
        issues.extend(ch.validate(f"chapters[{i}]"))

    # 跨章引用完整性：场景引用的地点/人物必须存在于 story bible
    known_locs = {l.location_id for l in bible.locations}
    known_chars = {c.character_id for c in bible.characters}
    for i, ch in enumerate(chapters):
        for j, sc in enumerate(ch.scenes):
            p = f"chapters[{i}].scenes[{j}]"
            if sc.location_id not in known_locs:
                issues.append(ValidationIssue(f"{p}.location_id", f"未知地点引用: {sc.location_id}"))
            for cid in sc.character_ids:
                if cid not in known_chars:
                    issues.append(ValidationIssue(f"{p}.character_ids", f"未知角色引用: {cid}"))
    return issues


def assert_valid_story(chapters: Iterable[Chapter], bible: StoryBible) -> None:
    issues = [i for i in validate_story(chapters, bible) if i.severity == "error"]
    if issues:
        raise StructureInvalid(issues)
