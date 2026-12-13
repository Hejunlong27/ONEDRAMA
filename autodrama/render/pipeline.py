"""端到端渲染流水线（规范 §12.3）。

流程：
    时间线 → 逐镜头影片段 → 逐镜头音轨段 → 拼接 → 混流(+字幕) → 质量门

为什么要拆成「段落级」而不是一条大命令：
  1. **增量重渲** —— 改一个镜头只重渲那一段（规范 §12.3）
  2. **可诊断** —— 哪一段坏了直接定位，不用在一条巨型 filtergraph 里找
  3. **章节级预览** —— 段本身就是可播放的预览单元
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from autodrama.render.ffmpeg import (
    RenderProfile,
    RenderResult,
    concat_segments,
    ensure_ffmpeg_available,
    mux_audio_video,
    render_audio_segment,
    render_image_segment,
)
from autodrama.render.normalize import normalize_image
from autodrama.services.quality_gate import QualityReport, check_output
from autodrama.services.subtitle import build_cues, write_ass, write_srt
from autodrama.services.timeline import Timeline


@dataclass(slots=True)
class RenderReport:
    ok: bool
    output_path: Path | None = None
    profile: RenderProfile = field(default_factory=RenderProfile)
    timeline_summary: dict = field(default_factory=dict)
    segments_rendered: int = 0
    segments_reused: int = 0
    failed_stage: str | None = None
    error: str | None = None
    commands: list[str] = field(default_factory=list)
    subtitle_srt: Path | None = None
    subtitle_ass: Path | None = None
    #: 实际生成的字幕条数 —— 用于核对字幕有没有丢
    subtitle_count: int = 0
    quality: QualityReport | None = None

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "output": str(self.output_path) if self.output_path else None,
            "segments_rendered": self.segments_rendered,
            "segments_reused": self.segments_reused,
            "failed_stage": self.failed_stage,
            "error": self.error,
            "profile": self.profile.to_dict(),
            "timeline": self.timeline_summary,
            "subtitle_count": self.subtitle_count,
            "quality": self.quality.to_dict() if self.quality else None,
        }


def render_timeline(
    timeline: Timeline,
    output_path: str | Path,
    *,
    work_dir: str | Path | None = None,
    profile: RenderProfile | None = None,
    burn_subtitles: bool = True,
    write_subtitle_files: bool = True,
    require_subtitles: bool = True,
    reuse_existing_segments: bool = True,
    ffmpeg_bin: str = "ffmpeg",
    cues: list | None = None,
    subtitle_style: dict | None = None,
) -> RenderReport:
    """把时间线渲染成最终 MP4。

    Args:
        cues: 显式字幕条目（`SubtitleCue` 列表）。**传了就用它，不再从镜头均分**。

            为什么要这个参数：默认的 `build_cues(timeline)` 只能拿到「镜头级」
            时间，一个镜头里三句话会被均分成三份，字幕和语音对不齐。
            逐句配音时每句都有 ffprobe 实测起止时间，那才是真正的字幕时间轴 ——
            由调用方（production 阶段）传进来，精度从「镜头」提到「句」。
    """
    if not timeline.items:
        return RenderReport(ok=False, error="empty timeline", failed_stage="validate")

    profile = profile or RenderProfile(
        width=timeline.width, height=timeline.height, fps=timeline.fps
    )
    out = Path(output_path)
    work = Path(work_dir) if work_dir else out.parent / f"{out.stem}_work"
    work.mkdir(parents=True, exist_ok=True)

    report = RenderReport(
        ok=False,
        output_path=out,
        profile=profile,
        timeline_summary=timeline.summary(),
    )

    ff = ensure_ffmpeg_available(ffmpeg_bin)
    if not ff.get("available"):
        report.failed_stage = "preflight"
        report.error = f"ffmpeg unavailable: {ff.get('reason')}"
        return report

    # ------------------------------------------------------------------ 1. 分段渲染
    video_segments: list[Path] = []
    audio_segments: list[Path] = []

    for item in timeline.items:
        vseg = work / f"{item.shot_id}.v.mp4"
        aseg = work / f"{item.shot_id}.a.m4a"

        if reuse_existing_segments and vseg.exists() and aseg.exists():
            video_segments.append(vseg)
            audio_segments.append(aseg)
            report.segments_reused += 1
            continue

        # ★ 渲染前标准化（规范 §12.1）：原始分镜图可能是 2560×1440 的 PNG，
        #   直接喂 zoompan 会导致 ffmpeg 解码缓冲分配失败。
        #   先统一成 1.25 倍输出尺寸的高质量 JPEG，内存占用大幅下降。
        norm_img = work / "normalized" / f"{item.shot_id}.jpg"
        if not norm_img.exists():
            nr = normalize_image(
                item.image_path, norm_img,
                width=int(profile.width * 1.25), height=int(profile.height * 1.25),
                ffmpeg_bin=ffmpeg_bin,
            )
            if not nr.ok:
                report.failed_stage = f"normalize:{item.shot_id}"
                report.error = nr.error
                return report

        res = render_image_segment(
            norm_img,
            item.motion,
            item.duration,
            vseg,
            profile,
            ffmpeg_bin=ffmpeg_bin,
        )
        report.commands.append(res.command_line())
        if not res.ok:
            report.failed_stage = f"video_segment:{item.shot_id}"
            report.error = res.error
            return report

        ares = render_audio_segment(
            item.audio_paths,
            item.duration,
            aseg,
            profile,
            ffmpeg_bin=ffmpeg_bin,
        )
        report.commands.append(ares.command_line())
        if not ares.ok:
            report.failed_stage = f"audio_segment:{item.shot_id}"
            report.error = ares.error
            return report

        video_segments.append(vseg)
        audio_segments.append(aseg)
        report.segments_rendered += 1

    # ------------------------------------------------------------------ 2. 拼接
    silent_video = work / f"{out.stem}.silent.mp4"
    res = concat_segments(
        video_segments, silent_video, profile=profile,
        ffmpeg_bin=ffmpeg_bin, work_dir=work,
    )
    report.commands.append(res.command_line())
    if not res.ok:
        report.failed_stage = "concat_video"
        report.error = res.error
        return report

    full_audio = work / f"{out.stem}.audio.m4a"
    res = concat_segments(
        audio_segments, full_audio, profile=profile,
        ffmpeg_bin=ffmpeg_bin, work_dir=work,
    )
    report.commands.append(res.command_line())
    if not res.ok:
        report.failed_stage = "concat_audio"
        report.error = res.error
        return report

    # ------------------------------------------------------------------ 3. 字幕
    ass_path: Path | None = None
    #: 注意不要用 `cues` 作局部变量名 —— 会遮蔽入参（踩过一次：传了句级 cues
    #: 却被空列表覆盖，最后报「没有字幕」）
    final_cues: list = []
    if write_subtitle_files or burn_subtitles:
        # ★ 有显式句级 cues 就绝不再走镜头均分 —— 那是精度倒退
        final_cues = list(cues) if cues is not None else build_cues(timeline)
        if final_cues:
            report.subtitle_srt = write_srt(final_cues, work / f"{out.stem}.srt")
            # 字幕样式全部由调用方给（字体 / 字号 / 锚点）。这里不设默认值：
            # 默认值写死在两处就会打架，前端改一处、渲染用另一处。
            style_kwargs: dict = {
                "width": profile.width,
                "height": profile.height,
            }
            if subtitle_style:
                style_kwargs.update(
                    {k: v for k, v in subtitle_style.items() if v is not None}
                )
            report.subtitle_ass = write_ass(
                final_cues, work / f"{out.stem}.ass", **style_kwargs
            )
            if burn_subtitles:
                ass_path = report.subtitle_ass
        elif burn_subtitles and require_subtitles:
            # ★ 要求烧字幕却一条都没有 —— 这是**静默失败**：
            #   成片照样能出、质量门也能过，但整片没有字幕。
            #   最常见的根因：构造 AudioClip 时忘了传 `text`，
            #   于是 TimelineItem.subtitle_text 全是 None。
            #   宁可在这里停下，也不要交一个没字幕的片子出去。
            report.failed_stage = "subtitle_empty"
            report.error = (
                "burn_subtitles=True 但时间线没有任何字幕文本。"
                "检查 AudioClip.text 是否为空（TimelineItem.subtitle_text "
                "由 clips 的 text 拼接而来）。"
            )
            return report

    # ------------------------------------------------------------------ 4. 混流
    res = mux_audio_video(
        silent_video,
        full_audio,
        out,
        profile=profile,
        subtitle_path=ass_path,
        ffmpeg_bin=ffmpeg_bin,
    )
    report.commands.append(res.command_line())
    if not res.ok:
        report.failed_stage = "mux"
        report.error = res.error
        return report

    # ------------------------------------------------------------------ 5. 质量门
    report.quality = check_output(
        out,
        profile=profile,
        expected_duration=timeline.total_duration,
        require_audio=True,
    )
    if not report.quality.passed:
        report.failed_stage = "quality_gate"
        report.error = "; ".join(f"{c.name}: {c.detail}" for c in report.quality.errors)
        return report

    report.subtitle_count = len(final_cues)
    report.ok = True
    return report
