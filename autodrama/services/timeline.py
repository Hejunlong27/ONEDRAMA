"""时间线编译（规范 §11.4）。

核心原则：**以真实音频时长作为唯一时间基准。**

基础项目的做法是按字数估算每段时长再把画面凑上去，这在长篇里必然累积误差，
最终出现空镜、截断、音画不同步。这里改成：先拿到每段音频的 ffprobe 实测时长，
再由音频反推每个镜头的起止时间。

编译规则（显式、可审计，不允许隐式兜底）：
  1. 一个镜头的时长 = 其所有音频片段实测时长之和（+ 间隔静音）
  2. 若镜头有最短时长要求且音频不足 → 按 `PadPolicy` 明确处理
  3. 若音频超出镜头预算 → 默认**不裁剪音频**（裁掉旁白比画面拉长严重得多），
     而是让镜头变长，并在报告里标出超预算镜头
  4. 重叠片段不重复计算覆盖秒数（规范 §9.2）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from autodrama.services.media_probe import MediaInfo, ProbeError, probe


class TimelineError(RuntimeError):
    """时间线无法编译（缺音频、时长为零等）。"""


class PadPolicy(str, Enum):
    """当镜头音频时长不足时的处理策略。"""

    #: 用静音补齐到目标时长（画面停留更久）
    SILENCE = "silence"
    #: 接受不足，按实际音频长度出片
    ACCEPT_SHORT = "accept_short"
    #: 延长到目标时长，但用画面运动填充（不补音频）
    HOLD_FRAME = "hold_frame"


class Motion(str, Enum):
    """静态画面的运动策略（L0 层）。规范 §9.1：默认低成本方案。"""

    NONE = "none"
    #: 缓慢推近
    KEN_BURNS_IN = "kenburns_in"
    #: 缓慢拉远
    KEN_BURNS_OUT = "kenburns_out"
    #: 左→右平移
    PAN_LEFT = "pan_left"
    #: 右→左平移
    PAN_RIGHT = "pan_right"
    #: 上→下
    PAN_DOWN = "pan_down"

    @property
    def is_dynamic_generated(self) -> bool:
        """★ 生成式动态视频（L3）与「静态+轻运动」（L0）必须分开计数。

        规范 §9.2 要求同时记录两个覆盖率口径，且重叠片段不能重复计算。
        """
        return False


@dataclass(slots=True)
class AudioClip:
    audio_id: str
    file_path: Path
    #: ffprobe 实测时长。None 表示尚未探测 —— 编译时会被拦下
    duration_seconds: float | None = None
    speaker_id: str = "narrator"
    text: str = ""
    info: MediaInfo | None = field(default=None, repr=False)


@dataclass(slots=True)
class Shot:
    shot_id: str
    image_path: Path
    audio_ids: list[str] = field(default_factory=list)
    motion: Motion = Motion.KEN_BURNS_IN
    #: 目标时长（秒）。None 表示完全由音频决定
    duration_target_seconds: float | None = None
    #: L3 生成式动态视频才有值 —— 用于覆盖率口径区分
    generated_video_path: Path | None = None
    is_generated_dynamic: bool = False
    #: ★ 节奏档位 hook|fast|normal|beat|hold —— 决定字幕样式与视觉强调
    pacing: str = "normal"


@dataclass(slots=True)
class TimelineItem:
    shot_id: str
    start_seconds: float
    end_seconds: float
    image_path: Path
    motion: Motion
    audio_paths: list[Path]
    subtitle_text: str | None = None
    speaker_id: str = "narrator"
    generated_video_path: Path | None = None
    is_generated_dynamic: bool = False
    #: ★ 节奏档位 —— 字幕按它选样式（hook 放大变色）
    pacing: str = "normal"

    @property
    def duration(self) -> float:
        return self.end_seconds - self.start_seconds


@dataclass(slots=True)
class Timeline:
    items: list[TimelineItem] = field(default_factory=list)
    fps: int = 24
    width: int = 1920
    height: int = 1080
    #: 编译过程中的告警（超预算、补静音等），必须呈现给用户而不是吞掉
    warnings: list[str] = field(default_factory=list)

    @property
    def total_duration(self) -> float:
        return self.items[-1].end_seconds if self.items else 0.0

    def dynamic_coverage_generated(self) -> float:
        """生成式动态视频覆盖率（规范 §9.2 口径 A）。"""
        if not self.items or self.total_duration <= 0:
            return 0.0
        seconds = sum(i.duration for i in self.items if i.is_generated_dynamic)
        return min(1.0, seconds / self.total_duration)

    def dynamic_coverage_motion(self) -> float:
        """存在可识别运动的秒数占比（规范 §9.2 口径 B）。

        注意：Ken Burns 平移缩放算「运动」但**不算**「生成式动态」。
        两个口径必须分开报，否则会系统性地高估 L3 产出。
        """
        if not self.items or self.total_duration <= 0:
            return 0.0
        seconds = sum(
            i.duration for i in self.items if i.motion is not Motion.NONE
        )
        return min(1.0, seconds / self.total_duration)

    def summary(self) -> dict:
        return {
            "items": len(self.items),
            "total_duration_seconds": round(self.total_duration, 3),
            "fps": self.fps,
            "resolution": f"{self.width}x{self.height}",
            "coverage_generated_dynamic": round(self.dynamic_coverage_generated(), 4),
            "coverage_motion": round(self.dynamic_coverage_motion(), 4),
            "warnings": list(self.warnings),
        }


def probe_audio(clip: AudioClip) -> AudioClip:
    """用 ffprobe 填实音频时长。缺文件或非法音频直接报错，不猜。"""
    try:
        info = probe(clip.file_path)
    except ProbeError as exc:
        raise TimelineError(f"audio {clip.audio_id} unreadable: {exc}") from exc
    if not info.has_audio:
        raise TimelineError(f"audio {clip.audio_id} has no audio stream")
    if not info.duration_seconds or info.duration_seconds <= 0:
        raise TimelineError(f"audio {clip.audio_id} reports non-positive duration")

    clip.info = info
    clip.duration_seconds = info.duration_seconds
    return clip


def compile_timeline(
    shots: list[Shot],
    audio: dict[str, AudioClip],
    *,
    fps: int = 24,
    width: int = 1920,
    height: int = 1080,
    gap_seconds: float = 0.0,
    pad_policy: PadPolicy = PadPolicy.ACCEPT_SHORT,
    min_shot_seconds: float = 0.5,
) -> Timeline:
    """把镜头计划编译成绝对时间轴。"""
    tl = Timeline(fps=fps, width=width, height=height)
    if not shots:
        raise TimelineError("no shots to compile")

    cursor = 0.0
    for shot in shots:
        clips = [audio[a] for a in shot.audio_ids if a in audio]
        unknown = [a for a in shot.audio_ids if a not in audio]
        if unknown:
            raise TimelineError(f"shot {shot.shot_id} references unknown audio: {unknown}")

        measured = 0.0
        for c in clips:
            if c.duration_seconds is None:
                raise TimelineError(
                    f"audio {c.audio_id} has no measured duration — "
                    "call probe_audio() first (禁止按字数推算时间线)"
                )
            measured += c.duration_seconds
        if len(clips) > 1:
            measured += gap_seconds * (len(clips) - 1)

        # ---- 决定镜头实际时长
        duration = measured
        target = shot.duration_target_seconds
        if target is not None:
            if measured < target:
                if pad_policy is PadPolicy.SILENCE:
                    duration = target
                    tl.warnings.append(
                        f"{shot.shot_id}: 音频 {measured:.2f}s < 目标 {target:.2f}s，"
                        f"补静音至目标时长"
                    )
                elif pad_policy is PadPolicy.HOLD_FRAME:
                    duration = target
                    tl.warnings.append(
                        f"{shot.shot_id}: 音频 {measured:.2f}s < 目标 {target:.2f}s，"
                        f"延长画面（不补音频）"
                    )
                else:
                    tl.warnings.append(
                        f"{shot.shot_id}: 音频 {measured:.2f}s < 目标 {target:.2f}s，"
                        f"按实际时长出片"
                    )
            elif measured > target:
                # ★ 不裁音频 —— 裁掉旁白比画面拉长严重得多
                tl.warnings.append(
                    f"{shot.shot_id}: 音频 {measured:.2f}s 超出目标 {target:.2f}s，"
                    f"已按音频实际长度延长镜头（不裁剪旁白）"
                )

        if duration < min_shot_seconds:
            raise TimelineError(
                f"shot {shot.shot_id} duration {duration:.3f}s "
                f"< min {min_shot_seconds}s"
            )

        end = cursor + duration
        tl.items.append(
            TimelineItem(
                shot_id=shot.shot_id,
                start_seconds=round(cursor, 6),
                end_seconds=round(end, 6),
                image_path=shot.generated_video_path or shot.image_path,
                motion=shot.motion,
                audio_paths=[c.file_path for c in clips],
                subtitle_text=" ".join(c.text for c in clips if c.text) or None,
                speaker_id=clips[0].speaker_id if clips else "narrator",
                generated_video_path=shot.generated_video_path,
                is_generated_dynamic=shot.is_generated_dynamic,
                pacing=getattr(shot, "pacing", "normal") or "normal",
            )
        )
        cursor = end

    return tl
