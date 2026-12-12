"""端到端故事引擎演示：参考文本 → 原创故事 → 章节 → 场景 → 镜头。

真实调用 LLM，不做 mock。验证整条流水线可用，并展示：
  1. 原创化改编的**人物对照表 / 情节对照表**（人工核对改没改）
  2. 章节与场景结构
  3. 镜头规划与 15–25% 动态覆盖率分配
  4. 原创性自检报告

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.e2e_story
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from autodrama.core.config import Settings
from autodrama.providers.llm.client import LLMClient
from autodrama.services.story_engine.adaptation import AdaptationIntensity, AdaptationPolicy
from autodrama.services.story_engine.llm_pipeline import StoryPipeline

SEP = "=" * 76
OUT = Path(__file__).resolve().parents[2] / "storage" / "story_demo"

#: 模拟「网上下载的无版权小说片段」。刻意写成典型网文口吻，
#: 用来检验改编层是否真的做了结构性重构（而不是换同义词）。
SOURCE_TEXT = """
夜色像打翻的墨汁，一点点吞没了整条长街。

林昭站在七楼的天台上，风把她的头发吹得乱七八糟。她手里攥着一张揉皱的纸条，
上面只有六个字：别去老档案馆。

她还是去了。

老档案馆在城西，是一栋灰扑扑的三层小楼。推开门的瞬间，灰尘在斜射进来的光柱里翻滚。
管理员是个戴老花镜的老头，头也不抬地说：「查什么？」

「三年前的火灾记录。」

老头的笔停住了。

他慢慢抬起头，隔着镜片打量她：「那场火，烧死了七个人。」

「我知道。」林昭把纸条拍在柜台上，「我哥哥是第八个。」

老头的脸色变了。他沉默了很久，才从抽屉里拿出一把锈迹斑斑的钥匙。

「地下室，第三排，左数第四个柜子。」他压低声音，「但你只有二十分钟。
过了三点，谁都不能待在那里面。」

林昭接过钥匙，才发现自己的手在抖。

地下室比上面冷得多。她在第三排找到那个柜子，锁孔周围有一圈暗红色的痕迹。

她打开柜门的一刹那，身后传来脚步声。

很轻，一步一步，踩在潮湿的水泥地上。
"""


def _title(t: str) -> None:
    print(f"\n{SEP}\n{t}\n{SEP}")


def main() -> int:
    settings = Settings()
    if not settings.llm_api_key:
        print("❌ .env 里没有 LLM_API_KEY，无法继续")
        return 1

    api_key = settings.llm_api_key.get_secret_value()
    llm = LLMClient(
        base_url=settings.llm_base_url,
        api_key=api_key,
        model=settings.llm_model,
        timeout_seconds=240,
        max_retries=3,
    )

    # ⚠️ 默认 MODERATE。LIGHT 只做表面改写，可识别性极高，是不建议的档位。
    policy = AdaptationPolicy(
        intensity=AdaptationIntensity.MODERATE,
        keep_motifs=("寻找真相", "秘密档案"),
    )

    def on_stage(stage: str, detail: str, extra: dict) -> None:
        tok = extra.get("tokens")
        print(f"  · {stage} {detail}" + (f"  [{tok} tokens]" if tok else ""))

    pipeline = StoryPipeline(llm, policy, on_stage=on_stage)

    _title("1. 流水线执行（真实 LLM 调用）")
    print(f"  模型: {settings.llm_model}   端点: {settings.llm_base_url}")
    print(f"  输入文本: {len(SOURCE_TEXT.strip())} 字\n")

    pkg = pipeline.run(
        SOURCE_TEXT,
        n_chapters=2,
        source_note="演示用模拟文本（非真实来源）",
        on_chapter_error="raise",
    )

    # ------------------------------------------------------------------ 2. 改编对照
    _title("2. ★ 改编对照表（人工核对改没改）")
    print("  人物映射：")
    for m in pkg.character_mapping:
        print(f"    {m.get('from','?'):8s} → {m.get('to','?'):8s}  变更: {m.get('changes','')}")

    print("\n  情节映射：")
    for b in pkg.beat_mapping:
        print(f"    [{b.get('change_type','?'):9s}] {b.get('from','')[:26]:28s} → {b.get('to','')[:30]}")

    # ------------------------------------------------------------------ 3. 结构
    _title("3. 章节 / 场景 / 镜头结构")
    for ch in pkg.chapters:
        print(f"  {ch.title}  ({len(ch.scenes)} 场景)")
        print(f"    梗概: {ch.outline[:80]}")
        for sc in ch.scenes:
            n = len(pkg.shots.get(sc.scene_id, []))
            print(f"    · {sc.scene_id}  {sc.location_id}  {len(sc.beats)} 个画面动作 → {n} 镜头")
            if sc.script_text:
                print(f"      旁白: {sc.script_text[:60]}")

    print(f"\n  {json.dumps(pkg.summary(), ensure_ascii=False, indent=2)}")

    # ------------------------------------------------------------------ 4. 镜头与覆盖率
    _title("4. 镜头策略分配（15–25% 约束）")
    if pkg.coverage:
        print(json.dumps(pkg.coverage.to_dict(), ensure_ascii=False, indent=2))
        print("\n  L3（生成式动态）镜头：")
        for sid in pkg.coverage.l3_shot_ids:
            for shots in pkg.shots.values():
                for s in shots:
                    if s.shot_id == sid:
                        print(f"    {sid}  价值={s.narrative_importance}  {s.narrative_purpose[:40]}")
        if pkg.coverage.notes:
            print("\n  提示：")
            for n in pkg.coverage.notes:
                print(f"    · {n}")

    # ------------------------------------------------------------------ 5. 原创性
    _title("5. ★ 原创性自检")
    o = pkg.originality
    print(f"  风险等级: {o.get('risk')}")
    print("  相似度信号：")
    for s in o.get("signals", []):
        flag = "⚠️ 超阈值" if s["exceeded"] else "✅"
        print(f"    {flag} {s['name']:26s} {s['value']:.4f}  (阈值 {s['threshold']})")
    if o.get("policy_warnings"):
        print("  策略告警：")
        for w in o["policy_warnings"]:
            print(f"    · {w}")
    print("  能力边界：")
    for l in o.get("limitations", []):
        print(f"    · {l}")

    # ------------------------------------------------------------------ 6. 校验
    _title("6. 结构校验与用量")
    errors = [i for i in pkg.issues if i.severity == "error"]
    print(f"  校验: {'✅ 通过' if not errors else f'❌ {len(errors)} 项错误'}")
    for i in errors[:10]:
        print(f"    {i}")
    print(f"\n  LLM 用量: {json.dumps(pkg.llm_usage, ensure_ascii=False)}")

    # ------------------------------------------------------------------ 落盘
    OUT.mkdir(parents=True, exist_ok=True)
    payload = {
        "summary": pkg.summary(),
        "bible": {
            "title": pkg.bible.title,
            "logline": pkg.bible.logline,
            "characters": [
                {
                    "id": c.character_id,
                    "name": c.name,
                    "locked_traits": c.locked_traits,
                    "appearance": c.appearance,
                }
                for c in pkg.bible.characters
            ],
            "locations": [
                {"id": l.location_id, "name": l.name, "lighting": l.lighting, "palette": l.palette}
                for l in pkg.bible.locations
            ],
        },
        "character_mapping": pkg.character_mapping,
        "beat_mapping": pkg.beat_mapping,
        "chapters": [
            {
                "id": ch.chapter_id,
                "title": ch.title,
                "outline": ch.outline,
                "scenes": [
                    {
                        "id": sc.scene_id,
                        "location_id": sc.location_id,
                        "beats": sc.beats,
                        "script_text": sc.script_text,
                        "character_ids": sc.character_ids,
                        "shots": [
                            {
                                "shot_id": s.shot_id,
                                # ★ purpose 存画面动作；narration 单独存解说词（配音用）
                                "purpose": s.narrative_purpose,
                                "narration": getattr(s, "narration", ""),
                                "pacing": getattr(s, "pacing", "normal"),
                                "shot_size": getattr(s, "shot_size", ""),
                                "camera": getattr(s, "camera", ""),
                                "pose": getattr(s, "pose", ""),
                                "emotion": getattr(s, "emotion", ""),
                                "strategy": s.strategy.value,
                                "importance": s.narrative_importance,
                                "image_prompt": s.image_prompt,
                                "duration_target_seconds": s.duration_target_seconds,
                            }
                            for s in pkg.shots.get(sc.scene_id, [])
                        ],
                    }
                    for sc in ch.scenes
                ],
            }
            for ch in pkg.chapters
        ],
        "coverage": pkg.coverage.to_dict() if pkg.coverage else None,
        "originality": pkg.originality,
        "llm_usage": pkg.llm_usage,
    }
    path = OUT / "story_package.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✅ 故事包已落盘: {path}")
    return 0 if pkg.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
