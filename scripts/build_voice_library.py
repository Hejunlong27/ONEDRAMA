"""构建音色资源库：归档现有素材 + 从长音频提取高质量样本。

## 为什么这么做

盘点发现本机有两类被忽略的资源：

1. **`D:\\剪辑\\读书剪辑\\音频\\` 下 120 个 18–23 分钟的讲书录音**
   —— 同一个讲书人的长音频。这是**最好的音色素材源**：
   20 分钟里随便找个 15 秒干净段，质量远好于现有的 4.48 秒短样本。

2. **30 个零散音色参考** —— 质量参差，多数是 8k/16k 低采样率或不足 5 秒。

所以资源库分两路：
  * 从长音频**提取**新样本（旁白）
  * 把现有参考按等级**归档**（角色），不合格的单独放，别混进去选错

## 提取逻辑

    在音频前 4 分钟里做 silencedetect（−35 dB / 0.6 s），
    找出 ≥15 s 的连续有声段，取最长的那段的前 12 秒，
    重采样到 44.1 kHz mono 无损 wav。

为什么取前 4 分钟：讲书开头通常在交代主题，语速平稳、情绪中性，
正好符合"音色参考要中性"的要求；后半段往往是案例与情绪讲述，不适合。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/build_voice_library.py
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core import paths

RES = paths.OUTPUT_ROOT.parent / "resources"
VOICES = RES / "voices"
NARRATOR = VOICES / "narrator"
CHARACTER = VOICES / "character"
REJECTED = VOICES / "rejected"
#: 短剧成片的音频切片（3–5 s / 32 kHz）—— 能当音色参考但质量差，单独放
CLIPS = VOICES / "episode_clips"
#: 短剧成片的音频切片（3–5 s / 32 kHz）—— 能当音色参考但质量差，单独放
CLIPS = VOICES / "episode_clips"
BGM = RES / "bgm"
SFX = RES / "sfx"
LONG_FORM = RES / "long_form"

REVIEW = Path("D:/编程/ONEDRAMA/storage/audio_assets_review.json")

#: 长音频目录（讲书录音）
LONG_AUDIO_DIRS = [
    Path("D:/剪辑/读书剪辑/音频/7月"),
    Path("D:/剪辑/读书剪辑/音频/8月"),
    Path("D:/剪辑/读书剪辑/音频/9月"),
]

#: 提取参数
SCAN_WINDOW = 240.0     # 只看前 4 分钟
MIN_SEG = 15.0          # 有声段最短 15 s
TAKE = 12.0             # 取 12 s
SILENCE_DB = -35.0
MIN_SILENCE = 0.6


def _probe(path: Path) -> dict:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    try:
        d = json.loads(p.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    st = next((s for s in d.get("streams") or []
               if s.get("codec_type") == "audio"), {})
    fmt = d.get("format") or {}
    if not st:
        return {}
    return {
        "seconds": float(fmt.get("duration") or 0),
        "sample_rate": int(st.get("sample_rate") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
    }


def find_clean_segment(src: Path) -> tuple[float, float] | None:
    """在前 SCAN_WINDOW 秒里找一段最长的连续有声区间。"""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-ss", "0", "-t", str(SCAN_WINDOW), "-i", str(src),
         "-af", f"silencedetect=noise={SILENCE_DB}dB:d={MIN_SILENCE}",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=600,
    )
    out = proc.stderr or ""
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", out)]

    segs: list[tuple[float, float]] = []
    prev = 0.0
    for i, st in enumerate(starts):
        segs.append((prev, st))
        prev = ends[i] if i < len(ends) else st
    segs.append((prev, SCAN_WINDOW))

    usable = [(a, b) for a, b in segs if b - a >= MIN_SEG]
    if not usable:
        return None
    return max(usable, key=lambda x: x[1] - x[0])


def extract(src: Path, dst: Path, start: float, take: float = TAKE) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-ss", f"{start:.3f}", "-t", f"{take:.3f}", "-i", str(src),
         "-ac", "1", "-ar", "44100",
         "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True, timeout=600,
    )
    return proc.returncode == 0 and dst.exists() and dst.stat().st_size > 1000


def main() -> int:
    for d in (NARRATOR, CHARACTER, REJECTED, CLIPS, BGM, SFX, LONG_FORM):
        d.mkdir(parents=True, exist_ok=True)

    manifest: dict = {"built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "voices": [], "bgm": [], "sfx": [], "long_form": []}

    # ---------------------------------------------------------- 1. 归档现有音色参考
    print("=== 1. 归档现有音色参考 ===")
    if REVIEW.exists():
        data = json.loads(REVIEW.read_text(encoding="utf-8"))
        refs = [a for a in data["assets"] if a["category"] == "voice_ref"]
        for a in refs:
            src = Path(a["path"])
            if not src.exists():
                continue
            # ★ 时长 >60 s 一律不算音色参考 —— 那是整段节目/歌曲，
            #   之前被"时长在 3–25 s"之外的规则漏判，混进了 A 级
            if a["seconds"] >= 60:
                continue
            import re as _re
            # ★ 短剧成片切片（clip01_ep03_seg01）能当音色参考但质量差，单独放
            is_clip = bool(_re.match(r"clip\d+_ep\d+", src.stem))
            good = a["grade"] in ("A", "B", "C")
            dest_dir = CLIPS if is_clip else (CHARACTER if good else REJECTED)
            dest = dest_dir / f"[{a['grade']}]{src.stem}{src.suffix}"
            try:
                shutil.copy2(src, dest)
            except OSError as exc:
                print(f"  复制失败 {src.name}: {exc}")
                continue
            manifest["voices"].append({
                "file": str(dest.relative_to(RES)),
                "grade": a["grade"], "seconds": a["seconds"],
                "sample_rate": a["sample_rate"], "bit_rate": a["bit_rate"],
                "source": str(src), "reasons": a["reasons"],
            })
        good_n = sum(1 for v in manifest["voices"] if v["grade"] in ("A", "B", "C"))
        print(f"  归档 {len(manifest['voices'])} 个（可用 {good_n}，不合格 {len(manifest['voices'])-good_n}）")

        # BGM / SFX
        for a in data["assets"]:
            if a["category"] == "bgm" and a["seconds"] < 600:
                src = Path(a["path"])
                dest = BGM / src.name
                if src.exists() and not dest.exists():
                    try:
                        shutil.copy2(src, dest)
                        manifest["bgm"].append({"file": dest.name,
                                                 "seconds": a["seconds"],
                                                 "source": str(src)})
                    except OSError:
                        pass
            elif a["category"] == "sfx":
                src = Path(a["path"])
                dest = SFX / src.name
                if src.exists() and not dest.exists():
                    try:
                        shutil.copy2(src, dest)
                        manifest["sfx"].append({"file": dest.name, "source": str(src)})
                    except OSError:
                        pass
        print(f"  BGM 复制 {len(manifest['bgm'])} 个，SFX {len(manifest['sfx'])} 个")

    # ---------------------------------------------------------- 2. 长音频提取
    print("\n=== 2. 从长音频提取旁白样本 ===")
    long_index: list[dict] = []
    taken = 0
    for d in LONG_AUDIO_DIRS:
        if not d.exists():
            continue
        files = sorted(d.glob("*.mp3"))
        print(f"  {d.name}: {len(files)} 个")
        for f in files:
            info = _probe(f)
            entry = {"source": str(f), "seconds": info.get("seconds", 0),
                     "sample_rate": info.get("sample_rate", 0)}
            # 每个目录抽 2 个做样本，其余只建索引
            if taken < 3 and (files.index(f) % max(1, len(files) // 3) == 0):
                seg = find_clean_segment(f)
                if seg:
                    a, b = seg
                    take = min(TAKE, b - a)
                    dest = NARRATOR / f"{d.name}_{f.stem[:28]}.wav"
                    if extract(f, dest, a, take):
                        entry["extracted"] = {
                            "file": str(dest.relative_to(RES)),
                            "from": round(a, 2), "take": round(take, 2),
                        }
                        manifest["voices"].append({
                            "file": str(dest.relative_to(RES)),
                            "grade": "A", "seconds": round(take, 2),
                            "sample_rate": 44100, "source": str(f),
                            "reasons": ["从长音频提取，干净段"],
                        })
                        taken += 1
                        print(f"    ✅ {f.stem[:30]} → {take:.1f}s")
            long_index.append(entry)

    (LONG_FORM / "index.json").write_text(
        json.dumps(long_index, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["long_form"] = {"count": len(long_index),
                             "index": str((LONG_FORM / "index.json").relative_to(RES))}
    print(f"  长音频索引 {len(long_index)} 条（不复制文件，只记录路径与可提取段）")

    # ---------------------------------------------------------- 3. 清单
    (RES / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== 汇总 ===")
    print(f"  音色  {len(manifest['voices'])} 个（其中 A 级 "
          f"{sum(1 for v in manifest['voices'] if v['grade']=='A')}）")
    print(f"  BGM   {len(manifest['bgm'])} 个")
    print(f"  SFX   {len(manifest['sfx'])} 个")
    print(f"  长音频 {len(long_index)} 条索引")
    clips = [v for v in manifest["voices"] if "episode_clips" in v["file"]]
    print(f"  成片切片 {len(clips)} 个（音色参考质量差，不建议做主角）")
    clips = [v for v in manifest["voices"] if "episode_clips" in v["file"]]
    print(f"  成片切片 {len(clips)} 个（音色参考质量差，不建议做主角）")
    print(f"\n资源库: {RES}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
