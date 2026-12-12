"""画风库单测。

重点不是"能不能查"，而是：
  1. 306 条是否完整解析（少一条就可能出图风格对不上）
  2. **语言回退是否如实**（137 条的中文栏是英文，不能假装是中文）
  3. 拼装顺序是否把画风放在前面（模型对开头风格词更敏感）
"""

from __future__ import annotations

import pytest

from autodrama.services.style_library import (
    DEFAULT_STYLE_KEY,
    StyleLibrary,
    StyleNotFound,
    load_library,
)


@pytest.fixture(scope="module")
def lib() -> StyleLibrary:
    return load_library()


# --------------------------------------------------------------------- 完整性


def test_total_matches_source(lib: StyleLibrary):
    assert len(lib) == 306
    assert lib.total == 306


def test_groups_are_complete(lib: StyleLibrary):
    counts = {g["key"]: g["count"] for g in lib.groups}
    assert counts["realistic"] == 86
    assert counts["3d-special"] == 63
    assert counts["2d"] == 157
    assert sum(counts.values()) == 306


def test_every_style_has_required_fields(lib: StyleLibrary):
    for s in lib.styles:
        assert s.key, f"id={s.id} 缺 key"
        assert s.name, f"key={s.key} 缺名称"
        assert s.prompt_zh or s.prompt_en, f"key={s.key} 两个提示词都空"


def test_keys_and_ids_are_unique(lib: StyleLibrary):
    keys = [s.key for s in lib.styles]
    ids = [s.id for s in lib.styles]
    assert len(set(keys)) == len(keys)
    assert len(set(ids)) == len(ids)


# --------------------------------------------------------------------- 查询


def test_get_by_key(lib: StyleLibrary):
    s = lib.get("cel-shading")
    assert s.name == "日式赛璐璐"
    assert s.group == "2d"


def test_get_by_id(lib: StyleLibrary):
    s = lib.get(101)
    assert s.key == "cinematic"


def test_get_missing_raises_with_hint(lib: StyleLibrary):
    with pytest.raises(StyleNotFound, match="没有这个画风"):
        lib.get("no-such-style")


def test_maybe_returns_none_for_missing(lib: StyleLibrary):
    assert lib.maybe("no-such-style") is None
    assert lib.maybe(None) is None
    assert lib.maybe("") is None
    assert lib.maybe("cinematic") is not None


def test_in_group_accepts_key_or_chinese_name(lib: StyleLibrary):
    by_key = lib.in_group("2d")
    by_name = lib.in_group("2D")
    assert len(by_key) == 157
    assert len(by_key) == len(by_name)


def test_search_by_key_fragment(lib: StyleLibrary):
    hits = lib.search("cyber", limit=5)
    assert hits
    assert all("cyber" in s.key.lower() or "cyber" in s.prompt_en.lower() for s in hits)


def test_search_by_chinese_name(lib: StyleLibrary):
    hits = lib.search("水墨", limit=5)
    assert hits
    assert any("水墨" in s.name for s in hits)


def test_search_empty_returns_nothing(lib: StyleLibrary):
    assert lib.search("") == []
    assert lib.search("   ") == []


# --------------------------------------------------------------------- ★ 语言回退


def test_chinese_prompt_is_really_chinese(lib: StyleLibrary):
    text, actual = lib.get("cinematic").prompt("zh")
    assert actual == "zh"
    assert any("\u4e00" <= c <= "\u9fff" for c in text)


def test_english_only_entry_reports_actual_language(lib: StyleLibrary):
    """★ 请求中文但该条只有英文时，必须如实返回 'en'，不能假装是中文。"""
    fallback = [s for s in lib.styles if s.prompt_zh_is_english]
    assert fallback, "应当存在中文缺失的条目"
    s = fallback[0]
    text, actual = s.prompt("zh")
    assert text, "不能返回空串"
    assert actual == "en", "必须如实告知实际语言"


def test_explicit_english_request(lib: StyleLibrary):
    text, actual = lib.get("cinematic").prompt("en")
    assert actual == "en"
    assert "cinematic" in text.lower() or "photoreal" in text.lower()


def test_fallback_count_is_reported(lib: StyleLibrary):
    assert lib.summary()["zh_english_fallback"] == 137


# --------------------------------------------------------------------- 拼装


def test_compose_puts_style_first(lib: StyleLibrary):
    """★ 画风必须在前面 —— 模型对开头的风格词更敏感。"""
    out = lib.compose("cel-shading", "女孩蹲在铁皮箱前")
    style_text = lib.get("cel-shading").prompt("zh")[0]
    assert out.startswith(style_text[:10])
    assert out.endswith("女孩蹲在铁皮箱前")


def test_compose_with_none_uses_default(lib: StyleLibrary):
    out = lib.compose(None, "主体")
    default_text = lib.get(DEFAULT_STYLE_KEY).prompt("zh")[0]
    assert out.startswith(default_text[:10])


def test_compose_handles_empty_subject(lib: StyleLibrary):
    out = lib.compose("cinematic", "")
    assert out.strip()


def test_prompt_for_default(lib: StyleLibrary):
    assert lib.prompt_for(None) == lib.get(DEFAULT_STYLE_KEY).prompt("zh")[0]


def test_list_keys_by_group(lib: StyleLibrary):
    keys = lib.list_keys(group="2d")
    assert len(keys) == 157
    assert "cel-shading" in keys


# --------------------------------------------------------------------- 与镜头规划集成


def test_planner_applies_style_prefix():
    from autodrama.services.story_engine.models import (
        Character, Location, Scene, StoryBible,
    )
    from autodrama.services.story_engine.planner import plan_shots

    bible = StoryBible(
        title="t",
        characters=[Character(character_id="c1", name="岑砚",
                              appearance={"hair": "黑"}, locked_traits=["义眼"])],
        locations=[Location(location_id="l1", name="天井",
                            lighting="漫射光", palette="青灰")],
    )
    scene = Scene(scene_id="s1", order_index=1, location_id="l1",
                  beats=["她蹲下，指尖压住曝光卡"], character_ids=["c1"])

    with_style = plan_shots(scene, bible, style_key="cel-shading")
    without = plan_shots(scene, bible)

    style_text = load_library().get("cel-shading").prompt("zh")[0]
    assert with_style[0].image_prompt.startswith(style_text[:10])
    assert not without[0].image_prompt.startswith(style_text[:10])


def test_planner_tolerates_unknown_style_key():
    """★ 画风 key 写错不应阻断镜头规划 —— 退化为无画风前缀。"""
    from autodrama.services.story_engine.models import (
        Character, Location, Scene, StoryBible,
    )
    from autodrama.services.story_engine.planner import plan_shots

    bible = StoryBible(
        title="t",
        characters=[Character(character_id="c1", name="A",
                              appearance={"hair": "黑"}, locked_traits=["x"])],
        locations=[Location(location_id="l1", name="L", lighting="光")],
    )
    scene = Scene(scene_id="s1", order_index=1, location_id="l1",
                  beats=["动作"], character_ids=["c1"])
    shots = plan_shots(scene, bible, style_key="no-such-style")
    assert shots
    assert shots[0].image_prompt
