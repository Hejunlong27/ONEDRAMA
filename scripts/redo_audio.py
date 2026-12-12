"""复用已有分镜图，只重做配音 + 渲染。

## 为什么需要

出图占整条链 6 分钟里的 90%（17 镜 × 并联 6）。而调**情绪 / 语速 / 停顿**
根本不需要重新出图 —— 画面没变，只换声音。

这个脚本就是"改音不改画"的快速通道：

    已有 images/  →  逐镜 TTS（带表演提示） →  裁静音 + 电平对齐
                  →  时间线 →  渲染 →  质量门

## 用法

    IDX_WORK="C:/idx-shot6" ./.venv/Scripts/python.exe scripts/redo_audio.py

约 3 分钟出片（TTS ~2.5 分钟 + 渲染 30 s），比整链快 4 倍。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core import paths
from autodrama.core.paths import work_dir
from autodrama.providers.tts.base import EmotionSpec, TTSRequest
from autodrama.providers.tts.indextts import IndexTTS25Provider
from autodrama.render.ffmpeg import RenderProfile, ensure_ffmpeg_available
from autodrama.render.pipeline import render_timeline
from autodrama.services.audio_post import trim_clip
from autodrama.services.media_probe import probe
from autodrama.services.timeline import (
    AudioClip, Motion, PadPolicy, Shot, compile_timeline,
)

PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
WORK = work_dir()
REF_AUDIO = paths.REF_AUDIO
TTS_URL = "http://127.0.0.1:9880"
FFMPEG = "ffmpeg"
GAP = 0.03
PROFILE = RenderProfile(width=1920, height=1080, fps=24, crf=23, preset="veryfast")


def emotion_for(importance: float, hint: str) -> EmotionSpec | None:
    """表演提示优先，走 QwenEmotion；没有才退回粗粒度向量。"""
    if hint:
        # label="neutral" 不在 _EMOTION_VECTORS 里 → provider 只发 emo_text，
        # 交给 QwenEmotion 解析，不与固定 8 维向量互相覆盖
        return EmotionSpec(label="neutral", text_hint=hint)
    if importance >= 0.70:
        return EmotionSpec(label="tense", intensity=0.55)
    if importance >= 0.60:
        return EmotionSpec(label="calm", intensity=0.4)
    return None


def main() -> int:
    if not ensure_ffmpeg_available(FFMPEG).get("available"):
        print("❌ ffmpeg 不可用")
        return 1

    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    img_dir = WORK / "images"
    raw_dir = WORK / "audio"
    clean_dir = WORK / "audio_clean"
    for d in (raw_dir, clean_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 已有分镜图 → shot_id
    imgs: dict[str, Path] = {}
    for p in sorted(img_dir.glob("*.png")):
        sid = p.stem.rsplit("_", 1)[0]
        imgs.setdefault(sid, p)
    if not imgs:
        print(f"❌ 没有分镜图: {img_dir}")
        return 1

    meta: dict[str, dict] = {}
    order: list[str] = []
    for ch in pkg["chapters"]:
        for sc in ch["scenes"]:
            for sh in sc.get("shots") or []:
                sid = sh["shot_id"]
                meta[sid] = sh
                order.append(sid)

    tts = IndexTTS25Provider(base_url=TTS_URL)
    health = tts.health_check()
    print(f"TTS: {'✅' if health.get('ready') else '❌'}")
    if not health.get("ready"):
        print(f"  {health.get('reasons')}")
        return 1

    print(f"\n=== 重做配音（{len(order)} 镜，带表演提示）===")
    t0 = time.time()
    clips: dict[str, AudioClip] = {}
    shots: list[Shot] = []
    ok = fail = 0
    trimmed_total = 0.0

    for i, sid in enumerate(order):
        img = imgs.get(sid)
        m = meta[sid]
        if img is None:
            print(f"  ⚠️ 缺图，跳过 {sid}")
            continue

        text = str(m.get("narration") or "").strip()
        hint = str(m.get("emotion") or "").strip()
        raw = raw_dir / f"{sid}.wav"
        st = time.time()
        try:
            res = tts.synthesize(
                TTSRequest(
                    text=text, voice_id=str(REF_AUDIO), lang="ZH",
                    emotion=emotion_for(float(m.get("importance", 0.5)), hint),
                ),
                raw,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  ❌ {sid} {type(exc).__name__}: {exc}")
            fail += 1
            continue
        if not res.ok:
            print(f"  ❌ {sid} {res.error_message}")
            fail += 1
            continue

        clean = clean_dir / f"{sid}.wav"
        ti = trim_clip(raw, clean)
        use_path = clean if ti.ok else raw
        use_dur = ti.new_seconds if ti.ok else (res.duration_seconds or 0.0)
        trimmed_total += ti.trimmed_seconds if ti.ok else 0.0
        if not use_dur:
            fail += 1
            continue

        aid = f"a_{sid}"
        clips[aid] = AudioClip(audio_id=aid, file_path=use_path,
                               duration_seconds=use_dur, text=text)
        pacing = str(m.get("pacing") or "normal")
        motion = (Motion.NONE if pacing in ("hook", "fast")
                  else (Motion.KEN_BURNS_IN if i % 2 == 0 else Motion.PAN_LEFT))
        shots.append(Shot(shot_id=sid, image_path=img, audio_ids=[aid],
                          motion=motion, pacing=pacing))
        ok += 1
        tag = f"  「{hint[:18]}」" if hint else ""
        print(f"  [{i+1:2}/{len(order)}] ✅ {sid:22} {use_dur:5.2f}s "
              f"{time.time()-st:5.1f}s{tag}", flush=True)

    print(f"\n配音 {ok} 段成功 / {fail} 失败，裁剪静音 {trimmed_total:.2f}s，"
          f"耗时 {time.time()-t0:.1f}s")
    if not shots:
        return 2

    print("\n=== 时间线 → 渲染 ===")
    tl = compile_timeline(shots, clips, fps=PROFILE.fps,
                          width=PROFILE.width, height=PROFILE.height,
                          pad_policy=PadPolicy.SILENCE, min_shot_seconds=0.5,
                          gap_seconds=GAP)
    s = tl.summary()
    print(f"  {s['items']} 镜 / {s['total_duration_seconds']}s / "
          f"平均 {s['total_duration_seconds']/max(1,s['items']):.2f}s")

    out = WORK / "sample_cut.mp4"
    t1 = time.time()
    rep = render_timeline(tl, out, work_dir=WORK / "render", profile=PROFILE,
                          burn_subtitles=True, reuse_existing_segments=False,
                          ffmpeg_bin=FFMPEG)
    print(f"  ok={rep.ok} 字幕 {rep.subtitle_count} 条 失败阶段={rep.failed_stage} "
          f"{time.time()-t1:.1f}s")
    if not rep.ok:
        print(f"  错误: {rep.error}")
        return 3
    q = rep.quality
    for c in (q.checks if q else []):
        print(f"  {'✅' if c.ok else '❌'} {c.name:30s} {c.detail}")
    print(f"\n成片: {out}")
    return 0 if (q and q.passed) else 4


if __name__ == "__main__":
    raise SystemExit(main())
