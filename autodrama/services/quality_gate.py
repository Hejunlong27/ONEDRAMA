"""质量门（规范 §12.4）。

规范明确：「质量检查未通过时，不能直接将项目标记为成功。」

因此本模块返回**结构化检查结果**，而不是一个 bool。调用方必须看到
每一项检查的具体数据才能判断问题在哪。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from autodrama.render.ffmpeg import RenderProfile
from autodrama.services.media_probe import ProbeError, probe


@dataclass(slots=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    severity: str = "error"  # error | warning


@dataclass(slots=True)
class QualityReport:
    checks: list[CheckResult] = field(default_factory=list)
    media: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """只要有任何 error 级检查未通过，整体即不通过。"""
        return all(c.ok for c in self.checks if c.severity == "error")

    @property
    def errors(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.ok and c.severity == "error"]

    @property
    def warnings(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.ok and c.severity == "warning"]

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "checks": [
                {"name": c.name, "ok": c.ok, "detail": c.detail, "severity": c.severity}
                for c in self.checks
            ],
            "media": self.media,
        }


def check_output(
    path: str | Path,
    *,
    profile: RenderProfile,
    expected_duration: float | None = None,
    duration_tolerance_seconds: float = 1.0,
    require_audio: bool = True,
    min_size_bytes: int = 1024,
) -> QualityReport:
    """对最终成片做自动化检查。"""
    rep = QualityReport()
    p = Path(path)

    rep.checks.append(
        CheckResult(
            "file_exists",
            p.exists(),
            str(p) if p.exists() else f"missing: {p}",
        )
    )
    if not p.exists():
        return rep

    size = p.stat().st_size
    rep.checks.append(
        CheckResult("file_non_empty", size >= min_size_bytes, f"{size} bytes")
    )

    try:
        info = probe(p)
    except ProbeError as exc:
        rep.checks.append(CheckResult("decodable", False, str(exc)))
        return rep

    rep.checks.append(CheckResult("decodable", True, f"container={info.container}"))
    rep.media = {
        "duration_seconds": info.duration_seconds,
        "resolution": info.resolution,
        "fps": info.fps,
        "video_codec": info.codec_name,
        "sample_rate": info.sample_rate,
        "channels": info.channels,
        "has_audio": info.has_audio,
        "has_video": info.has_video,
        "size_bytes": info.size_bytes,
    }

    rep.checks.append(CheckResult("has_video_stream", info.has_video, str(info.width)))
    rep.checks.append(
        CheckResult(
            "has_audio_stream",
            info.has_audio if require_audio else True,
            f"audio={info.has_audio}",
            severity="error" if require_audio else "warning",
        )
    )
    rep.checks.append(
        CheckResult(
            "resolution_matches",
            info.width == profile.width and info.height == profile.height,
            f"{info.resolution} vs expected {profile.width}x{profile.height}",
        )
    )
    fps_ok = info.fps is not None and abs(info.fps - profile.fps) < 0.6
    rep.checks.append(
        CheckResult("fps_matches", fps_ok, f"{info.fps} vs expected {profile.fps}")
    )

    if expected_duration is not None:
        actual = info.duration_seconds or 0.0
        delta = abs(actual - expected_duration)
        rep.checks.append(
            CheckResult(
                "duration_within_tolerance",
                delta <= duration_tolerance_seconds,
                f"actual={actual:.3f}s expected={expected_duration:.3f}s "
                f"delta={delta:.3f}s tol={duration_tolerance_seconds}s",
            )
        )

    return rep
