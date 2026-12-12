"""样片生产：并发 6 路 i2i + 全自动质检。

流程：
    故事包 → 角色基准图（自动质检） → 并发 6 出 17 镜（自动质检+重试）
      → TTS 配音 → 时间线 → 字幕 → 渲染 → 质量门

**全程无人工**：画风从 306 条画风库取，角色设定从故事包取，
出图质量由 `qwen3-vl-plus` 自动把关，不合格自动重生成。

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.e2e_shot
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from autodrama.core import paths
from autodrama.core.paths import work_dir
from autodrama.core.config import Settings
from autodrama.providers.image.dreamina import DreaminaImageProvider
from autodrama.providers.tts.base import EmotionSpec, TTSRequest
from autodrama.providers.tts.indextts import IndexTTS25Provider
from autodrama.render.ffmpeg import RenderProfile, ensure_ffmpeg_available
from autodrama.render.pipeline import render_timeline
from autodrama.services.audio_post import trim_clip
from autodrama.services.character_refs import REF_VARIANTS, build_character_refs
from autodrama.services.image_batch import ShotImageTask, generate_shots_concurrent
from autodrama.services.image_qc import ImageQC
from autodrama.services.media_probe import probe
from autodrama.services.style_library import load_library
from autodrama.services.timeline import (
    AudioClip, Motion, PadPolicy, Shot, compile_timeline,
)

SEP = "=" * 76
PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
#: 输出目录可用 IDX_WORK 覆盖 —— 沙盒里批量删除会被拦，换目录比清理更快
WORK = work_dir()
REF_AUDIO = paths.REF_AUDIO
TTS_URL = "http://127.0.0.1:9880"
STYLE_FALLBACK = "cel-shading"
FFMPEG = "ffmpeg"
CONCURRENCY = 6

PROFILE = RenderProfile(width=1920, height=1080, fps=24, crf=23, preset="veryfast")


def _title(t: str) -> None:
    print(f"\n{SEP}\n{t}\n{SEP}", flush=True)


def emotion_for(importance: float, hint: str = "") -> EmotionSpec | None:
    """决定这一镜怎么演。

    ★ 表演提示（`hint`）优先 —— 剧本里每镜都写了「声音怎么演」，
      走 QwenEmotion 算情感向量，表现力远好于 8 维固定档位。

    label 用 "neutral"：它不在 `_EMOTION_VECTORS` 里，provider 会**只发 emo_text**，
    交给 QwenEmotion 解析，不与固定向量打架（两者同时发会互相覆盖）。
    """
    if hint:
        return EmotionSpec(label="neutral", text_hint=hint)
    # 兜底：剧本没给表演提示时，退回粗粒度档位
    if importance >= 0.70:
        return EmotionSpec(label="tense", intensity=0.55)
    if importance >= 0.60:
        return EmotionSpec(label="calm", intensity=0.4)
    return None


def main() -> int:
    _title("0. 前置检查")
    if not ensure_ffmpeg_available(FFMPEG).get("available"):
        print("  ❌ ffmpeg 不可用")
        return 1
    if not PKG.exists():
        print(f"  ❌ 故事包不存在: {PKG}")
        return 1

    s = Settings()
    if not s.llm_api_key:
        print("  ❌ 缺少 LLM_API_KEY（质检需要）")
        return 1
    llm_key = s.llm_api_key.get_secret_value()

    tts = IndexTTS25Provider(base_url=TTS_URL)
    th = tts.health_check()
    print(f"  TTS 服务: {'✅' if th['ready'] else '❌'}")
    if not th["ready"]:
        return 1

    img = DreaminaImageProvider()
    ih = img.health()
    print(f"  即梦: {'✅' if ih['ready'] else '❌'}  余额={ih.get('credit')}")
    if not ih["ready"]:
        return 1

    qc = ImageQC(s.llm_base_url, llm_key)
    lib = load_library()
    style_text = lib.get(STYLE_FALLBACK).prompt("zh")[0]
    print(f"  画风: {lib.get(STYLE_FALLBACK).label}")
    print(f"  质检: {qc.model}   并发: {CONCURRENCY}")

    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    bible = pkg.get("bible", {})
    chars = bible.get("characters", [])
    char_desc = ""
    if chars:
        c = chars[0]
        ap = c.get("appearance", {})
        # ★ 只取 appearance（发型/服装/体貌）。locked_traits 是行为与能力特征
        #   （"无法通过听觉接收突发威胁信号"），画不出来，写进提示词只是噪音。
        char_desc = f"{c['name']}，" + "，".join(str(v) for v in ap.values() if v)
    print(f"  角色: {char_desc[:80]}")
    print(f"  故事包: {pkg['summary']['title']}  {pkg['summary']['shots']} 镜头")

    WORK.mkdir(parents=True, exist_ok=True)
    img_dir, audio_dir = WORK / "images", WORK / "audio"
    #: 裁剪后的配音（去掉 TTS 自带的首尾静音）
    audio_clean = WORK / "audio_clean"
    img_dir.mkdir(exist_ok=True)
    audio_dir.mkdir(exist_ok=True)
    audio_clean.mkdir(exist_ok=True)

    report: dict = {"character": {}, "images": {}, "tts": {}, "render": {}}
    t_all = time.time()
    credit0 = img.credit()

    # ------------------------------------------------------------------ 1. 参考图组
    # ★ 不是一张基准图，而是**按景别一组**。
    #   参考图决定构图 —— 想让镜头有特写也有全景，就得给它对应取景的参考图。
    _title("1. 角色参考图组（按景别，自动质检）")

    t0 = time.time()
    refs = build_character_refs(
        img, character_prompt=char_desc, style_text=style_text,
        out_dir=img_dir / "refs", qc=qc, character_spec=char_desc, max_workers=4,
    )
    print(f"  耗时 {refs.wall_seconds:.1f}s  产出 {len(refs.refs)}/{len(REF_VARIANTS)} 张")
    for key, path in sorted(refs.refs.items()):
        err = refs.errors.get(key, "")
        print(f"    ✅ {key:12} {refs.timings.get(key, 0):5.1f}s"
              + (f"  ⚠️ {err[:56]}" if err else ""))
    for key, err in refs.errors.items():
        if key not in refs.refs:
            print(f"    ❌ {key:12} {err[:56]}")
    refs.dump(WORK / "character_refs.json")
    report["character"] = refs.to_dict()

    base_image = refs.fallback()
    if not base_image:
        print("  ❌ 参考图全部未产出")
        return 2
    print(f"  默认参考图: {base_image}")

    # ------------------------------------------------------------------ 2. 并发出图
    _title(f"2. 并发 {CONCURRENCY} 路出图（i2i + 按景别选参考图 + 自动质检）")

    # ★ 一镜一解说：S4 已按镜头产出 narration，这里**直接取用**，
    #   不再用文本分配器把整段旁白"摊"到镜头上 —— 那正是产生空镜的旧路径。
    tasks: list[ShotImageTask] = []
    meta: dict[str, dict] = {}
    for ch in pkg["chapters"]:
        for sc in ch["scenes"]:
            for sm in sc.get("shots") or []:
                sid = sm["shot_id"]
                narration = str(sm.get("narration") or "").strip()
                prompt = sm.get("image_prompt") or f"{style_text}，{char_desc}，{narration}"
                # 兜底：极端情况下提示词缺画风前缀，这里补上
                if style_text and style_text[:12] not in prompt:
                    prompt = f"{style_text}，{prompt}"
                shot_size = str(sm.get("shot_size") or "")
                pose = str(sm.get("pose") or "")
                tasks.append(ShotImageTask(
                    shot_id=sid, prompt=prompt, text=narration,
                    # ★ 按「景别 × 姿势」选参考图 —— 这一步决定该镜头的构图
                    ref_image=refs.for_shot(shot_size, pose),
                ))
                meta[sid] = {
                    "importance": float(sm.get("importance", 0.5)),
                    "pacing": str(sm.get("pacing") or "normal"),
                    "shot_size": shot_size,
                    "pose": pose,
                    "emotion": str(sm.get("emotion") or ""),
                    "silent": not narration,
                    "text": narration,
                }

    print(f"  共 {len(tasks)} 个镜头，并发 {CONCURRENCY}\n")
    t0 = time.time()

    def on_done(r, done, total):
        mark = "✅" if r.ok else "❌"
        qc_tag = "质检✓" if r.qc_passed else ("质检✗" if r.qc_reason else "未质检")
        print(f"  [{done:2}/{total}] {mark} {r.shot_id:24} {r.method:9} "
              f"{qc_tag:7} {r.elapsed:5.1f}s", flush=True)

    batch = generate_shots_concurrent(
        img, tasks, base_image=base_image, out_dir=img_dir, qc=qc,
        character_spec=char_desc, max_workers=CONCURRENCY, max_attempts=2,
        on_done=on_done,
    )
    img_elapsed = time.time() - t0
    print(f"\n  {json.dumps(batch.summary(), ensure_ascii=False, indent=2)}")
    report["images"] = {
        "summary": batch.summary(),
        "results": [r.to_dict() for r in batch.results],
        "qc": qc.summary(),
    }

    # ------------------------------------------------------------------ 3. 配音
    _title("3. TTS 配音")
    audio_map: dict[str, AudioClip] = {}
    shot_plans: list[Shot] = []
    tts_ok = tts_fail = 0
    trimmed_total: list[float] = []
    for i, r in enumerate(batch.results):
        if not r.path:
            continue
        sid = r.shot_id
        m = meta.get(sid, {})
        if m.get("silent"):
            sp = audio_dir / f"{sid}.wav"
            subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "anullsrc=r=22050:cl=mono:d=3.0", "-c:a", "pcm_s16le", str(sp)],
                check=True, capture_output=True, timeout=60,
            )
            info = probe(sp)
            audio_map[f"a_{sid}"] = AudioClip(audio_id=f"a_{sid}", file_path=sp,
                                              duration_seconds=info.duration_seconds, text="")
            tts_ok += 1
        else:
            ap = audio_dir / f"{sid}.wav"
            emo = emotion_for(m.get("importance", 0.5), m.get("emotion", ""))
            try:
                res = tts.synthesize(
                    TTSRequest(text=m.get("text", ""), voice_id=str(REF_AUDIO),
                               lang="ZH", emotion=emo), ap)
            except Exception as exc:  # noqa: BLE001
                tts_fail += 1
                print(f"  ❌ {sid} {type(exc).__name__}")
                continue
            if not res.ok:
                tts_fail += 1
                continue
            # ★ 裁掉 TTS 自带的首尾静音（实测每段 0.26–0.31s 头 + 0.34–0.37s 尾）。
            #   不裁的话 17 段会累积约 11 秒纯空白 —— 听感就是"断断续续"。
            #   同时把段级峰值对齐到 −3 dBFS，消除"一截响一截闷"。
            clean = audio_clean / f"{sid}.wav"
            ti = trim_clip(ap, clean)
            use_path = clean if ti.ok else ap
            use_dur = ti.new_seconds if ti.ok else res.duration_seconds
            audio_map[f"a_{sid}"] = AudioClip(audio_id=f"a_{sid}", file_path=use_path,
                                              duration_seconds=use_dur,
                                              text=m.get("text", ""))
            trimmed_total.append(ti.trimmed_seconds if ti.ok else 0.0)
            tts_ok += 1
        # ★ 节奏档位 → 运动策略：hook/fast 是快切，用**静态硬切**。
        #   2 秒内的推拉位移小到看不出来，反而多花渲染时间还发糊。
        pacing = str(m.get("pacing") or "normal")
        if pacing in ("hook", "fast"):
            motion = Motion.NONE
        else:
            motion = Motion.KEN_BURNS_IN if i % 2 == 0 else Motion.PAN_LEFT
        shot_plans.append(Shot(
            shot_id=sid, image_path=r.path, audio_ids=[f"a_{sid}"],
            motion=motion, pacing=pacing,
        ))
    print(f"  配音完成 {tts_ok} 段，失败 {tts_fail} 段"
          + (f"，裁剪静音 {sum(trimmed_total):.2f}s" if trimmed_total else ""))
    report["tts"] = {"ok": tts_ok, "failed": tts_fail,
                     "trimmed_seconds": round(sum(trimmed_total), 3)}

    if not shot_plans:
        print("  ❌ 无可渲染镜头")
        return 3

    # ------------------------------------------------------------------ 4. 渲染
    _title("4. 时间线 → 渲染 → 质量门")
    # 句间停顿：裁剪后由这里统一控制（约 30ms 头 + 95ms 尾 + 30ms 间隙）
    tl = compile_timeline(shot_plans, audio_map, fps=PROFILE.fps,
                          width=PROFILE.width, height=PROFILE.height,
                          pad_policy=PadPolicy.SILENCE, min_shot_seconds=0.5,
                          gap_seconds=0.03)
    print(json.dumps(tl.summary(), ensure_ascii=False, indent=2))

    out_mp4 = WORK / "sample_cut.mp4"
    rep = render_timeline(tl, out_mp4, work_dir=WORK / "render", profile=PROFILE,
                          burn_subtitles=True, reuse_existing_segments=False,
                          ffmpeg_bin=FFMPEG)
    print(f"  ok={rep.ok} 段落={rep.segments_rendered} 失败阶段={rep.failed_stage}")
    if not rep.ok:
        print(f"  错误: {rep.error}")
        return 4
    q = rep.quality
    assert q is not None
    for c in q.checks:
        print(f"  {'✅' if c.ok else '❌'} {c.name:30s} {c.detail}")
    report["render"] = {"ok": q.passed, "media": q.media,
                        "timeline": tl.summary(), "output": str(out_mp4)}

    # ------------------------------------------------------------------ 5. 汇总
    _title("5. 汇总")
    credit1 = img.credit()
    total = time.time() - t_all
    summary = {
        "title": pkg["summary"]["title"],
        "style": STYLE_FALLBACK,
        "shots": len(batch.results),
        "images": batch.summary(),
        "tts": report["tts"],
        "output": str(out_mp4),
        "quality_passed": q.passed,
        "media": q.media,
        "concurrency": CONCURRENCY,
        "image_seconds": round(img_elapsed, 1),
        "total_seconds": round(total, 1),
        "credit": {"before": credit0, "after": credit1,
                   "delta": (credit1 - credit0) if None not in (credit0, credit1) else None},
    }
    (WORK / "sample_report.json").write_text(
        json.dumps({**summary, "detail": report}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n  成片: {out_mp4}")
    print(f"  报告: {WORK / 'sample_report.json'}")
    return 0 if q.passed else 5


if __name__ == "__main__":
    raise SystemExit(main())
