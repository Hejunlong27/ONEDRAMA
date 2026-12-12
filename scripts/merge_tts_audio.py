"""把逐句配音拼成一条可直接听的音频（不出画面）。

用途：只想试听解说效果时，跳过出图/出视频/渲染，直接从 `audio/timeline.json`
拼一条 mp3。段间静音取 timeline 里的实际间隔（前后片段的 start/end 差），
不是拍一个固定值 —— 否则听感节奏跟成片对不上。

用法：
    python scripts/merge_tts_audio.py luowang
    python scripts/merge_tts_audio.py luowang --out my.mp3 --bitrate 128k
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_RATE = 44100


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {' '.join(cmd[:6])}…\n{proc.stderr[-800:]}")


def _silence(seconds: float, out: Path) -> Path:
    _run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono",
            "-t", f"{max(0.0, seconds):.3f}",
            "-c:a", "pcm_s16le", str(out),
        ]
    )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把逐句配音拼成一条音频")
    ap.add_argument("slug", help="项目 slug")
    ap.add_argument("--out", default=None, help="输出文件（默认 render/解说_试听.mp3）")
    ap.add_argument("--bitrate", default="128k")
    args = ap.parse_args(argv)

    project = ROOT / "work" / "projects" / args.slug
    timeline_path = project / "audio" / "timeline.json"
    if not timeline_path.exists():
        print(f"× 缺少 {timeline_path}，先跑 tts 阶段", file=sys.stderr)
        return 2
    data = json.loads(timeline_path.read_text(encoding="utf-8"))
    segments = data.get("segments") or []
    if not segments:
        print("× timeline.json 里没有段落", file=sys.stderr)
        return 3

    out = Path(args.out) if args.out else project / "render" / "解说_试听.mp3"
    out.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="onedrama_merge_") as tmp:
        tmpdir = Path(tmp)
        parts: list[Path] = []
        for i, seg in enumerate(segments):
            src = Path(seg["audio_path"])
            if not src.exists():
                print(f"× 第 {i + 1} 段音频丢了: {src}", file=sys.stderr)
                return 4
            fixed = tmpdir / f"{i:04d}.wav"
            _run(
                [
                    "ffmpeg", "-y", "-i", str(src),
                    "-ar", str(SAMPLE_RATE), "-ac", "1",
                    "-c:a", "pcm_s16le", str(fixed),
                ]
            )
            parts.append(fixed)

            # 段间静音：用下一段的 start 减本段的 end，取真实间隔
            if i + 1 < len(segments):
                gap = float(segments[i + 1]["start_seconds"]) - float(seg["end_seconds"])
                if gap > 0.01:
                    parts.append(_silence(gap, tmpdir / f"gap_{i:04d}.wav"))

        listfile = tmpdir / "list.txt"
        listfile.write_text(
            "\n".join(f"file '{p.as_posix()}'" for p in parts),
            encoding="utf-8",
        )
        _run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
                "-c:a", "libmp3lame", "-b:a", args.bitrate, str(out),
            ]
        )

    total = float(data.get("total_seconds") or 0)
    print(f"√ {len(segments)} 段 / {total:.1f}s → {out} ({out.stat().st_size / 1024:.0f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
