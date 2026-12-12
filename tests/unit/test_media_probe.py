"""ffprobe 封装单测（规范 §16.1：音频时长处理）。

用真实的 ffmpeg 生成音频再探测 —— 不 mock。
理由：这个模块的存在价值就是「拿到真实元数据」，用假数据测等于没测。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from autodrama.services.media_probe import ProbeError, probe

FFMPEG = "ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which(FFMPEG) is None, reason="ffmpeg not installed"
)


def _make_wav(path: Path, seconds: float, freq: int = 440) -> None:
    subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={seconds}",
            "-ar",
            "24000",
            "-ac",
            "1",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )


@requires_ffmpeg
def test_probe_reads_real_audio_duration(tmp_path: Path):
    wav = tmp_path / "tone.wav"
    _make_wav(wav, seconds=3.0)

    info = probe(wav)
    assert info.has_audio is True
    assert info.has_video is False
    assert info.duration_seconds is not None
    # 允许编码器带来的微小误差，但必须量级正确
    assert 2.8 <= info.duration_seconds <= 3.2
    assert info.sample_rate == 24000
    assert info.channels == 1
    assert info.size_bytes > 0


@requires_ffmpeg
def test_probe_reads_video_stream_metadata(tmp_path: Path):
    mp4 = tmp_path / "clip.mp4"
    subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=640x360:rate=24:duration=2",
            "-pix_fmt",
            "yuv420p",
            str(mp4),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )

    info = probe(mp4)
    assert info.has_video is True
    assert info.width == 640
    assert info.height == 360
    assert info.resolution == "640x360"
    assert info.fps is not None and abs(info.fps - 24.0) < 0.5


def test_probe_missing_file_raises(tmp_path: Path):
    with pytest.raises(ProbeError, match="file not found"):
        probe(tmp_path / "nope.wav")


def test_probe_empty_file_raises(tmp_path: Path):
    p = tmp_path / "empty.wav"
    p.write_bytes(b"")
    with pytest.raises(ProbeError, match="empty"):
        probe(p)


@requires_ffmpeg
def test_probe_rejects_non_media(tmp_path: Path):
    p = tmp_path / "notmedia.wav"
    p.write_bytes(b"this is definitely not audio")
    with pytest.raises(ProbeError):
        probe(p)
