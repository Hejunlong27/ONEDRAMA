"""角色参考图组的单元测试。

核心行为：**参考图决定构图**（i2i 会照抄参考图取景与姿态），所以
`for_shot(shot_size, pose)` 必须把镜头映射到构图匹配的那张参考图，
并且**任何情况下都要给出一张图，绝不返回 None 让整镜失败**。
"""

from __future__ import annotations

from pathlib import Path

from autodrama.services.character_refs import (
    DEFAULT_POSE,
    POSES_BY_SIZE,
    REF_FOR_SHOT_SIZE,
    REF_VARIANTS,
    RefImageSet,
    build_character_refs,
    variant_key,
)


class _FakeProvider:
    """假 provider：按 tag 落一个假文件，记录收到的提示词。"""

    def __init__(self, fail_tags: set[str] | None = None):
        self.prompts: dict[str, str] = {}
        self.fail_tags = fail_tags or set()

    def generate(self, prompt, out_dir, *, tag="", poll_seconds=0, record_credit=False):
        self.prompts[tag] = prompt
        path = Path(out_dir) / f"{tag}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG fake")

        class _R:
            ok = True
            images = [path]
            error = ""
            elapsed = 0.1

        if tag in self.fail_tags:
            _R.ok = False
            _R.images = []
            _R.error = "boom"
        return _R()


def _full_set() -> RefImageSet:
    return RefImageSet(refs={f"{s}|{p}": Path(f"{s}_{p}.png")
                             for s, poses in POSES_BY_SIZE.items() for p in poses})


# ------------------------------------------------------------ 变体表自洽性


def test_every_variant_key_is_well_formed():
    for size, pose in REF_VARIANTS:
        assert size in POSES_BY_SIZE, f"{size} 不在 POSES_BY_SIZE"
        assert pose in POSES_BY_SIZE[size], f"{size} 不该有姿势 {pose}"


def test_every_size_has_a_default_pose_variant():
    """★ 降级链依赖"每个景别都有默认姿势的参考图"，缺了会掉到中景。"""
    for size, poses in POSES_BY_SIZE.items():
        assert DEFAULT_POSE[size] in poses, f"{size} 的默认姿势不在可选姿势里"


def test_every_shot_size_maps_to_a_real_size():
    for shot_size, size in REF_FOR_SHOT_SIZE.items():
        assert size in POSES_BY_SIZE, f"{shot_size} → {size} 但该档不存在"


def test_close_ups_and_wide_shots_share_sizes():
    assert REF_FOR_SHOT_SIZE["特写"] == "大特写"
    assert REF_FOR_SHOT_SIZE["远景"] == "全景"


# ------------------------------------------------------------ key 归一


def test_variant_key_normalizes_unknown_pose():
    assert variant_key("中景", "不存在的姿势") == "中景|站姿"
    assert variant_key("近景", "") == "近景|正面"


def test_variant_key_maps_shot_size():
    assert variant_key("特写", "正面") == "大特写|正面"
    assert variant_key("远景", "站姿") == "全景|站姿"


# ------------------------------------------------------------ 选择与降级


def test_different_size_and_pose_pick_different_refs():
    """构图要变，前提就是不同 (景别,姿势) 拿到不同参考图。"""
    s = _full_set()
    picked = {
        s.for_shot("大特写", "正面"),
        s.for_shot("近景", "侧脸"),
        s.for_shot("中景", "蹲姿"),
        s.for_shot("全景", "走动"),
    }
    assert len(picked) == 4, picked


def test_exact_match_wins():
    s = _full_set()
    assert s.for_shot("中景", "蹲姿") == Path("中景_蹲姿.png")


def test_unsupported_pose_falls_back_to_default_of_same_size():
    """近景没有"蹲姿"，应退到近景默认姿势，而不是掉到别的景别。"""
    s = _full_set()
    assert s.for_shot("近景", "蹲姿") == Path("近景_正面.png")


def test_missing_pose_falls_back_within_same_size():
    s = RefImageSet(refs={"中景|伸手": Path("x.png")})
    assert s.for_shot("中景", "站姿") == Path("x.png"), "该档任意一张"


def test_missing_size_falls_back_to_medium():
    s = RefImageSet(refs={"中景|站姿": Path("m.png"), "近景|正面": Path("c.png")})
    assert s.for_shot("全景", "走动") == Path("m.png")


def test_fallback_is_never_none_when_any_ref_exists():
    """★ 只要有一张图就必须能返回 —— 返回 None 会让整个镜头失败。"""
    s = RefImageSet(refs={"大特写|正面": Path("only.png")})
    for size in POSES_BY_SIZE:
        for pose in POSES_BY_SIZE[size]:
            assert s.for_shot(size, pose) is not None


def test_empty_set_returns_none():
    assert RefImageSet().for_shot("中景", "站姿") is None
    assert RefImageSet().fallback() is None


# ------------------------------------------------------------ 生成


def test_build_refs_generates_all_variants(tmp_path: Path):
    p = _FakeProvider()
    refs = build_character_refs(
        p, character_prompt="苏砚：灰棕短发", style_text="日式赛璐璐",
        out_dir=tmp_path,
    )
    assert set(refs.refs) == {f"{s}|{q}" for s, q in REF_VARIANTS}
    assert len(refs.errors) == 0
    for prompt in p.prompts.values():
        assert "日式赛璐璐" in prompt and "苏砚" in prompt


def test_build_refs_survives_partial_failure(tmp_path: Path):
    """单张失败不该让整组消失 —— 靠剩余的图继续跑，且降级仍可用。"""
    p = _FakeProvider(fail_tags={"ref_全景_站姿_0", "ref_全景_站姿_1"})
    refs = build_character_refs(p, character_prompt="苏砚", out_dir=tmp_path)
    assert "全景|站姿" not in refs.refs
    assert "全景|站姿" in refs.errors
    assert len(refs.refs) == len(REF_VARIANTS) - 1
    # 要全景站姿时退到全景的其他姿势
    assert refs.for_shot("全景", "站姿") is not None


def test_build_refs_only_subset(tmp_path: Path):
    p = _FakeProvider()
    refs = build_character_refs(
        p, character_prompt="苏砚", out_dir=tmp_path,
        only={("近景", "正面"), ("中景", "蹲姿")},
    )
    assert set(refs.refs) == {"近景|正面", "中景|蹲姿"}
