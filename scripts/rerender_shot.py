"""只重跑渲染：复用已产出的分镜图与配音，不重新出图、不重新配音。

用途：渲染阶段挂掉时（渲染是最容易因参数/内存出问题的一步），
不必重跑整条链（出图 228s + 配音 60s）—— 素材都在磁盘上。

节奏档位从故事包取，与 `e2e_shot.py` 的映射保持一致：
    hook / fast → 静态硬切（Motion.NONE）
    其余        → Ken Burns 推近 / 左移 交替

运行：
  IDX_WORK="C:/idx-shot2" ./.venv/Scripts/python.exe scripts/rerender_shot.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core import paths
from autodrama.core.paths import work_dir
from autodrama.render.ffmpeg import RenderProfile, ensure_ffmpeg_available
from autodrama.render.pipeline import render_timeline
from autodrama.services.audio_post import postprocess_dir
from autodrama.services.media_probe import probe
from autodrama.services.timeline import (
    AudioClip, Motion, PadPolicy, Shot, compile_timeline,
)

PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
WORK = work_dir()
FFMPEG = "ffmpeg"
PROFILE = RenderProfile(width=1920, height=1080, fps=24, crf=23, preset="veryfast")


def main() -> int:
    if not ensure_ffmpeg_available(FFMPEG).get("available"):
        print("❌ ffmpeg 不可用")
        return 1

    img_dir, raw_audio_dir = WORK / "images", WORK / "audio"
    # ★ 原始配音每段自带 0.26–0.31s 头静音 + 0.34–0.37s 尾静音，
    #   17 段拼起来 ≈ 11 秒纯空白 —— 这才是"断断续续"的真凶。
    #   这里先裁干净再用：句间停顿交给 timeline 的 gap_seconds 统一控制。
    audio_dir = WORK / "audio_clean"
    post = postprocess_dir(raw_audio_dir, audio_dir)
    ps = post.summary()
    print(f"配音后处理: {ps['ok']}/{ps['clips']} 段  "
          f"{ps['original_seconds']}s → {ps['new_seconds']}s "
          f"(裁掉 {ps['trimmed_seconds']}s，均 {ps['avg_trim_per_clip']}s/段)")
    post.dump(WORK / "audio_post_report.json")
    imgs = sorted(img_dir.glob("*.png"))
    if not imgs:
        print(f"❌ 无分镜图: {img_dir}")
        return 1

    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    pacing_by_shot: dict[str, str] = {}
    text_by_shot: dict[str, str] = {}
    for ch in pkg["chapters"]:
        for sc in ch["scenes"]:
            for sh in sc.get("shots") or []:
                sid = sh["shot_id"]
                pacing_by_shot[sid] = str(sh.get("pacing") or "normal")
                text_by_shot[sid] = str(sh.get("narration") or "")

    # 文件名形如 shot_ch01_sc01_0001_00.png → shot_id
    shot_ids = [p.stem.rsplit("_", 1)[0] for p in imgs]
    print(f"素材: {len(imgs)} 张图 · {len(list(audio_dir.glob('*.wav')))} 段音")
    print(f"镜头: {len(shot_ids)} 个")

    shots: list[Shot] = []
    clips: dict[str, AudioClip] = {}
    for i, (sid, img) in enumerate(zip(shot_ids, imgs)):
        wav = audio_dir / f"{sid}.wav"
        if not wav.exists():
            print(f"  ⚠️ 缺配音，跳过: {sid}")
            continue
        info = probe(wav)
        if not info.has_audio or not info.duration_seconds:
            print(f"  ⚠️ 音频无效，跳过: {sid}")
            continue
        aid = f"a_{sid}"
        # ★ 必须带 text：TimelineItem.subtitle_text 是 `" ".join(c.text ...)`，
        #   这里不传字幕文本，整片字幕就静默丢失（渲染还照样成功，
        #   质量门也查不出来 —— 曾经因此以为"字幕样式没生效"）。
        clips[aid] = AudioClip(
            audio_id=aid, file_path=wav,
            duration_seconds=info.duration_seconds,
            text=text_by_shot.get(sid, ""),
        )
        pacing = pacing_by_shot.get(sid, "normal")
        motion = (Motion.NONE if pacing in ("hook", "fast")
                  else (Motion.KEN_BURNS_IN if i % 2 == 0 else Motion.PAN_LEFT))
        shots.append(Shot(shot_id=sid, image_path=img, audio_ids=[aid],
                          motion=motion, pacing=pacing))

    # gap_seconds 是**裁剪后**的句间停顿。裁完保留 40ms 头 + 150ms 尾，
    # 再加 80ms → 实际句间约 155ms，接近真人解说的呼吸节奏。
    tl = compile_timeline(shots, clips, fps=PROFILE.fps,
                          width=PROFILE.width, height=PROFILE.height,
                          pad_policy=PadPolicy.SILENCE, min_shot_seconds=0.5,
                          gap_seconds=0.03)
    print(json.dumps(tl.summary(), ensure_ascii=False, indent=2))

    by_motion: dict[str, int] = {}
    for s in shots:
        by_motion[s.motion.value] = by_motion.get(s.motion.value, 0) + 1
    print(f"运动分布: {by_motion}")

    out = WORK / "sample_cut.mp4"
    t0 = time.time()
    rep = render_timeline(tl, out, work_dir=WORK / "render", profile=PROFILE,
                          burn_subtitles=True, reuse_existing_segments=False,
                          ffmpeg_bin=FFMPEG)
    print(f"\nok={rep.ok} 段落={rep.segments_rendered} 失败阶段={rep.failed_stage} "
          f"耗时={time.time()-t0:.1f}s")
    if not rep.ok:
        print(f"错误: {rep.error}")
        return 1

    q = rep.quality
    assert q is not None
    for c in q.checks:
        print(f"  {'✅' if c.ok else '❌'} {c.name:30s} {c.detail}")
    print(f"\n成片: {out}")
    return 0 if q.passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
