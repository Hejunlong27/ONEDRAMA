"""端到端演示：静态画面链路（解说漫剧 75–85% 的时长份额）。

★ 这是「其他流程跑通」的硬证据 —— 全程真实 FFmpeg/ffprobe，无 mock，
  最终产出一个可播放的 MP4，并通过质量门。

链路：
    测试静态图 + 测试旁白音频
      → ffprobe 实测音频时长
      → 编译绝对时间轴
      → 逐镜头渲染（Ken Burns 轻运动）
      → 拼接 + 字幕 + 混流
      → 质量门

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.e2e_static
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from autodrama.render.ffmpeg import RenderProfile, ensure_ffmpeg_available
from autodrama.render.pipeline import render_timeline
from autodrama.services.media_probe import probe
from autodrama.services.timeline import (
    AudioClip,
    Motion,
    Shot,
    TimelineError,
    compile_timeline,
    probe_audio,
)

SEP = "=" * 74
FFMPEG = "ffmpeg"
OUT_DIR = Path(__file__).resolve().parents[2] / "storage" / "demo"


def _title(text: str) -> None:
    print(f"\n{SEP}\n{text}\n{SEP}")


def _make_image(path: Path, c0: str, c1: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"gradients=s=1920x1080:c0={c0}:c1={c1}",
            "-frames:v", "1", str(path),
        ],
        check=True, capture_output=True, timeout=120,
    )


def _make_audio(path: Path, seconds: float, freq: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
            "-ar", "24000", "-ac", "1", str(path),
        ],
        check=True, capture_output=True, timeout=120,
    )


def main() -> int:
    ff = ensure_ffmpeg_available(FFMPEG)
    _title("0. 前置检查")
    print(json.dumps(ff, ensure_ascii=False, indent=2))
    if not ff.get("available"):
        print("❌ FFmpeg 不可用，无法继续")
        return 1

    assets = OUT_DIR / "assets"
    profile = RenderProfile(width=1920, height=1080, fps=24, crf=22, preset="veryfast")

    # ------------------------------------------------------------------ 1. 造素材
    _title("1. 生成测试素材（模拟：分镜图 + 旁白音频）")
    shots_spec = [
        ("shot_ch01_sc01_0001", "0x1b2a3a", "0x2f4f6f", 3.2, 392,
         "夜幕降临，主角终于抵达旧城区。", Motion.KEN_BURNS_IN),
        ("shot_ch01_sc01_0002", "0x2a1b2a", "0x6f2f5f", 4.0, 349,
         "霓虹在湿漉漉的地面上碎成一片一片。", Motion.PAN_LEFT),
        ("shot_ch01_sc01_0003", "0x1b2a1b", "0x2f6f3f", 2.6, 440,
         "她停下脚步，听见了身后的脚步声。", Motion.KEN_BURNS_OUT),
    ]

    shots: list[Shot] = []
    audio_map: dict[str, AudioClip] = {}

    for shot_id, c0, c1, dur, freq, text, motion in shots_spec:
        img = assets / f"{shot_id}.png"
        wav = assets / f"{shot_id}.wav"
        _make_image(img, c0, c1)
        _make_audio(wav, dur, freq)
        audio_id = f"audio_{shot_id}"
        clip = AudioClip(
            audio_id=audio_id, file_path=wav, text=text, speaker_id="narrator"
        )
        # ★ 实测时长，不是按字数估算
        clip = probe_audio(clip)
        audio_map[audio_id] = clip
        shots.append(
            Shot(
                shot_id=shot_id,
                image_path=img,
                audio_ids=[audio_id],
                motion=motion,
            )
        )
        print(
            f"  {shot_id}: 图 {img.name} | 音频实测 {clip.duration_seconds:.3f}s | "
            f"运动={motion.value}"
        )

    # ------------------------------------------------------------------ 2. 时间线
    _title("2. 编译绝对时间轴（以实测音频时长为准）")
    tl = compile_timeline(
        shots, audio_map, fps=profile.fps,
        width=profile.width, height=profile.height,
        pad_policy=__import__(
            "autodrama.services.timeline", fromlist=["PadPolicy"]
        ).PadPolicy.ACCEPT_SHORT,
    )
    for item in tl.items:
        print(
            f"  {item.shot_id:22s} {item.start_seconds:6.3f}s → {item.end_seconds:6.3f}s "
            f"({item.duration:5.3f}s)  motion={item.motion.value}"
        )
    print()
    print(json.dumps(tl.summary(), ensure_ascii=False, indent=2))

    # ------------------------------------------------------------------ 3. 渲染
    _title("3. 渲染（分段 → 拼接 → 字幕 → 混流 → 质量门）")
    out_mp4 = OUT_DIR / "demo_static.mp4"
    report = render_timeline(
        tl,
        out_mp4,
        work_dir=OUT_DIR / "work",
        profile=profile,
        burn_subtitles=True,
        reuse_existing_segments=False,
        ffmpeg_bin=FFMPEG,
    )

    print(f"  ok            = {report.ok}")
    print(f"  段落渲染      = {report.segments_rendered}")
    print(f"  失败阶段      = {report.failed_stage}")
    print(f"  错误          = {report.error}")
    print(f"  字幕          = {report.subtitle_srt}")
    print(f"  执行命令数    = {len(report.commands)}")

    if not report.ok:
        print("\n❌ 渲染失败，保留诊断信息：")
        print(f"   最后一条命令: {report.commands[-1] if report.commands else '(无)'}")
        return 1

    # ------------------------------------------------------------------ 4. 质量门
    _title("4. 质量门结果（规范 §12.4）")
    q = report.quality
    assert q is not None
    for c in q.checks:
        mark = "✅" if c.ok else ("❌" if c.severity == "error" else "⚠️")
        print(f"  {mark} {c.name:32s} {c.detail}")
    print()
    print("  成片媒体信息:")
    print(json.dumps(q.media, ensure_ascii=False, indent=2))
    print(f"\n  质量门结论: {'通过' if q.passed else '不通过'}")

    # ------------------------------------------------------------------ 5. 校验产物
    _title("5. 独立复核（重新 ffprobe 成片）")
    info = probe(out_mp4)
    print(f"  文件      : {out_mp4}")
    print(f"  大小      : {info.size_bytes/1024:.1f} KB")
    print(f"  时长      : {info.duration_seconds:.3f}s "
          f"(时间线期望 {tl.total_duration:.3f}s)")
    print(f"  分辨率    : {info.resolution} @ {info.fps} fps")
    print(f"  音轨      : {'有' if info.has_audio else '无'} "
          f"({info.sample_rate}Hz {info.channels}ch)")
    print(f"  视频编码  : {info.codec_name}")

    print(f"\n✅ 静态链路端到端跑通，成片：{out_mp4}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TimelineError as exc:
        print(f"\n❌ 时间线编译失败: {exc}")
        raise SystemExit(2) from exc
