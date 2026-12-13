"""分卷分析的行为测试。

不调用真实 LLM：用假流水线构造确定的产物，验证切分、合并、容错三条逻辑。
这些逻辑是全篇正确性的根 —— 合并错了，后面 1400 个镜头全瞎。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autodrama.services.story_engine.chunked import (
    Chunk,
    merge_chunks,
    run_chunked,
    split_source,
)
from autodrama.services.story_engine.llm_pipeline import StoryPackage
from autodrama.services.story_engine.models import Chapter, Character, Location, Scene, StoryBible
from autodrama.services.story_engine.planner import ShotPlan


# ---------------------------------------------------------------------- 切分


def test_short_source_is_one_chunk() -> None:
    chunks = split_source("只有一句话的短文。", max_chars=14000)
    assert len(chunks) == 1
    assert chunks[0].index == 1


def test_empty_source_yields_nothing() -> None:
    assert split_source("   \n\n ") == []


def test_split_prefers_chapter_headings() -> None:
    body = "".join(
        f"第{i}章 标题{i}\n\n" + ("他走进雨里。" * 600) + "\n\n" for i in range(1, 5)
    )
    chunks = split_source(body, max_chars=4000)
    assert len(chunks) >= 4
    for chunk in chunks:
        assert chunk.chars <= 4000, "每卷不得超过预算"
    # 切点优先落在章节标题上：至少有一卷从「第X章」开始
    assert any(c.text.lstrip().startswith("第") for c in chunks[1:]) or len(chunks) == 1


def test_split_by_paragraphs_when_no_headings() -> None:
    body = "\n\n".join("这是一个段落。" * 40 for _ in range(12))
    chunks = split_source(body, max_chars=3000)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.chars <= 3000


def test_giant_paragraph_is_split_by_sentence_not_dropped() -> None:
    """整段三万字、没有任何空行：必须切得开，且内容不丢。"""
    body = "他站在门口。" * 6000  # 约 3.6 万字，单段
    chunks = split_source(body, max_chars=4000)
    assert len(chunks) >= 8
    for chunk in chunks:
        assert chunk.chars <= 4000
    joined = "".join(c.text for c in chunks)
    assert joined.count("他站在门口") == 6000, "切分不能吞字"


def test_no_character_is_lost_across_chunks() -> None:
    body = "第一段内容。" * 3000
    chunks = split_source(body, max_chars=2500)
    assert "".join(c.text for c in chunks).replace("\n", "") == body.replace("\n", "")


# ---------------------------------------------------------------------- 合并


def _pkg(
    *,
    chunk_chars: list[str],
    characters: list[tuple[str, str]],
    locations: list[tuple[str, str]],
    shots_per_scene: int = 2,
    narration: str = "他抬头看了一眼。",
) -> StoryPackage:
    """构造一份可控的 StoryPackage：一章一场，场里若干镜头。"""
    char_objs = [
        Character(character_id=cid, name=name, appearance={"hair": "黑"}, voice_id="")
        for cid, name in characters
    ]
    loc_objs = [Location(location_id=lid, name=name) for lid, name in locations]
    chapter = Chapter(
        chapter_id="ch1",
        order_index=1,
        title="第1章",
        outline="",
        scenes=[
            Scene(
                scene_id="sc1",
                order_index=1,
                location_id=loc_objs[0].location_id,
                character_ids=[c.character_id for c in char_objs],
                script_text="剧本",
            )
        ],
    )
    shots = {
        "sc1": [
            ShotPlan(
                shot_id=f"shot_{i}",
                chapter_id="ch1",
                scene_id="sc1",
                order_index=i,
                narrative_purpose="推进",
                visual_content="雨夜",
                character_ids=[char_objs[0].character_id],
                location_id=loc_objs[0].location_id,
                narration=narration,
            )
            for i in range(1, shots_per_scene + 1)
        ]
    }
    return StoryPackage(
        bible=StoryBible(
            title="罗网",
            logline="黑卡",
            characters=char_objs,
            locations=loc_objs,
        ),
        chapters=[chapter],
        shots=shots,
        originality={"flags": [chunk_chars[0]]},
        llm_usage={"total_tokens": 100, "calls": 1},
    )


def _as_payload(pkg: StoryPackage) -> dict:
    from dataclasses import asdict

    return {
        "bible": asdict(pkg.bible),
        "chapters": [asdict(c) for c in pkg.chapters],
        "shots": {sid: [asdict(p) for p in plans] for sid, plans in pkg.shots.items()},
        "originality": pkg.originality,
        "llm_usage": pkg.llm_usage,
    }


def test_merge_keeps_reading_order_and_sequential_ids() -> None:
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    merged = merge_chunks([(1, p1), (2, p2)])

    assert [s["shot_id"] for s in merged["shots"]] == [
        "shot_0001",
        "shot_0002",
        "shot_0003",
        "shot_0004",
    ]
    assert [s["order_index"] for s in merged["shots"]] == [1, 2, 3, 4]
    assert len(merged["chapters"]) == 2
    # 两卷都叫「第1章」——合并后必须能区分
    titles = [c["title"] for c in merged["chapters"]]
    assert titles[0] != titles[1]
    assert titles[0].startswith("01")


def test_merge_dedupes_characters_by_name_not_id() -> None:
    """同一角色在两卷里 id 都是 c1，但合并依据是名字。"""
    p1 = _as_payload(
        _pkg(chunk_chars=["a"], characters=[("c1", "许凯文"), ("c2", "林默")], locations=[("l1", "医院")])
    )
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "林默")], locations=[("l1", "医院")]))
    merged = merge_chunks([(1, p1), (2, p2)])

    names = [c["name"] for c in merged["bible"]["characters"]]
    assert names.count("林默") == 1, "同名角色必须归并"
    assert set(names) == {"许凯文", "林默"}


def test_merge_unions_aliases_and_keeps_first_appearance() -> None:
    p1 = _pkg(chunk_chars=["a"], characters=[("c1", "许凯文")], locations=[("l1", "医院")])
    p1.bible.characters[0].aliases = ["老许"]
    p1.bible.characters[0].appearance = {"hair": "寸头"}
    p1.bible.characters[0].voice_id = "voice_a"
    p2 = _pkg(chunk_chars=["b"], characters=[("c1", "许凯文")], locations=[("l1", "医院")])
    p2.bible.characters[0].aliases = ["许哥"]
    p2.bible.characters[0].appearance = {"hair": "长发", "coat": "黑风衣"}
    p2.bible.characters[0].voice_id = "voice_b"

    merged = merge_chunks([(1, _as_payload(p1)), (2, _as_payload(p2))])
    char = merged["bible"]["characters"][0]
    assert char["aliases"] == ["老许", "许哥"]
    assert char["appearance"]["hair"] == "寸头", "后卷不能改前卷已定的外观"
    assert char["appearance"]["coat"] == "黑风衣", "前卷没有的字段由后卷补上"
    assert char["voice_id"] == "voice_a", "音色一旦定了不能变"


def test_merge_remaps_all_references() -> None:
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "林默")], locations=[("l1", "天台")]))
    merged = merge_chunks([(1, p1), (2, p2)])

    char_ids = {c["character_id"] for c in merged["bible"]["characters"]}
    loc_ids = {loc["location_id"] for loc in merged["bible"]["locations"]}
    chapter_ids = {c["chapter_id"] for c in merged["chapters"]}
    scene_ids = {sc["scene_id"] for c in merged["chapters"] for sc in c["scenes"]}

    for shot in merged["shots"]:
        assert shot["chapter_id"] in chapter_ids
        assert shot["scene_id"] in scene_ids
        assert shot["location_id"] in loc_ids
        assert all(cid in char_ids for cid in shot["character_ids"])
        assert shot["character_ids"], "角色引用不能被合并丢掉"


def test_merge_keeps_shots_from_undeclared_scene() -> None:
    """LLM 偶发漏登记场景：这些镜头不能丢，丢了等于少一段戏。"""
    payload = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    payload["shots"]["sc_ghost"] = [
        {
            "shot_id": "shot_9",
            "chapter_id": "ch1",
            "scene_id": "sc_ghost",
            "order_index": 9,
            "narrative_purpose": "",
            "visual_content": "空镜",
            "character_ids": ["c1"],
            "location_id": "l1",
        }
    ]
    merged = merge_chunks([(1, payload)])
    assert len(merged["shots"]) == 3
    assert any(s["scene_id"] == "sc_ghost" for s in merged["shots"])


def test_merge_sums_llm_usage() -> None:
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    merged = merge_chunks([(1, p1), (2, p2)])
    assert merged["llm_usage"]["total_tokens"] == 200
    assert merged["llm_usage"]["calls"] == 2


# ---------------------------------------------------------------------- 执行


def _novel(chars: int, *, seed: str = "") -> str:
    """生成互不相同的段落。

    为什么必须不同：`"他走进雨里。" * 3000` 每 3000 字切出来的卷**文本完全一样**，
    假流水线就分不清「这是重试」还是「这是下一卷」，用例会测到别的逻辑上去。
    """
    out: list[str] = []
    total = 0
    i = 0
    while total < chars:
        piece = f"第{i}段{seed}他走进雨里，地面倒映着招牌的冷光。\n\n"
        out.append(piece)
        total += len(piece)
        i += 1
    return "".join(out)


class FakePipeline:
    """可控的假流水线：记录调用、按需失败、返回确定的包。

    `fail_chunks` 按**卷序号**失败，不按调用次数 —— 重试也是同一卷，
    按调用次数计会让「第 1 卷重试一次」看起来像「第 2 卷也失败」。
    """

    def __init__(self, *, fail_chunks: set[int] | None = None, name_pool: list[str] | None = None):
        self.calls: list[dict] = []
        self.fail_chunks = fail_chunks or set()
        self.name_pool = name_pool or ["许凯文"]
        self._seq = 0
        self._last_text = ""

    def run(self, text: str, *, n_chapters: int = 3, context: str = ""):
        if text != self._last_text:
            self._last_text = text
            self._seq += 1
        self.calls.append({"text": text, "n_chapters": n_chapters, "context": context})
        if self._seq in self.fail_chunks:
            raise RuntimeError("模拟 LLM 超时")
        names = self.name_pool[: max(1, min(len(self.name_pool), 2))]
        return _pkg(
            chunk_chars=[text[:8]],
            characters=[(f"c{i + 1}", n) for i, n in enumerate(names)],
            locations=[("l1", "医院")],
        )


def test_run_chunked_processes_every_chunk() -> None:
    source = "第1章 起\n\n" + _novel(5000, seed="起") + "\n\n第2章 承\n\n" + _novel(5000, seed="承")
    pipeline = FakePipeline()
    result = run_chunked(pipeline, source, max_chars=3000, total_chapters=4)

    assert result.ok
    assert result.chunks == len(pipeline.calls)
    assert result.ok_chunks == result.chunks
    assert result.payload["shots"]


def test_run_chunked_passes_previous_tail_as_context() -> None:
    source = _novel(12000)
    pipeline = FakePipeline()
    run_chunked(pipeline, source, max_chars=3000, total_chapters=2)

    assert pipeline.calls[0]["context"] == "", "第一卷没有上文"
    later = [c for c in pipeline.calls[1:]]
    assert later and all(c["context"] for c in later), "后续卷必须带前情提要"


def test_run_chunked_survives_one_failed_chunk() -> None:
    """14 卷里第 2 卷超时，前面的结果必须保住。"""
    source = _novel(18000)
    pipeline = FakePipeline(fail_chunks={2})
    result = run_chunked(pipeline, source, max_chars=3000, total_chapters=3)

    assert result.ok
    assert result.failed_chunks == [2]
    assert result.ok_chunks == result.chunks - 1
    assert result.issues and "第 2 卷" in result.issues[0]


def test_run_chunked_fails_when_all_chunks_fail() -> None:
    source = _novel(12000)
    pipeline = FakePipeline(fail_chunks={1, 2, 3, 4, 5, 6, 7, 8})
    result = run_chunked(pipeline, source, max_chars=3000)
    assert not result.ok
    assert result.payload == {}


def test_run_chunked_respects_max_chunks() -> None:
    """超过卷数上限要停下来报错，而不是闷头烧钱。"""
    source = _novel(30000)
    result = run_chunked(FakePipeline(), source, max_chars=2000, max_chunks=2)
    assert not result.ok
    assert "超过上限" in result.issues[0]


def test_run_chunked_respects_deadline() -> None:
    source = _novel(24000)
    import time as _time

    class SlowPipeline(FakePipeline):
        def run(self, text, *, n_chapters=3, context=""):
            _time.sleep(0.02)
            return super().run(text, n_chapters=n_chapters, context=context)

    result = run_chunked(
        SlowPipeline(), source, max_chars=2000, total_chapters=4, deadline_seconds=0.01
    )
    # 到点前可能一卷都没跑完：此时应返回明确提示而不是空结果
    assert result.issues
    assert "墙钟上限" in result.issues[0] or not result.ok


def test_run_chunked_chapter_budget_is_shared_by_size() -> None:
    """章数按字数比例分：避免「每卷都 3 章」把节奏切碎。"""
    source = "第1章\n\n" + ("雨。" * 2500) + "\n\n第2章\n\n" + ("风。" * 700)
    pipeline = FakePipeline()
    run_chunked(pipeline, source, max_chars=3000, total_chapters=6)
    chapters = [c["n_chapters"] for c in pipeline.calls]
    assert sum(chapters) >= 4, "总章数应接近设定值"
    assert max(chapters) > min(chapters), "大卷应分到更多章"


def test_full_coverage_reported_when_all_chunks_succeed() -> None:
    source = _novel(12000)
    result = run_chunked(FakePipeline(), source, max_chars=3000)
    cov = result.payload["coverage"]
    assert cov["truncated"] is False
    assert cov["ratio"] == 1.0
    assert cov["chunks"] == result.chunks


def test_partial_coverage_reported_when_a_chunk_fails() -> None:
    source = _novel(18000)
    result = run_chunked(FakePipeline(fail_chunks={1}), source, max_chars=3000)
    cov = result.payload["coverage"]
    assert cov["truncated"] is True
    assert cov["ratio"] < 1.0


# ---------------------------------------------------------------------- 接线


def test_analyze_stage_switches_to_chunked_for_long_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """接线测试：原文超上限时，production.analyze 必须走分卷而不是只读开头。

    这一层的错最隐蔽 —— 分卷模块本身全绿，但 stage 里没接上，
    结果还是「只分析前 14000 字」，而日志一切正常。
    """
    from autodrama.core.zones import ZoneConfig
    from autodrama.services.production import ProjectState, StageContext, _stage_analyze

    slug = "long_novel"
    # zones 的约定：项目目录 = work_root/projects/<slug>
    project_dir = tmp_path / "projects" / slug
    (project_dir / "source").mkdir(parents=True)
    (project_dir / "source" / "text.md").write_text(_novel(40000), encoding="utf-8")

    zone = ZoneConfig(model_root=tmp_path / "models", work_root=tmp_path)
    state = ProjectState(slug=slug, title=slug, created_at=0.0, updated_at=0.0)
    ctx = StageContext(state=state, zone=zone, options={}, progress=lambda p, m: None)

    calls: list[dict] = []

    class _Pipeline:
        def __init__(self, llm, on_stage=None):
            pass

        def run(self, text, *, n_chapters=3, context="", embed_style=False):
            calls.append({"chars": len(text), "n_chapters": n_chapters, "context": context})
            return _pkg(
                chunk_chars=[text[:8]],
                characters=[("c1", "许凯文")],
                locations=[("l1", "医院")],
            )

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr("autodrama.providers.llm.client.LLMClient", lambda **kw: object())
    monkeypatch.setattr(
        "autodrama.services.story_engine.llm_pipeline.StoryPipeline", _Pipeline
    )

    summary = _stage_analyze(ctx)

    assert summary["chunked"] is True
    assert len(calls) > 1, "长文必须切成多卷"
    assert all(c["chars"] <= 14000 for c in calls), "每卷不得超过单次可读量"
    assert calls[1]["context"], "第 2 卷起必须带前情提要"

    story = json.loads((project_dir / "story" / "story.json").read_text(encoding="utf-8"))
    assert story["coverage"]["truncated"] is False
    assert story["coverage"]["ratio"] == 1.0
    assert len(story["shots"]) == len(calls) * 2
    assert story["chunk_meta"]["ok_chunks"] == len(calls)


def test_analyze_stage_stays_single_pass_for_short_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """短文不该被分卷：多卷会多花钱、多一次合并，收益为零。"""
    from autodrama.core.zones import ZoneConfig
    from autodrama.services.production import ProjectState, StageContext, _stage_analyze

    slug = "short"
    # zones 的约定：项目目录 = work_root/projects/<slug>
    project_dir = tmp_path / "projects" / slug
    (project_dir / "source").mkdir(parents=True)
    (project_dir / "source" / "text.md").write_text(_novel(6000), encoding="utf-8")

    zone = ZoneConfig(model_root=tmp_path / "models", work_root=tmp_path)
    state = ProjectState(slug=slug, title=slug, created_at=0.0, updated_at=0.0)
    ctx = StageContext(state=state, zone=zone, options={}, progress=lambda p, m: None)

    calls: list[int] = []

    class _Pipeline:
        def __init__(self, llm, on_stage=None):
            pass

        def run(self, text, *, n_chapters=3, context="", embed_style=False):
            calls.append(len(text))
            return _pkg(
                chunk_chars=[text[:8]],
                characters=[("c1", "许凯文")],
                locations=[("l1", "医院")],
            )

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr("autodrama.providers.llm.client.LLMClient", lambda **kw: object())
    monkeypatch.setattr(
        "autodrama.services.story_engine.llm_pipeline.StoryPipeline", _Pipeline
    )

    summary = _stage_analyze(ctx)
    assert summary["chunked"] is False
    assert calls == [6000] or len(calls) == 1


# ---------------------------------------------------------------------- 接线


def test_analyze_stage_switches_to_chunked_for_long_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """接线测试：原文超上限时，production.analyze 必须走分卷而不是只读开头。

    这一层的错最隐蔽 —— 分卷模块本身全绿，但 stage 里没接上，
    结果还是「只分析前 14000 字」，而日志一切正常。
    """
    from autodrama.core.zones import ZoneConfig
    from autodrama.services.production import ProjectState, StageContext, _stage_analyze

    slug = "long_novel"
    # zones 的约定：项目目录 = work_root/projects/<slug>
    project_dir = tmp_path / "projects" / slug
    (project_dir / "source").mkdir(parents=True)
    (project_dir / "source" / "text.md").write_text(_novel(40000), encoding="utf-8")

    zone = ZoneConfig(model_root=tmp_path / "models", work_root=tmp_path)
    state = ProjectState(slug=slug, title=slug, created_at=0.0, updated_at=0.0)
    ctx = StageContext(state=state, zone=zone, options={}, progress=lambda p, m: None)

    calls: list[dict] = []

    class _Pipeline:
        def __init__(self, llm, on_stage=None):
            pass

        def run(self, text, *, n_chapters=3, context="", embed_style=False):
            calls.append({"chars": len(text), "n_chapters": n_chapters, "context": context})
            return _pkg(
                chunk_chars=[text[:8]],
                characters=[("c1", "许凯文")],
                locations=[("l1", "医院")],
            )

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr("autodrama.providers.llm.client.LLMClient", lambda **kw: object())
    monkeypatch.setattr(
        "autodrama.services.story_engine.llm_pipeline.StoryPipeline", _Pipeline
    )

    summary = _stage_analyze(ctx)

    assert summary["chunked"] is True
    assert len(calls) > 1, "长文必须切成多卷"
    assert all(c["chars"] <= 14000 for c in calls), "每卷不得超过单次可读量"
    assert calls[1]["context"], "第 2 卷起必须带前情提要"

    story = json.loads((project_dir / "story" / "story.json").read_text(encoding="utf-8"))
    assert story["coverage"]["truncated"] is False
    assert story["coverage"]["ratio"] == 1.0
    assert len(story["shots"]) == len(calls) * 2
    assert story["chunk_meta"]["ok_chunks"] == len(calls)


def test_analyze_stage_stays_single_pass_for_short_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """短文不该被分卷：多卷会多花钱、多一次合并，收益为零。"""
    from autodrama.core.zones import ZoneConfig
    from autodrama.services.production import ProjectState, StageContext, _stage_analyze

    slug = "short"
    # zones 的约定：项目目录 = work_root/projects/<slug>
    project_dir = tmp_path / "projects" / slug
    (project_dir / "source").mkdir(parents=True)
    (project_dir / "source" / "text.md").write_text(_novel(6000), encoding="utf-8")

    zone = ZoneConfig(model_root=tmp_path / "models", work_root=tmp_path)
    state = ProjectState(slug=slug, title=slug, created_at=0.0, updated_at=0.0)
    ctx = StageContext(state=state, zone=zone, options={}, progress=lambda p, m: None)

    calls: list[int] = []

    class _Pipeline:
        def __init__(self, llm, on_stage=None):
            pass

        def run(self, text, *, n_chapters=3, context="", embed_style=False):
            calls.append(len(text))
            return _pkg(
                chunk_chars=[text[:8]],
                characters=[("c1", "许凯文")],
                locations=[("l1", "医院")],
            )

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr("autodrama.providers.llm.client.LLMClient", lambda **kw: object())
    monkeypatch.setattr(
        "autodrama.services.story_engine.llm_pipeline.StoryPipeline", _Pipeline
    )

    summary = _stage_analyze(ctx)
    assert summary["chunked"] is False
    assert calls == [6000] or len(calls) == 1


def test_cross_chunk_character_unified_by_original_name() -> None:
    """各卷 S2 会给同一人改成不同的原创名 —— 必须按 character_mapping 的
    「原名 → 新名」对齐，否则 6 个角色会膨胀成 42 个（10 万字实测结果）。

    对齐依据是**原名**（各卷 S1 从同一份原文抽出来，因而是稳定的），
    不是字形相似度 —— 猜名字相似是不可靠的，会把两个真人并成一个。
    """
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "何嘉棠")], locations=[("l1", "医院")]))
    p1["character_mapping"] = [{"from": "许凯文", "to": "何嘉棠", "changes": "改了姓"}]
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "苏晚棠")], locations=[("l1", "医院")]))
    p2["character_mapping"] = [{"from": "许凯文", "to": "苏晚棠", "changes": "改了姓名"}]

    merged = merge_chunks([(1, p1), (2, p2)])
    chars = merged["bible"]["characters"]

    assert len(chars) == 1, f"同一个人不该变成 {len(chars)} 个"
    assert chars[0]["name"] == "何嘉棠", "以首次出现的名字为准"
    assert "苏晚棠" in chars[0]["aliases"], "后一卷的名字应记进别名"

    # 所有镜头都必须指向同一个角色 id
    refs = {cid for shot in merged["shots"] for cid in shot["character_ids"]}
    assert refs == {chars[0]["character_id"]}


def test_unmapped_characters_stay_separate() -> None:
    """没有 mapping 时不能乱并 —— 宁可多一个角色，也不能把两个人并成一个。"""
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "许凯文")], locations=[("l1", "医院")]))
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "林默")], locations=[("l1", "医院")]))
    merged = merge_chunks([(1, p1), (2, p2)])
    assert len(merged["bible"]["characters"]) == 2


def test_mapping_does_not_merge_across_different_originals() -> None:
    """两个不同原名映射到同名新名时，仍应保持为两个人。"""
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "何嘉棠")], locations=[("l1", "医院")]))
    p1["character_mapping"] = [{"from": "许凯文", "to": "何嘉棠"}]
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "何嘉棠")], locations=[("l1", "医院")]))
    p2["character_mapping"] = [{"from": "陈九", "to": "何嘉棠"}]
    merged = merge_chunks([(1, p1), (2, p2)])
    assert len(merged["bible"]["characters"]) == 2, "同名但原名不同，是两个角色"


def test_cross_chunk_location_unified_by_original_name() -> None:
    """地点同样会各卷改名：医院 → 潮汐急救站 / 北堤海事急救站（实测 28 个）。"""
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "何嘉棠")], locations=[("l1", "潮汐急救站")]))
    p1["location_mapping"] = [{"from": "第七人民医院", "to": "潮汐急救站"}]
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "何嘉棠")], locations=[("l1", "北堤海事急救站")]))
    p2["location_mapping"] = [{"from": "第七人民医院", "to": "北堤海事急救站"}]

    merged = merge_chunks([(1, p1), (2, p2)])
    locs = merged["bible"]["locations"]
    assert len(locs) == 1, f"同一地点不该变成 {len(locs)} 个"
    assert locs[0]["name"] == "潮汐急救站"
    assert "北堤海事急救站" in locs[0]["aliases"]

    refs = {loc for shot in merged["shots"] for loc in [shot["location_id"]] if loc}
    assert refs == {locs[0]["location_id"]}


class _QuotaPipeline(FakePipeline):
    """第 2 卷开始报额度错误，验证不会再往后跑。"""

    def run(self, text, *, n_chapters=3, context=""):
        self._seq = getattr(self, "_seq", 0) + 1
        self.calls.append({"text": text, "n_chapters": n_chapters, "context": context})
        if self._seq >= 2:
            raise RuntimeError("HTTP 429: GoUsageLimitError usage limit reached (weekly)")
        return _pkg(
            chunk_chars=[text[:8]],
            characters=[("c1", "谢行舟")],
            locations=[("l1", "医院")],
        )


def test_quota_error_stops_the_run_immediately() -> None:
    """额度用尽时不该逐卷重试到天亮：后面每卷都会同样失败。"""
    source = _novel(24000)
    pipeline = _QuotaPipeline()
    result = run_chunked(pipeline, source, max_chars=3000, total_chapters=6)

    # 第 1 卷成功、第 2 卷撞额度 → 立即停，不再碰第 3 卷
    assert result.ok_chunks == 1
    assert len(pipeline.calls) <= 3, f"不该继续调用，实际调用 {len(pipeline.calls)} 次"
    assert any("额度" in i for i in result.issues)
    assert result.payload["shots"], "已完成的卷必须保住"


def test_placeholder_character_is_dropped() -> None:
    """模型把 schema 占位符当角色名回显时，别白生成一条音色。"""
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "PLACEHOLDER")], locations=[("l1", "医院")]))
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "谢行舟")], locations=[("l1", "医院")]))
    merged = merge_chunks([(1, p1), (2, p2)])
    names = [c["name"] for c in merged["bible"]["characters"]]
    assert "PLACEHOLDER" not in names
    assert names == ["谢行舟"]


class _QuotaPipeline(FakePipeline):
    """第 2 卷开始报额度错误，验证不会再往后跑。"""

    def run(self, text, *, n_chapters=3, context=""):
        self._seq = getattr(self, "_seq", 0) + 1
        self.calls.append({"text": text, "n_chapters": n_chapters, "context": context})
        if self._seq >= 2:
            raise RuntimeError("HTTP 429: GoUsageLimitError usage limit reached (weekly)")
        return _pkg(
            chunk_chars=[text[:8]],
            characters=[("c1", "谢行舟")],
            locations=[("l1", "医院")],
        )


def test_quota_error_stops_the_run_immediately() -> None:
    """额度用尽时不该逐卷重试到天亮：后面每卷都会同样失败。"""
    source = _novel(24000)
    pipeline = _QuotaPipeline()
    result = run_chunked(pipeline, source, max_chars=3000, total_chapters=6)

    # 第 1 卷成功、第 2 卷撞额度 → 立即停，不再碰第 3 卷
    assert result.ok_chunks == 1
    assert len(pipeline.calls) <= 3, f"不该继续调用，实际调用 {len(pipeline.calls)} 次"
    assert any("额度" in i for i in result.issues)
    assert result.payload["shots"], "已完成的卷必须保住"


def test_placeholder_character_is_dropped() -> None:
    """模型把 schema 占位符当角色名回显时，别白生成一条音色。"""
    p1 = _as_payload(_pkg(chunk_chars=["a"], characters=[("c1", "PLACEHOLDER")], locations=[("l1", "医院")]))
    p2 = _as_payload(_pkg(chunk_chars=["b"], characters=[("c1", "谢行舟")], locations=[("l1", "医院")]))
    merged = merge_chunks([(1, p1), (2, p2)])
    names = [c["name"] for c in merged["bible"]["characters"]]
    assert "PLACEHOLDER" not in names
    assert names == ["谢行舟"]
