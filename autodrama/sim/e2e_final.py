"""完整成片生产：故事包 → 真实分镜图 → TTS → 时间线 → 字幕 → MP4。

与 `e2e_full.py` 的区别：**画面是真的**。
`e2e_full.py` 用渐变色占位图，本脚本用即梦 4.0 出图。

## 出图策略（按 cost/质量 权衡）

  1. **角色基准图**：t2i 生成一张（12 s），作为全片唯一锚点
  2. **每个镜头**：i2i（基准图 + 该镜头的 image_prompt）→ 保证角色一致
     ⚠️ 绝不链式传递上一镜产物 —— 实测会逐代衰减细节
  3. **失败降级**：i2i 失败 → t2i → 纯色占位图（不阻断成片）

画风从 306 条画风库取（默认 `cel-shading`）。

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.e2e_final
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from autodrama.core import paths
from autodrama.core.paths import work_dir
from autodrama.providers.image.dreamina import DreaminaImageProvider
from autodrama.providers.tts.base import EmotionSpec, TTSRequest
from autodrama.providers.tts.indextts import IndexTTS25Provider
from autodrama.render.ffmpeg import RenderProfile, ensure_ffmpeg_available
from autodrama.render.pipeline import render_timeline
from autodrama.services.media_probe import ProbeError, probe
from autodrama.services.shot_speech import assign_text_to_shots
from autodrama.services.style_library import load_library
from autodrama.services.timeline import (
    AudioClip, Motion, PadPolicy, Shot, compile_timeline,
)

SEP = "=" * 76
PKG = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")
WORK = paths.OUTPUT_ROOT / "experiments" / "final"
REF_AUDIO = paths.REF_AUDIO
TTS_URL = "http://127.0.0.1:9880"
STYLE_KEY = "cel-shading"
FFMPEG = "ffmpeg"

PROFILE = RenderProfile(width=1920, height=1080, fps=24, crf=23, preset="veryfast")


def _title(t: str) -> None:
    print(f"\n{SEP}\n{t}\n{SEP}", flush=True)


def emotion_for(importance: float) -> EmotionSpec | None:
    if importance >= 0.70:
        return EmotionSpec(label="tense", intensity=0.55)
    if importance >= 0.60:
        return EmotionSpec(label="calm", intensity=0.4)
    return None


def make_fallback_image(path: Path, color: str = "0x1b2a3a") -> Path:
    """最终兜底：纯色渐变。只为保证成片链路不中断。"""
    import subprocess
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
         "-i", f"gradients=s=1920x1080:c0={color}:c1=0x0d0d12",
         "-frames:v", "1", str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


def main() -> int:
    _title("0. 前置检查")
    ff = ensure_ffmpeg_available(FFMPEG)
    print(f"  ffmpeg: {'✅' if ff.get('available') else '❌'}")
    if not PKG.exists():
        print(f"  ❌ 故事包不存在: {PKG}")
        return 1
    if not REF_AUDIO.exists():
        print(f"  ❌ 参考音频缺失: {REF_AUDIO}")
        return 1

    tts = IndexTTS25Provider(base_url=TTS_URL)
    h = tts.health_check()
    print(f"  TTS 服务: {'✅' if h['ready'] else '❌'}")
    if not h["ready"]:
        return 1

    img = DreaminaImageProvider()
    ih = img.health()
    print(f"  即梦: {'✅' if ih['ready'] else '❌'} 模型={ih['model_version']} 余额={ih.get('credit')}")
    if not ih["ready"]:
        return 1

    lib = load_library()
    style = lib.get(STYLE_KEY)
    style_text = style.prompt("zh")[0]
    print(f"  画风: {style.label}  (库内 {len(lib)} 条，默认 {STYLE_KEY})")

    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    bible = pkg.get("bible", {})
    chars = bible.get("characters", [])
    char_desc = ""
    if chars:
        c = chars[0]
        ap = c.get("appearance", {})
        char_desc = (
            f"{c['name']}，" + "，".join(str(v) for v in ap.values()) + "，"
            f"标志特征：{'、'.join(c.get('locked_traits', []))}"
        )
    print(f"  主角: {char_desc[:70]}")
    print(f"  故事包: {pkg['summary']['title']}  {pkg['summary']['shots']} 镜头")

    WORK.mkdir(parents=True, exist_ok=True)
    img_dir, audio_dir = WORK / "images", WORK / "audio"
    img_dir.mkdir(exist_ok=True)
    audio_dir.mkdir(exist_ok=True)

    credit0 = img.credit()

    # ------------------------------------------------------------------ 1. 角色基准图
    _title("1. 角色基准图（t2i，全片唯一锚点）")
    base_prompt = (
        f"{style_text}，{char_desc}。半身正面像，中性柔和打光，"
        "浅灰纯色背景，五官清晰可辨，构图完整，无文字水印。"
    )
    r = img.generate(base_prompt, img_dir / "char_base", tag="char_base", poll_seconds=420)
    print(f"  {'✅' if r.ok else '❌'} {r.elapsed:.1f}s  {r.resolutions}  delta={r.credit_delta}")
    base_image = r.images[0] if r.ok else None
    if not base_image:
        print("  ⚠️ 基准图失败，后续将全部走 t2i（角色一致性会变差）")

    # ------------------------------------------------------------------ 2. 分配旁白
    _title("2. 场景旁白 → 镜头分配")
    plan = []
    for ch in pkg["chapters"]:
        for sc in ch["scenes"]:
            shots_meta = sc.get("shots") or []
            if not shots_meta:
                continue
            assigns = assign_text_to_shots(sc.get("script_text", ""),
                                           [s["shot_id"] for s in shots_meta])
            plan.append((sc, shots_meta, assigns))
    total_shots = sum(len(s) for _, s, _ in plan)
    print(f"  {len(plan)} 个场景 / {total_shots} 个镜头")

    # ------------------------------------------------------------------ 3. 逐镜头：图 + 音
    _title("3. 逐镜头生产（出图 + 配音）")
    audio_map: dict[str, AudioClip] = {}
    shot_plans: list[Shot] = []
    img_stats = {"i2i": 0, "t2i": 0, "fallback": 0, "failed": 0}
    t_start = time.time()

    for sc, shots_meta, assigns in plan:
        for sm, asg in zip(shots_meta, assigns):
            sid = asg.shot_id
            out_img = img_dir / f"{sid}.png"

            # ---- 画面
            prompt = sm.get("image_prompt") or f"{style_text}，{char_desc}，{asg.text}"
            got = None
            if base_image:
                ri = img.edit(prompt, [base_image], img_dir, tag=sid, poll_seconds=420)
                if ri.ok:
                    got, img_stats["i2i"] = ri.images[0], img_stats["i2i"] + 1
                else:
                    print(f"    ⚠️ {sid} i2i 失败，降级 t2i")
            if not got:
                rg = img.generate(prompt, img_dir, tag=sid, poll_seconds=420)
                if rg.ok:
                    got, img_stats["t2i"] = rg.images[0], img_stats["t2i"] + 1
            if not got:
                got = make_fallback_image(out_img)
                img_stats["fallback"] += 1
            else:
                # 统一改名，便于按 shot 归档
                if got != out_img:
                    got.replace(out_img)
                    got = out_img

            # ---- 声音
            if asg.is_silent:
                spath = audio_dir / f"{sid}.wav"
                subprocess.run(
                    [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                     "-i", "anullsrc=r=22050:cl=mono:d=3.0", "-c:a", "pcm_s16le", str(spath)],
                    check=True, capture_output=True, timeout=60,
                )
                info = probe(spath)
                audio_map[f"a_{sid}"] = AudioClip(
                    audio_id=f"a_{sid}", file_path=spath,
                    duration_seconds=info.duration_seconds, text="")
                print(f"  · {sid}  纯画面  3.00s")
            else:
                apath = audio_dir / f"{sid}.wav"
                emo = emotion_for(float(sm.get("importance", 0.5)))
                try:
                    res = tts.synthesize(
                        TTSRequest(text=asg.text, voice_id=str(REF_AUDIO),
                                   lang="ZH", emotion=emo), apath)
                except Exception as exc:  # noqa: BLE001
                    print(f"  ❌ {sid} TTS {type(exc).__name__}")
                    img_stats["failed"] += 1
                    continue
                if not res.ok:
                    print(f"  ❌ {sid} TTS {res.error_message}")
                    img_stats["failed"] += 1
                    continue
                audio_map[f"a_{sid}"] = AudioClip(
                    audio_id=f"a_{sid}", file_path=apath,
                    duration_seconds=res.duration_seconds, text=asg.text)
                print(f"  ✅ {sid}  图+音  {res.duration_seconds:.2f}s  "
                      f"{'['+emo.label+']' if emo else '[neutral]'}")

            shot_plans.append(Shot(
                shot_id=sid, image_path=out_img, audio_ids=[f"a_{sid}"],
                motion=Motion.KEN_BURNS_IN if len(shot_plans) % 2 == 0 else Motion.PAN_LEFT,
            ))

    elapsed_gen = time.time() - t_start
    print(f"\n  出图: i2i={img_stats['i2i']} t2i={img_stats['t2i']} "
          f"兜底={img_stats['fallback']}")
    print(f"  可用镜头 {len(shot_plans)}/{total_shots}  用时 {elapsed_gen/60:.1f} 分钟")

    if not shot_plans:
        print("  ❌ 无可用镜头")
        return 2

    # ------------------------------------------------------------------ 4. 时间线 + 渲染
    _title("4. 时间线 → 渲染 → 质量门")
    tl = compile_timeline(
        shot_plans, audio_map, fps=PROFILE.fps,
        width=PROFILE.width, height=PROFILE.height,
        pad_policy=PadPolicy.SILENCE, min_shot_seconds=0.5,
    )
    print(json.dumps(tl.summary(), ensure_ascii=False, indent=2))

    out_mp4 = WORK / "auto_drama_final.mp4"
    report = render_timeline(
        tl, out_mp4, work_dir=WORK / "render", profile=PROFILE,
        burn_subtitles=True, reuse_existing_segments=False, ffmpeg_bin=FFMPEG,
    )
    print(f"  ok={report.ok} 段落={report.segments_rendered} 失败阶段={report.failed_stage}")
    if not report.ok:
        print(f"  错误: {report.error}")
        return 3

    q = report.quality
    assert q is not None
    for c in q.checks:
        print(f"  {'✅' if c.ok else '❌'} {c.name:30s} {c.detail}")
    print(f"\n  成片: {out_mp4}")
    print(f"  {json.dumps(q.media, ensure_ascii=False)}")

    # ------------------------------------------------------------------ 5. 汇总
    _title("5. 生产汇总")
    credit1 = img.credit()
    summary = {
        "title": pkg["summary"]["title"],
        "style": {"key": STYLE_KEY, "name": style.name},
        "shots_planned": total_shots,
        "shots_produced": len(shot_plans),
        "image": img_stats,
        "tts_segments": len(audio_map),
        "timeline": tl.summary(),
        "output": str(out_mp4),
        "quality_passed": q.passed,
        "media": q.media,
        "credit": {"before": credit0, "after": credit1,
                   "delta": (credit1 - credit0) if None not in (credit0, credit1) else None},
        "elapsed_minutes": round((time.time() - t_start) / 60, 1),
    }
    (WORK / "production_final.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:1000])
    img.dump_audit(WORK / "image_audit.json")
    print(f"\n  报告: {WORK / 'production_final.json'}")
    return 0 if q.passed else 4


if __name__ == "__main__":
    raise SystemExit(main())
