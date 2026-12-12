"""盘点本机音频素材，为音色资源库做分级。

## 背景

要做多人物音色对话，第一步是搞清楚**手里到底有多少可用音色**。
之前只零散看过几个文件，这次全盘过一遍。

## 评估标准（从之前 A/B 实测得出）

音色参考的硬门槛：

    8–15 s · ≥44.1 kHz · 无损或高码率 · 干净无混响无 BGM · 情绪中性

低于 5 秒模型锁不住音色特征，输出会飘；采样率过低则高频信息缺失，
克隆出来会发闷（32k 源 → 8k 以上全空）。

## 分类规则

| 类别 | 判据 |
|---|---|
| `voice_ref` | 文件名含「音色/参考/voice」，或时长 3–25 s 且路径不像成片 |
| `bgm` | 路径含「音乐/bgm/配乐」，或时长 > 30 s |
| `sfx` | 文件名含「音效/sfx/转场/impact」 |
| `narration` | 路径含 narration/配音/台词 |
| `other` | 其余 |

成片与中间产物（`output/`、`subs/`、`asr/`、`render/`）直接排除。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/review_audio_assets.py
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path("D:/编程/ONEDRAMA")
OUT_JSON = ROOT / "storage" / "audio_assets_review.json"

#: 扫描目录（排除自己生成的产物）
SCAN_DIRS = [
    Path("D:/剪辑"),
    Path("D:/剧本"),
    Path("D:/编程/短剧自动化工具"),
]
#: 路径里出现这些片段就跳过（成片/中间产物，不是素材）
EXCLUDE_PARTS = (
    "ai解说漫/output", "\\output\\", "/output/",
    "\\subs\\", "/subs/", "\\asr\\", "/asr/",
    "\\render\\", "/render/", "audio_clean",
    "node_modules", "\\.git\\",
)
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".flac", ".aac", ".ogg"}

#: 无损/高码率格式
LOSSLESS_EXT = {".wav", ".flac"}


@dataclass(slots=True)
class Asset:
    path: str
    name: str
    category: str = "other"
    seconds: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    codec: str = ""
    bit_rate: int = 0
    grade: str = "D"
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "path": self.path, "name": self.name, "category": self.category,
            "seconds": round(self.seconds, 2), "sample_rate": self.sample_rate,
            "channels": self.channels, "codec": self.codec,
            "bit_rate": self.bit_rate, "grade": self.grade,
            "reasons": self.reasons,
        }


def probe_audio(path: Path) -> dict:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    try:
        d = json.loads(p.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    fmt = d.get("format") or {}
    stream = next((s for s in d.get("streams") or []
                   if s.get("codec_type") == "audio"), {})
    if not stream:
        return {}
    return {
        "seconds": float(fmt.get("duration") or 0.0),
        "sample_rate": int(stream.get("sample_rate") or 0),
        "channels": int(stream.get("channels") or 0),
        "codec": str(stream.get("codec_name") or ""),
        "bit_rate": int(fmt.get("bit_rate") or 0),
    }


def classify(path: Path, seconds: float) -> str:
    s = f"{path.parent}/{path.name}".lower()
    if "音效" in s or "sfx" in s or "转场" in s or "impact" in s:
        return "sfx"
    if "音色" in s or "voice" in s or "参考" in s or "ref" in path.stem.lower():
        return "voice_ref"
    if "音乐" in s or "bgm" in s or "配乐" in s or "song" in s:
        return "bgm"
    if "narration" in s or "配音" in s or "台词" in s or "旁白" in s:
        return "narration"
    if seconds > 30:
        return "bgm"
    if 3.0 <= seconds <= 25.0:
        return "voice_ref"
    return "other"


def grade(a: Asset) -> None:
    """按音色参考的标准打级。非 voice_ref 只给粗评。"""
    is_lossless = Path(a.path).suffix.lower() in LOSSLESS_EXT
    r = a.reasons

    if a.seconds < 3.0:
        r.append(f"时长 {a.seconds:.1f}s < 3s，太短")
        a.grade = "D"
        return
    if a.seconds < 5.0:
        r.append(f"时长 {a.seconds:.1f}s < 5s，音色会飘")
    if a.sample_rate and a.sample_rate < 44100:
        r.append(f"采样率 {a.sample_rate} < 44.1k，高频缺失")
    if not is_lossless and a.bit_rate and a.bit_rate < 128000:
        r.append(f"码率 {a.bit_rate//1000}kbps 偏低")

    if a.seconds >= 8 and a.sample_rate >= 44100 and (is_lossless or a.bit_rate >= 192000):
        a.grade = "A"
    elif a.seconds >= 5 and a.sample_rate >= 44100:
        a.grade = "B"
    elif a.seconds >= 3:
        a.grade = "C"
    else:
        a.grade = "D"


def main() -> int:
    files: list[Path] = []
    for d in SCAN_DIRS:
        if not d.exists():
            continue
        for f in d.rglob("*"):
            if not f.is_file() or f.suffix.lower() not in AUDIO_EXT:
                continue
            sp = str(f.as_posix())
            if any(x.replace("\\", "/") in sp for x in EXCLUDE_PARTS):
                continue
            files.append(f)
    print(f"扫描到 {len(files)} 个音频文件")

    assets: list[Asset] = []
    for i, f in enumerate(files, 1):
        info = probe_audio(f)
        if not info:
            continue
        a = Asset(path=str(f), name=f.name, **info)
        a.category = classify(f, a.seconds)
        grade(a)
        assets.append(a)
        if i % 40 == 0:
            print(f"  ...{i}/{len(files)}", flush=True)

    # ---- 汇总
    print("\n=== 按类别 ===")
    by_cat: dict[str, list[Asset]] = {}
    for a in assets:
        by_cat.setdefault(a.category, []).append(a)
    for cat, items in sorted(by_cat.items(), key=lambda kv: -len(kv[1])):
        print(f"  {cat:12} {len(items):4} 个")

    print("\n=== 音色参考候选（按等级）===")
    for g in ("A", "B", "C", "D"):
        items = [a for a in assets if a.category == "voice_ref" and a.grade == g]
        print(f"  {g} 级 {len(items):3} 个")
        for a in sorted(items, key=lambda x: -x.seconds)[:12]:
            print(f"    {a.name[:34]:36} {a.seconds:6.2f}s {a.sample_rate:6}Hz "
                  f"{a.bit_rate//1000:4}kbps  {'、'.join(a.reasons[:1])}")

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(
        json.dumps({
            "total": len(assets),
            "by_category": {k: len(v) for k, v in by_cat.items()},
            "assets": [a.to_dict() for a in sorted(
                assets, key=lambda x: (x.category, x.grade, -x.seconds))],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n清单: {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
