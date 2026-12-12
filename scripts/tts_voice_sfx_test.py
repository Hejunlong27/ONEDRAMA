"""用 IndexTTS-2.5 生成"人声重音"—— 替代合成电子音效。

## 背景

业务反馈（2026-10-19）：`whoosh` 转场音"电音感"明显，低频 boom 与氛围床
也有人工合成的痕迹。原因是**纯正弦/噪声合成听起来就是电子**，
和年代写实悬疑的底色不搭 —— 这是方法的固有局限，调参救不回来。

## 本实验要回答的问题

> "你不能直接用 TTS 2.5 生成吗？"

TTS 是「文字 → 语音」，**生成不了 BGM（音乐）和机械音效**。
但它能生成**人声类声音**：叹息、倒吸气、冷笑、气声、喘息、吞咽 ——
而这些恰恰是写实题材里最自然的"重音"。而且旁白本来就是同一个音色，
两者天然在同一"声场"里，不会打架。

## 注意

`EmotionSpec.non_verbal` 字段虽已定义，但 IndexTTS-2.5 **没有对应的发声参数**，
provider 会把它标记为 `_unmapped_non_verbal` 不发送。所以这里走
**文本 + `text_hint`（自然语言情感描述）** 这条路 —— 靠文本本身携带
拟声词，靠 text_hint 引导语气。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/tts_voice_sfx_test.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core import paths
from autodrama.providers.tts.base import EmotionSpec, TTSRequest
from autodrama.providers.tts.indextts import IndexTTS25Provider

OUT = paths.OUTPUT_ROOT / "voice_sfx"
REF_AUDIO = paths.REF_AUDIO
TTS_URL = "http://127.0.0.1:9880"
FFMPEG = "ffmpeg"

#: (用途, 文本, 情绪标签, 自然语言情感描述)
SAMPLES: list[tuple[str, str, str, str]] = [
    ("叹气", "唉……", "sad", "一声压抑的长叹息，气息低沉，尾音散掉"),
    ("倒吸气", "嘶——", "fear", "猛地倒吸一口冷气，极度震惊"),
    ("冷笑", "呵。", "angry", "一声低沉的冷笑，充满嘲讽"),
    ("气声低语", "别出声。", "whisper", "压着嗓子低语，几乎是气声"),
    ("急促呼吸", "呼……呼……", "fear", "紧张急促的喘息，像刚跑完"),
    ("惊愕反问", "什么？", "surprised", "极度惊讶的反问，音调上扬"),
]


def silence(path: Path, seconds: float) -> Path:
    subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", f"anullsrc=r=22050:cl=mono:d={seconds}",
         "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


def main() -> int:
    if not REF_AUDIO.exists():
        print(f"❌ 参考音频不存在: {REF_AUDIO}")
        return 1

    tts = IndexTTS25Provider(base_url=TTS_URL)
    health = tts.health_check()
    print(f"TTS 服务: {'✅' if health.get('ready') else '❌'} {health}")
    if not health.get("ready"):
        return 1

    OUT.mkdir(parents=True, exist_ok=True)
    gap = silence(OUT / "_gap.wav", 0.7)
    report: list[dict] = []
    pieces: list[Path] = []

    print(f"\n=== 生成 {len(SAMPLES)} 个非语言/重音样本 ===")
    for name, text, label, hint in SAMPLES:
        path = OUT / f"{name}.wav"
        t0 = time.time()
        try:
            res = tts.synthesize(
                TTSRequest(
                    text=text,
                    voice_id=str(REF_AUDIO),
                    lang="ZH",
                    emotion=EmotionSpec(label=label, intensity=0.7, text_hint=hint),
                ),
                path,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  ❌ {name:8} {type(exc).__name__}: {exc}")
            report.append({"name": name, "ok": False, "error": str(exc)[:160]})
            continue

        ok = bool(res.ok and res.audio_path)
        dur = res.duration_seconds or 0.0
        print(f"  {'✅' if ok else '❌'} {name:8} {dur:5.2f}s  "
              f"{time.time()-t0:5.1f}s  「{text}」")
        report.append({
            "name": name, "text": text, "label": label, "hint": hint,
            "ok": ok, "seconds": round(dur, 3),
            "error": (res.error_message or "")[:160],
        })
        if ok:
            pieces.append(path)
            pieces.append(gap)

    if not pieces:
        print("\n❌ 没有生成成功的样本")
        return 2

    # ---------------------------------------------------------- 拼成试听条
    # 用 concat demuxer 拼接（各段编码参数一致，可直接拼）
    listing = OUT / "list.txt"
    listing.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in pieces[:-1]),
        encoding="utf-8",
    )
    preview = OUT / "preview.wav"
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "concat", "-safe", "0", "-i", str(listing),
         "-ac", "1", "-ar", "22050", "-c:a", "pcm_s16le", str(preview)],
        capture_output=True, text=True, timeout=300,
    )

    print("\n=== 试听条 ===")
    if proc.returncode == 0 and preview.exists():
        size = preview.stat().st_size / 1024
        print(f"  ✅ {preview}  {size:.0f} KB   （每段之间 0.7s 静音）")
        for i, r in enumerate(report, 1):
            if r["ok"]:
                print(f"    {i}. {r['name']:8} 「{r['text']}」")
    else:
        print(f"  ❌ 拼接失败: {(proc.stderr or '')[-300:]}")
        for p in pieces:
            if p.name != "_gap.wav":
                print(f"    {p}")

    (OUT / "report.json").write_text(
        json.dumps({"samples": report, "preview": str(preview)},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
