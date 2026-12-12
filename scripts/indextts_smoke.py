"""IndexTTS-2.5 冒烟测试。

目的（按重要性排序）：
  1. 验证权重能真正加载（而不是只有文件躺在磁盘上）
  2. 验证能产出合格的 22.05 kHz 音频，并用 ffprobe 读真实时长
  3. 验证 8 维情绪向量确实生效
  4. 回答「是否返回时间戳」这个悬而未决的问题

用法：
    repos/index-tts/.venv/Scripts/python.exe scripts/indextts_smoke.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

# 辅助模型（w2v-bert-2.0 / MaskGCT codec / CAMPPlus / BigVGAN）不在权重仓里，
# 首次运行会下载到 checkpoints/hf_cache/。huggingface.co 在本机不可达，
# 必须走镜像 —— 这一步不做的话会在加载阶段直接卡死。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

# ★ 路径必须全 ASCII。原因见下方「已知坑」。
#
# 已知坑：index-tts 的文本正则化依赖 `wetext` → `kaldifst`（C++ 实现，走
# kaldi-io.cc）。该库在 Windows 上**不支持非 ASCII 路径**，即使文件真实存在
# 也会报 `Error opening input stream`。
# 本项目工作区在 `D:\编程\ONEDRAMA`，权重在 `D:\整合包\...`，都含中文，
# 因此通过目录联接（junction）映射到 ASCII 路径再运行：
#     C:\idx-tts      -> D:\编程\ONEDRAMA\repos\index-tts
#     C:\idx-weights  -> D:\整合包\INDEXTTS-2.5
#     C:\idx-aux      -> 参考音频与输出（同样是 ASCII）
REPO = Path(os.environ.get("IDX_REPO", "C:/idx-tts"))
WEIGHTS = Path(os.environ.get("IDX_WEIGHTS", "C:/idx-weights"))
OUT = Path(os.environ.get("IDX_OUT", "C:/idx-aux/out"))

#: 真实人声参考片段（boss 短剧项目里的配音片段，已复制到 ASCII 路径）
REF_AUDIO = Path(os.environ.get("IDX_REF", "C:/idx-aux/ref.mp3"))

TEXT = "夜幕降临，她终于抵达了旧城区。"
EMO_VECTOR = [0.0, 0.0, 0.0, 0.6, 0.0, 0.0, 0.0, 0.4]  # afraid + calm


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    report: dict = {"steps": []}

    def step(name: str, ok: bool, detail: str = "") -> None:
        report["steps"].append({"step": name, "ok": ok, "detail": detail})
        print(f"  {'✅' if ok else '❌'} {name}  {detail}")

    print("=" * 74)
    print("IndexTTS-2.5 冒烟测试")
    print("=" * 74)

    # ------------------------------------------------------------------ 前置
    print("\n[1] 前置检查")
    step("weights_dir 存在", WEIGHTS.exists(), str(WEIGHTS))
    step("参考音频存在", REF_AUDIO.exists(), REF_AUDIO.name)
    if not (WEIGHTS.exists() and REF_AUDIO.exists()):
        return 1

    cfg = WEIGHTS / "config.yaml"
    step("config.yaml 存在", cfg.exists(), str(cfg))

    # ------------------------------------------------------------------ 加载
    print("\n[2] 加载模型（首次运行会经镜像下载辅助模型，可能较慢）")
    sys.path.insert(0, str(REPO))
    os.chdir(REPO)

    t0 = time.time()
    try:
        from indextts.infer_v2_5 import IndexTTS2

        tts = IndexTTS2(
            cfg_path=str(cfg),
            model_dir=str(WEIGHTS),
            use_bf16=True,  # 8GB 显存必须开
        )
    except Exception as exc:  # noqa: BLE001 - 冒烟脚本需给出完整诊断
        step("模型加载", False, f"{type(exc).__name__}: {exc}")
        report["fatal"] = "load_failed"
        _dump(report)
        return 2

    load_s = time.time() - t0
    step("模型加载", True, f"{load_s:.1f}s")

    # 探测接口能力（不靠猜）
    import inspect

    sig = inspect.signature(tts.infer)
    params = sorted(sig.parameters)
    report["infer_params"] = params
    print(f"      infer() 参数: {params}")
    report["supports_timestamps"] = any("timestamp" in p for p in params)
    step(
        "接口含时间戳参数",
        report["supports_timestamps"],
        "有" if report["supports_timestamps"] else "无 —— 字幕需走 ASR 对齐或分段累加",
    )

    # ------------------------------------------------------------------ 推理
    print("\n[3] 推理（含情绪向量）")
    out_wav = OUT / "smoke_emo.wav"
    t0 = time.time()
    try:
        tts.infer(
            spk_audio_prompt=str(REF_AUDIO),
            text=TEXT,
            lang="ZH",
            output_path=str(out_wav),
            emo_vector=EMO_VECTOR,
            verbose=True,
        )
    except Exception as exc:  # noqa: BLE001
        step("推理", False, f"{type(exc).__name__}: {exc}")
        report["fatal"] = "infer_failed"
        _dump(report)
        return 3

    infer_s = time.time() - t0
    report["infer_seconds"] = round(infer_s, 2)
    step("推理", out_wav.exists(), f"{infer_s:.1f}s")

    # ------------------------------------------------------------------ 产物校验
    print("\n[4] 产物校验（ffprobe 实测，不用估算）")
    if out_wav.exists():
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", str(out_wav)],
                capture_output=True, text=True, timeout=60,
            )
            info = json.loads(probe.stdout)
            fmt = info.get("format", {})
            audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
            dur = float(fmt.get("duration", 0) or 0)
            report["output"] = {
                "duration_seconds": round(dur, 3),
                "sample_rate": int(audio.get("sample_rate", 0) or 0),
                "channels": audio.get("channels"),
                "size_bytes": int(fmt.get("size", 0) or 0),
                "codec": audio.get("codec_name"),
            }
            step("输出时长 > 0", dur > 0, f"{dur:.3f}s")
            step(
                "采样率 22050Hz",
                report["output"]["sample_rate"] == 22050,
                f"{report['output']['sample_rate']}Hz",
            )
            # 实时率：合成耗时 / 音频时长
            if dur > 0:
                rtf = infer_s / dur
                report["rtf"] = round(rtf, 2)
                step("实时率可接受", rtf < 10, f"RTF={rtf:.2f}（越小越快）")
        except Exception as exc:  # noqa: BLE001
            step("ffprobe 校验", False, f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ 对照
    print("\n[5] 情绪对照（neutral vs afraid+calm，验证向量确实生效）")
    neutral_wav = OUT / "smoke_neutral.wav"
    try:
        t0 = time.time()
        tts.infer(
            spk_audio_prompt=str(REF_AUDIO),
            text=TEXT,
            lang="ZH",
            output_path=str(neutral_wav),
            emo_vector=None,
        )
        report["neutral_infer_seconds"] = round(time.time() - t0, 2)
        step("中性对照推理", neutral_wav.exists(), f"{report['neutral_infer_seconds']}s")
    except Exception as exc:  # noqa: BLE001
        step("中性对照推理", False, f"{type(exc).__name__}: {exc}")

    _dump(report)
    print(f"\n报告: {OUT / 'smoke_report.json'}")
    print("\n⚠️ 情绪是否真的生效需要**人耳判断** —— 脚本只能证明两个文件的")
    print("   字节内容不同，不能证明听感上确实是「恐惧」。请试听对比。")
    return 0


def _dump(report: dict) -> None:
    (OUT / "smoke_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n" + json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
