"""电音杂质归因实验：分离「精度」与「参考音频」两个变量。

boss 反馈合成音频有「电音杂质」。可能来源有三个：
  A. 参考音频质量（4.6s / 32kHz / 82kbps mp3，三重不达标）
  B. BF16 推理精度
  C. BigVGAN vocoder 在 22.05kHz 下的固有特性（模型限制，不可改）

本脚本通过控制变量法定位到底是哪一个：
  组合1  BF16 + mp3(4.6s/32k)   ← 基线，即已测过的那条
  组合2  FP32 + mp3(4.6s/32k)   ← 只改精度
  组合3  BF16 + wav(13.7s/16k)  ← 只改参考素材

对每个输出做频谱分析，重点看 8kHz 以上能量占比与底噪。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import wave
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

REPO = Path("C:/idx-tts")
WEIGHTS = Path("C:/idx-weights")
OUT = Path("C:/idx-aux/out")
AUX = Path("C:/idx-aux")

REF_MP3 = AUX / "ref.mp3"           # 4.640s · 32kHz · 82kbps · 立体声
REF_WAV_SRC = Path(
    "D:/编程/短剧自动化工具/video-pipeline/output/subs/ep03/asr/ep03_seg01.wav"
)                                    # 13.66s · 16kHz · 无损单声道

TEXT = "夜幕降临，她终于抵达了旧城区。"


def analyze(path: Path) -> dict:
    """频谱分析：给出各频段能量占比。8kHz 以上占比是「电音感」的直接指标。"""
    import numpy as np

    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
        ch = w.getnchannels()
        raw = w.readframes(n)
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)

    win, hop = 1024, 512
    frames = []
    for i in range(0, max(0, len(data) - win), hop):
        seg = data[i : i + win]
        if np.sqrt((seg**2).mean()) > 0.01:  # 跳过静音
            frames.append(seg * np.hanning(win))
    if not frames:
        return {"error": "no voiced frames"}

    N = 2048
    spec = np.abs(np.fft.rfft(np.array(frames), n=N)).mean(axis=0)
    freqs = np.fft.rfftfreq(N, 1 / sr)
    total = spec.sum()

    def band(lo, hi):
        m = (freqs >= lo) & (freqs < hi)
        return round(float(spec[m].sum() / total * 100), 2)

    # 底噪：取最安静的 10% 帧的 RMS
    rms_all = sorted(
        float(np.sqrt((data[i : i + win] ** 2).mean()))
        for i in range(0, max(1, len(data) - win), hop)
    )
    noise_floor = rms_all[max(0, len(rms_all) // 10)] if rms_all else 0.0

    return {
        "sample_rate": sr,
        "duration": round(len(data) / sr, 3),
        "band_0_300": band(0, 300),
        "band_300_3400": band(300, 3400),
        "band_3400_8000": band(3400, 8000),
        "band_above_8000": band(8000, min(12000, sr // 2)),
        "noise_floor_rms": round(noise_floor, 6),
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    report: dict = {"reference_analysis": {}, "runs": []}

    # 准备第二段参考音频（无损，但采样率低）
    ref_wav = AUX / "ref2.wav"
    if REF_WAV_SRC.exists():
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(REF_WAV_SRC),
             "-ac", "1", str(ref_wav)],
            check=True, capture_output=True, timeout=60,
        )

    print("=" * 74)
    print("电音杂质归因实验")
    print("=" * 74)

    # 参考音频本身的频谱 —— 输出的高频缺失往往来自这里
    # 注意：mp3 不是 RIFF，wave 模块读不了，先无损转容器（**不改采样率**，
    # 否则重采样会污染频谱结论）
    for p, label in [(REF_MP3, "参考A: mp3 4.6s/32k"), (ref_wav, "参考B: wav 13.7s/16k")]:
        if not p.exists():
            continue
        probe_path = p
        if p.suffix.lower() != ".wav":
            probe_path = AUX / f"{p.stem}_probe.wav"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(p),
                 "-ac", "1", "-c:a", "pcm_s16le", str(probe_path)],
                check=True, capture_output=True, timeout=60,
            )
        try:
            report["reference_analysis"][label] = analyze(probe_path)
            print(f"\n{label}  "
                  f"{json.dumps(report['reference_analysis'][label], ensure_ascii=False)}")
        except Exception as exc:  # noqa: BLE001
            print(f"\n{label} 分析失败: {type(exc).__name__}: {exc}")

    sys.path.insert(0, str(REPO))
    os.chdir(REPO)

    from indextts.infer_v2_5 import IndexTTS2

    REFS = [("A_mp3_4s6", REF_MP3), ("B_wav_13s7", ref_wav)]

    for use_bf16 in (True, False):
        precision = "bf16" if use_bf16 else "fp32"
        print(f"\n--- 加载模型 precision={precision} ---")
        try:
            tts = IndexTTS2(cfg_path=str(WEIGHTS / "config.yaml"),
                            model_dir=str(WEIGHTS), use_bf16=use_bf16)
        except Exception as exc:  # noqa: BLE001
            print(f"  ❌ 加载失败: {type(exc).__name__}: {exc}")
            report["runs"].append({"precision": precision, "error": str(exc)})
            continue

        # 只测参考 A（对照精度）；参考 B 只在首选精度下测一次
        refs = REFS if use_bf16 else REFS[:1]
        for ref_label, ref_path in refs:
            if not ref_path.exists():
                continue
            tag = f"{precision}_{ref_label}"
            out = OUT / f"abl_{tag}.wav"
            import time

            t0 = time.time()
            try:
                tts.infer(
                    spk_audio_prompt=str(ref_path), text=TEXT, lang="ZH",
                    output_path=str(out), emo_vector=[0.0, 0.0, 0.0, 0.6, 0.0, 0.0, 0.0, 0.4],
                )
            except Exception as exc:  # noqa: BLE001
                print(f"  ❌ {tag} 推理失败: {type(exc).__name__}: {exc}")
                report["runs"].append({"tag": tag, "error": str(exc)})
                continue
            el = time.time() - t0
            a = analyze(out)
            entry = {"tag": tag, "precision": precision, "ref": ref_label,
                     "infer_seconds": round(el, 2), **a}
            report["runs"].append(entry)
            print(f"  ✅ {tag:22s} {el:5.2f}s  >8kHz={a.get('band_above_8000')}%  "
                  f"底噪={a.get('noise_floor_rms')}")

        del tts
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass

    (OUT / "ablation_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n" + "=" * 74)
    print("对照表")
    print("=" * 74)
    for r in report["runs"]:
        if "error" in r:
            continue
        print(f"  {r['tag']:22s} 3.4-8k={r['band_3400_8000']:5.1f}%  "
              f">8k={r['band_above_8000']:5.1f}%  底噪={r['noise_floor_rms']:.6f}")
    print(f"\n报告: {OUT / 'ablation_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
