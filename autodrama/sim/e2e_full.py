"""完整闭环：故事包 → 分段 TTS → 时间线 → 字幕 → MP4。

这是整条生产线第一次贯通：

    story_package.json（故事/章节/场景/镜头）
      → 场景旁白按镜头分配（shot_speech）
      → IndexTTS-2.5 逐段合成（HTTP 服务，实测时长）
      → 编译绝对时间轴（以实测音频为准）
      → 句级字幕
      → FFmpeg 渲染 MP4 + 质量门

所有时长都来自 ffprobe 实测，没有一处按字数估算。

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.e2e_full
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from autodrama.core import paths
from autodrama.core.paths import work_dir
from autodrama.providers.tts.base import EmotionSpec, TTSRequest
from autodrama.providers.tts.indextts import IndexTTS25Provider
from autodrama.render.ffmpeg import RenderProfile, ensure_ffmpeg_available
from autodrama.render.pipeline import render_timeline
from autodrama.services.media_probe import ProbeError, probe
from autodrama.services.shot_speech import allocation_stats, assign_text_to_shots
from autodrama.services.timeline import (
    AudioClip,
    Motion,
    PadPolicy,
    Shot,
    compile_timeline,
)

SEP = "=" * 76
PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
#: 输出必须落在纯 ASCII 路径（wetext/kaldifst 不支持中文路径）
WORK = paths.OUTPUT_ROOT / "experiments" / "full"
REF_AUDIO = paths.REF_AUDIO
TTS_URL = "http://127.0.0.1:9880"
FFMPEG = "ffmpeg"

PROFILE = RenderProfile(width=1920, height=1080, fps=24, crf=23, preset="veryfast")

#: 按叙事价值给情绪 —— 高价值镜头才用强情绪，避免全片情绪疲劳
def emotion_for(importance: float) -> EmotionSpec | None:
    if importance >= 0.70:
        return EmotionSpec(label="tense", intensity=0.55)
    if importance >= 0.60:
        return EmotionSpec(label="calm", intensity=0.4)
    return None


def _title(t: str) -> None:
    print(f"\n{SEP}\n{t}\n{SEP}")


def make_placeholder_image(path: Path, palette: str, index: int) -> Path:
    """生成占位分镜图。

    ⚠️ 这是**占位**，不是真实分镜。真实流程要接 Qwen-Image 工作流出图。
    用不同色调区分场景，便于肉眼确认镜头切换是否正确。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    colors = ["0x1b2a3a", "0x2a1b2a", "0x1b2a1b", "0x2a2418", "0x24182a"]
    c0 = palette or colors[index % len(colors)]
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
         "-i", f"gradients=s=1920x1080:c0={c0}:c1=0x0d0d12",
         "-frames:v", "1", str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


def make_silence(path: Path, seconds: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
         "-i", f"anullsrc=r=22050:cl=mono:d={seconds}",
         "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


def main() -> int:
    _title("0. 前置检查")
    ff = ensure_ffmpeg_available(FFMPEG)
    print(f"  ffmpeg: {'✅ ' + ff.get('version_line','')[:50] if ff.get('available') else '❌'}")
    if not PKG.exists():
        print(f"  ❌ 找不到故事包 {PKG}，请先跑 autodrama.sim.e2e_story")
        return 1
    if not REF_AUDIO.exists():
        print(f"  ❌ 参考音频缺失 {REF_AUDIO}")
        return 1

    provider = IndexTTS25Provider(base_url=TTS_URL)
    health = provider.health_check()
    print(f"  TTS 服务: {'✅ 就绪' if health['ready'] else '❌ 未就绪'}  {health.get('base_url')}")
    if not health["ready"]:
        for r in health["reasons"]:
            print(f"    · {r}")
        print("\n  请先启动: cd /c/idx-tts && ./.venv/Scripts/python.exe scripts/indextts_server.py")
        return 1

    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    print(f"  故事包: {pkg['summary']['title']}  "
          f"{pkg['summary']['chapters']}章/{pkg['summary']['scenes']}场景/{pkg['summary']['shots']}镜头")

    WORK.mkdir(parents=True, exist_ok=True)
    audio_dir = WORK / "audio"
    img_dir = WORK / "images"

    # ------------------------------------------------------------------ 1. 分配旁白
    _title("1. 场景旁白 → 镜头分配")
    plan: list[tuple[dict, list[dict], list]] = []  # (scene, shots, assignments)
    for ch in pkg["chapters"]:
        for sc in ch["scenes"]:
            shots = sc.get("shots") or []
            if not shots:
                continue
            assigns = assign_text_to_shots(sc.get("script_text", ""), [s["shot_id"] for s in shots])
            plan.append((sc, shots, assigns))
            st = allocation_stats(assigns)
            print(f"  {sc['id']:16s} 镜头{st['shots']:2d}  有旁白{st['with_narration']:2d}  "
                  f"纯画面{st['silent']:2d}  {st['total_chars']}字")

    total_shots = sum(len(s) for _, s, _ in plan)
    print(f"\n  合计 {total_shots} 个镜头待生产")

    # ------------------------------------------------------------------ 2. 逐段合成
    _title("2. 逐段 TTS 合成（IndexTTS-2.5，实测时长）")
    audio_map: dict[str, AudioClip] = {}
    shot_plans: list[Shot] = []
    failures: list[str] = []
    t_start = time.time()

    for si, (sc, shots, assigns) in enumerate(plan):
        for shot_meta, assign in zip(shots, assigns):
            sid = assign.shot_id
            img = make_placeholder_image(img_dir / f"{sid}.png", sc.get("palette", ""), si)

            if assign.is_silent:
                # 纯画面镜头也要有音轨 —— 否则时间线无法确定它的时长
                spath = make_silence(audio_dir / f"{sid}.wav", 3.0)
                info = probe(spath)
                audio_map[f"a_{sid}"] = AudioClip(
                    audio_id=f"a_{sid}", file_path=spath,
                    duration_seconds=info.duration_seconds, text="",
                )
                shot_plans.append(Shot(shot_id=sid, image_path=img,
                                       audio_ids=[f"a_{sid}"], motion=Motion.KEN_BURNS_IN))
                print(f"  · {sid}  纯画面  3.00s")
                continue

            out = audio_dir / f"{sid}.wav"
            emo = emotion_for(float(shot_meta.get("importance", 0.5)))
            try:
                res = provider.synthesize(
                    TTSRequest(
                        text=assign.text, voice_id=str(REF_AUDIO),
                        lang="ZH", emotion=emo, speed=1.0,
                    ),
                    out,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{sid}: {type(exc).__name__}: {exc}")
                print(f"  ❌ {sid}  {type(exc).__name__}")
                continue

            if not res.ok:
                failures.append(f"{sid}: {res.error_message}")
                print(f"  ❌ {sid}  {res.error_message}")
                continue

            audio_map[f"a_{sid}"] = AudioClip(
                audio_id=f"a_{sid}", file_path=out,
                duration_seconds=res.duration_seconds, text=assign.text,
            )
            shot_plans.append(Shot(
                shot_id=sid, image_path=img, audio_ids=[f"a_{sid}"],
                motion=Motion.KEN_BURNS_IN if si % 2 == 0 else Motion.PAN_LEFT,
            ))
            emo_tag = f"[{emo.label}]" if emo else "[neutral]"
            print(f"  ✅ {sid}  {res.duration_seconds:5.2f}s  {emo_tag}  {assign.text[:26]}")

    synth_s = time.time() - t_start
    print(f"\n  合成 {len(audio_map)} 段，用时 {synth_s:.1f}s，失败 {len(failures)} 段")
    for f in failures[:5]:
        print(f"    ❌ {f}")
    if not shot_plans:
        print("\n  ❌ 没有任何可用镜头，中止")
        return 2

    # ------------------------------------------------------------------ 3. 时间线
    _title("3. 编译绝对时间轴（以实测音频为准）")
    tl = compile_timeline(
        shot_plans, audio_map,
        fps=PROFILE.fps, width=PROFILE.width, height=PROFILE.height,
        pad_policy=PadPolicy.SILENCE, min_shot_seconds=0.5,
    )
    print(json.dumps(tl.summary(), ensure_ascii=False, indent=2))
    for w in tl.warnings[:6]:
        print(f"  ⚠️ {w}")

    # ------------------------------------------------------------------ 4. 渲染
    _title("4. 渲染（分段 → 拼接 → 字幕 → 混流 → 质量门）")
    out_mp4 = WORK / "auto_drama_cut01.mp4"
    report = render_timeline(
        tl, out_mp4,
        work_dir=WORK / "render",
        profile=PROFILE,
        burn_subtitles=True,
        reuse_existing_segments=False,
        ffmpeg_bin=FFMPEG,
    )
    print(f"  ok={report.ok}  段落={report.segments_rendered}  失败阶段={report.failed_stage}")
    if not report.ok:
        print(f"  错误: {report.error}")
        print(f"  最后命令: {report.commands[-1] if report.commands else '(无)'}")
        return 3

    q = report.quality
    assert q is not None
    for c in q.checks:
        mark = "✅" if c.ok else ("❌" if c.severity == "error" else "⚠️")
        print(f"  {mark} {c.name:30s} {c.detail}")
    print(f"\n  成片: {out_mp4}")
    print(f"  {json.dumps(q.media, ensure_ascii=False)}")
    print(f"  字幕: {report.subtitle_srt}")
    print(f"\n  质量门结论: {'通过' if q.passed else '不通过'}")

    # ------------------------------------------------------------------ 5. 汇总
    _title("5. 生产汇总")
    summary = {
        "source_package": str(PKG),
        "shots_planned": total_shots,
        "shots_produced": len(shot_plans),
        "segments_synthesized": len(audio_map),
        "tts_failures": failures,
        "tts_seconds": round(synth_s, 1),
        "timeline": tl.summary(),
        "output": str(out_mp4),
        "quality_passed": q.passed,
        "media": q.media,
    }
    (WORK / "production_report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:1200])
    print(f"\n  报告: {WORK / 'production_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
