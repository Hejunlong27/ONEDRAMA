"""从现有音色变调派生出新音色。

## 为什么做这个

业务想扩充音色库。但：

* **即梦 CLI 没有任何音频能力** —— 生成器只有 text2image / image2image /
  text2video / image2video / frames2video / multiframe2video /
  multimodal2video / image_upscale，**没有 TTS、没有音乐**。
* IndexTTS 是**零样本克隆**，必须有参考音频，不能凭空造音色。
* 本地没有 MiniMax CLI。

所以先用手头能做的：**音高变换**。

## 原理与局限

    ffmpeg -af "asetrate=SR*k, aresample=SR, atempo=1/k"

`asetrate` 抬高采样率 = 音高升高（同时变快），`atempo` 把时长拉回来。
k = 2^(n/12)，n 是半音数。

**局限（必须说清）**：变调不改共振峰。升 5 个半音以上会明显"卡通化"，
仔细听能听出是"同一个人捏嗓子"。所以：

* **配角 / 龙套**：够用（观众不追配音表）
* **主角**：不行，必须换真音色
* 建议控制在 **±4 个半音**以内

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/derive_voices.py
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core import paths

RES = paths.OUTPUT_ROOT.parent / "resources"
SRC_DIR = RES / "voices" / "character"
NARR_DIR = RES / "voices" / "narrator"
OUT_DIR = RES / "voices" / "derived"

#: (源文件, 半音数, 目标描述)
#: 半音为正 = 升高（偏年轻/偏女），为负 = 降低（偏年长/偏沉）
DERIVATIONS: list[tuple[Path, float, str]] = []


def _pick(folder: Path, keyword: str) -> Path | None:
    for f in sorted(folder.glob("*")):
        if keyword in f.name:
            return f
    return None


def semitone_ratio(n: float) -> float:
    return 2.0 ** (n / 12.0)


def probe_sr(path: Path) -> int:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        return int(p.stdout.strip())
    except ValueError:
        return 44100


def derive(src: Path, dst: Path, semitones: float) -> bool:
    """变调并归一化到 44.1 kHz 单声道。"""
    k = semitone_ratio(semitones)
    sr = probe_sr(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    af = (
        f"asetrate={int(sr * k)},aresample={sr},atempo={1.0 / k:.6f},"
        "aresample=44100,aformat=channel_layouts=mono"
    )
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(src), "-af", af, "-ac", "1", "-ar", "44100",
         "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True, timeout=300,
    )
    return proc.returncode == 0 and dst.exists() and dst.stat().st_size > 1000


def main() -> int:
    zhao = _pick(SRC_DIR, "赵明远")
    system = _pick(SRC_DIR, "系统音色")
    narr = next(iter(sorted(NARR_DIR.glob("*.wav"))), None)

    plan: list[tuple[Path, float, str, str]] = []
    if zhao:
        plan.append((zhao, +3.0, "赵明远_升3", "年轻男声（音高略高，仍偏男）"))
        plan.append((zhao, +6.0, "赵明远_升6", "中性偏女声（配角用，超过 5 半音会略假）"))
    if narr:
        plan.append((narr, -2.0, "旁白_降2", "更低沉厚重的男声旁白"))
        plan.append((narr, +4.0, "旁白_升4", "偏年轻的女声旁白（配角/旁白变体）"))
    if system:
        plan.append((system, -3.0, "系统音_降3", "更沉、更机械的系统音"))

    if not plan:
        print("❌ 找不到可用的源音色")
        return 1

    print(f"=== 派生 {len(plan)} 个音色 ===")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    made: list[dict] = []
    for src, semi, name, desc in plan:
        dst = OUT_DIR / f"[D-派生]{name}.wav"
        ok = derive(src, dst, semi)
        mark = "✅" if ok else "❌"
        print(f"  {mark} {name:14} {semi:+.0f} 半音  ← {src.name[:26]}   {desc}")
        if ok:
            made.append({
                "file": str(dst.relative_to(RES)), "name": name,
                "semitones": semi, "source": str(src), "desc": desc,
                "grade": "D-派生", "kind": "pitch_derived",
            })

    # 追加到清单
    man_path = RES / "MANIFEST.json"
    man = json.loads(man_path.read_text(encoding="utf-8")) if man_path.exists() else {}
    existing = {v["file"] for v in man.get("voices", [])}
    man.setdefault("voices", []).extend(v for v in made if v["file"] not in existing)
    man.setdefault("notes", {})["derived"] = (
        "变调派生：不改共振峰，>±5 半音会明显失真。适合配角/龙套，主角不要用。"
    )
    man_path.write_text(json.dumps(man, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n输出: {OUT_DIR}")
    print(f"清单已更新: {man_path}")
    print(f"\n⚠️ 局限：变调不改共振峰，±5 半音以上能听出「同一人捏嗓子」。"
          f"配角可用，主角请换真音色。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
