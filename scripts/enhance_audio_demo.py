"""爽感增强对比：对已有成片加音效 + 响度标准化，产出 A/B 对比。

不重跑出图/配音/渲染 —— 只处理音频，几十秒出结果。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/enhance_audio_demo.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.services.media_probe import probe
from autodrama.services.audio_enhance import (
    TARGET_LUFS,
    mix_into_video,
    plan_from_shots,
    probe_loudness,
    AMBIENT_ROOTS,
    render_ambient_bed,
    render_sfx_track,
    verify_track,
)

WORK = Path("C:/idx-shot6")
PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
FFMPEG = "ffmpeg"


def main() -> int:
    video = WORK / "sample_cut.mp4"
    if not video.exists():
        print(f"❌ 找不到成片: {video}")
        return 1

    print("=== 1. 按镜头节奏编排音效 ===")
    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    padding = {}
    for ch in pkg["chapters"]:
        for sc in ch["scenes"]:
            for s in sc.get("shots", []):
                padding[s["shot_id"]] = s.get("pacing", "normal")

    audio_dir = WORK / "audio"
    shots: list[dict] = []
    t = 0.0
    for f in sorted(audio_dir.glob("*.wav")):
        sid = f.stem
        try:
            dur = probe(f).duration_seconds or 0.0
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️ 跳过 {sid}: {exc}")
            continue
        shots.append({
            "shot_id": sid, "start": round(t, 3), "duration": round(dur, 3),
            "pacing": padding.get(sid, "normal"),
        })
        t += dur
    if not shots:
        print("❌ 没有可用的音频段")
        return 1
    total = round(t, 3)

    plan = plan_from_shots(shots)
    print(f"  镜头 {len(shots)} 个 · 总时长 {total}s")
    print(f"  音效事件: {json.dumps(plan.to_dict(), ensure_ascii=False)}")
    for e in plan.events:
        print(f"    @{e.at:6.2f}s  {e.kind:10} gain={e.gain}")

    print("\n=== 2. 合成音效轨 ===")
    track_path = WORK / "sfx_track.wav"
    made = render_sfx_track(plan, total, track_path)
    if not made["ok"]:
        print(f"  ❌ 合成失败: {made['error'][:300]}")
        return 2
    info = verify_track(track_path)
    print(f"  {track_path}  {info['size_bytes']/1024:.0f} KB  "
          f"时长={info['seconds']}s  峰值={info.get('max_volume_db')}dB  "
          f"有信号={info.get('has_signal')}")
    if not info.get("has_signal"):
        print("  ⚠️ 音效轨是静音，检查事件编排")

    print("\n=== 3. 混音 + 响度标准化 ===")
    before = probe_loudness(video)
    print(f"  增强前: I={before.get('integrated')} LUFS  LRA={before.get('lra')}")
    print(f"  目标:   I={TARGET_LUFS} LUFS（短视频平台标准）")

    out = WORK / "sample_cut_enhanced.mp4"
    res = mix_into_video(video, sfx_track=track_path, out=out)
    if not res["ok"]:
        print(f"  ❌ 失败: {res['error'][:300]}")
        return 2

    after = probe_loudness(out)
    print(f"  增强后: I={after.get('integrated')} LUFS  LRA={after.get('lra')}")
    gain = None
    if before.get("integrated") and after.get("integrated"):
        gain = after["integrated"] - before["integrated"]
        print(f"  → 响度提升 {gain:+.1f} dB")

    # ---------------------------------------------------------- 4. 加氛围音床
    print("\n=== 4. 氛围音床版（BGM 替代方案）===")
    bed = WORK / "ambient_bed.wav"
    root = AMBIENT_ROOTS["tense"]
    made_bed = render_ambient_bed(total, bed, root_hz=root)
    if not made_bed["ok"]:
        print(f"  ❌ 音床合成失败: {made_bed['error'][:200]}")
    else:
        binfo = verify_track(bed)
        print(f"  音床 {bed.name}  根音={root}Hz  时长={binfo['seconds']}s  "
              f"峰值={binfo.get('max_volume_db')}dB")

        out2 = WORK / "sample_cut_enhanced_bgm.mp4"
        res2 = mix_into_video(video, sfx_track=track_path, bgm=bed, out=out2,
                              bgm_gain_db=-19.0)
        after2 = probe_loudness(out2) if res2["ok"] else {}
        if res2["ok"]:
            print(f"  BGM 版响度: I={after2.get('integrated')} LUFS  "
                  f"LRA={after2.get('lra')}")
            print(f"  对比成片: {out2}")
        else:
            print(f"  ❌ 失败: {res2['error'][:300]}")

    (WORK / "audio_enhance_report.json").write_text(
        json.dumps({
            "sfx_plan": plan.to_dict(),
            "events": [{"at": e.at, "kind": e.kind, "gain": e.gain} for e in plan.events],
            "loudness_before": before, "loudness_after": after,
            "ambient_root_hz": root,
            "gain_db": round(gain, 2) if gain else None,
            "output_sfx": str(out),
            "output_sfx_bgm": str(WORK / "sample_cut_enhanced_bgm.mp4"),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n  音效版: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
