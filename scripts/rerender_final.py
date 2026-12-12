"""只重跑渲染：复用已生成的图与音频。

## 为什么需要它

上一轮生产：**出图 17/17 成功、配音 17/17 成功，但渲染阶段崩了**（ffmpeg ENOMEM）。
图和音都在磁盘上，重跑整条链路要再花 28 分钟出图 —— 完全没必要。

本脚本直接复用 `C:/idx-final/{images,audio}`，只重建时间线并渲染。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autodrama.render.ffmpeg import RenderProfile  # noqa: E402
from autodrama.render.pipeline import render_timeline  # noqa: E402
from autodrama.services.media_probe import probe  # noqa: E402
from autodrama.services.shot_speech import assign_text_to_shots  # noqa: E402
from autodrama.services.timeline import (  # noqa: E402
    AudioClip, Motion, PadPolicy, Shot, compile_timeline,
)

WORK = Path("C:/idx-final")
PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
PROFILE = RenderProfile(width=1920, height=1080, fps=24, crf=23, preset="veryfast")


def main() -> int:
    img_dir, audio_dir = WORK / "images", WORK / "audio"
    images = sorted(img_dir.glob("*.png"))
    audios = {p.stem: p for p in audio_dir.glob("*.wav")}

    print(f"复用素材: {len(images)} 张图 / {len(audios)} 段音频")
    if not images:
        print("❌ 没有可用图片")
        return 1

    # ---- 旁白文本：从故事包重建（字幕要用）
    text_by_shot: dict[str, str] = {}
    if PKG.exists():
        pkg = json.loads(PKG.read_text(encoding="utf-8"))
        for ch in pkg["chapters"]:
            for sc in ch["scenes"]:
                shots = sc.get("shots") or []
                if not shots:
                    continue
                assigns = assign_text_to_shots(
                    sc.get("script_text", ""), [s["shot_id"] for s in shots]
                )
                for a in assigns:
                    text_by_shot[a.shot_id] = a.text

    # ---- 重建时间线
    audio_map: dict[str, AudioClip] = {}
    shot_plans: list[Shot] = []
    missing_audio: list[str] = []

    for i, img in enumerate(images):
        sid = img.stem
        apath = audios.get(sid)
        if apath is None:
            missing_audio.append(sid)
            continue
        try:
            info = probe(apath)
        except Exception as exc:  # noqa: BLE001
            missing_audio.append(f"{sid}: {exc}")
            continue
        aid = f"a_{sid}"
        audio_map[aid] = AudioClip(
            audio_id=aid, file_path=apath,
            duration_seconds=info.duration_seconds,
            text=text_by_shot.get(sid, ""),
        )
        shot_plans.append(Shot(
            shot_id=sid, image_path=img, audio_ids=[aid],
            motion=Motion.KEN_BURNS_IN if i % 2 == 0 else Motion.PAN_LEFT,
        ))

    if missing_audio:
        print(f"⚠️ {len(missing_audio)} 个镜头缺音频，已跳过: {missing_audio[:3]}")
    if not shot_plans:
        print("❌ 没有可渲染的镜头")
        return 2

    tl = compile_timeline(
        shot_plans, audio_map, fps=PROFILE.fps,
        width=PROFILE.width, height=PROFILE.height,
        pad_policy=PadPolicy.SILENCE, min_shot_seconds=0.5,
    )
    print(json.dumps(tl.summary(), ensure_ascii=False, indent=2))

    # ---- 渲染
    out_mp4 = WORK / "auto_drama_final.mp4"
    report = render_timeline(
        tl, out_mp4, work_dir=WORK / "render", profile=PROFILE,
        burn_subtitles=True, reuse_existing_segments=True, ffmpeg_bin="ffmpeg",
    )
    print(f"\nok={report.ok} 段落渲染={report.segments_rendered} 复用={report.segments_reused}")
    print(f"失败阶段={report.failed_stage} 错误={report.error}")
    if not report.ok:
        if report.commands:
            print(f"最后命令: {report.commands[-1][:400]}")
        return 3

    q = report.quality
    assert q is not None
    for c in q.checks:
        print(f"  {'✅' if c.ok else '❌'} {c.name:30s} {c.detail}")
    print(f"\n成片: {out_mp4}")
    print(f"字幕: {report.subtitle_srt}")
    print(f"质量门: {'通过' if q.passed else '不通过'}")
    return 0 if q.passed else 4


if __name__ == "__main__":
    raise SystemExit(main())
