"""时间轴编辑：按句/按镜重生成，并**重算后续时间戳**。

## 这里最容易出错的地方

改一句配音的时长，后面所有句子的起止时间都要跟着平移；否则音画会从改动点
开始整体错位，而且越往后错得越多 —— 这种错误在成片里看不出来，只有对字幕
时才发现。

所以本模块的唯一原则：**任何改动之后，整条时间轴从头重算一遍**，
而不是「只改这一段」。

## 两种粒度

| 粒度 | 重跑什么 | 影响范围 |
|---|---|---|
| 音频（句子级） | 只重合成这一句 | 该句的进度条位置，后续整体平移 |
| 画面（镜头级） | 该句所属镜头的图/视频 | 镜头内容，时间不变（时长由音频决定） |

画面重生成永远以**镜头**为单位，因为图/视频是整镜的资源；一句台词换画面
没有意义（一个镜头下往往有多句）。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from autodrama.core.zones import ZoneConfig, zones


class TimelineEditError(RuntimeError):
    pass


@dataclass(slots=True)
class TimelineSegment:
    segment_id: str
    shot_id: str
    text: str
    audio_path: str
    duration_seconds: float
    start_seconds: float
    end_seconds: float
    speaker: str = "narrator"
    speaker_name: str = "旁白"
    kind: str = "narration"
    pacing: str = "normal"
    voice_id: str = ""
    #: 该镜头是否已有画面/视频（供 UI 显示配对状态）
    has_image: bool = False
    has_video: bool = False


@dataclass(slots=True)
class TimelineView:
    slug: str
    total_seconds: float = 0.0
    segments: list[TimelineSegment] = field(default_factory=list)
    shots: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "total_seconds": round(self.total_seconds, 3),
            "segments": [asdict(s) for s in self.segments],
            "shots": self.shots,
            "counts": {
                "segments": len(self.segments),
                "shots": len(self.shots),
                "dialogues": sum(1 for s in self.segments if s.kind == "dialogue"),
            },
        }


def _project_dir(slug: str, zone: ZoneConfig | None = None) -> Path:
    return (zone or zones()).project_dir(slug)


def load_timeline(slug: str, *, zone: ZoneConfig | None = None) -> TimelineView:
    """读 timeline.json 并补上「这一句所属镜头有没有画面」的状态。"""
    base = _project_dir(slug, zone)
    path = base / "audio" / "timeline.json"
    if not path.exists():
        raise TimelineEditError(f"缺少 {path} —— 先跑 tts 阶段生成时间轴")

    raw = json.loads(path.read_text(encoding="utf-8"))
    view = TimelineView(slug=slug, total_seconds=float(raw.get("total_seconds") or 0))

    for item in raw.get("segments", []):
        shot_id = item.get("shot_id", "")
        view.segments.append(
            TimelineSegment(
                segment_id=item["segment_id"],
                shot_id=shot_id,
                text=item.get("text", ""),
                audio_path=item.get("audio_path", ""),
                duration_seconds=float(item.get("duration_seconds") or 0),
                start_seconds=float(item.get("start_seconds") or 0),
                end_seconds=float(item.get("end_seconds") or 0),
                speaker=item.get("speaker", "narrator"),
                speaker_name=item.get("speaker_name", "旁白"),
                kind=item.get("kind", "narration"),
                pacing=item.get("pacing", "normal"),
                voice_id=item.get("voice_id", ""),
                has_image=(base / "images" / f"{shot_id}.png").exists(),
                has_video=(base / "videos" / f"{shot_id}.mp4").exists(),
            )
        )

    # 按镜头聚合，给 UI 展示「一个镜头配了几句」
    grouped: dict[str, dict[str, Any]] = {}
    for seg in view.segments:
        shot = grouped.setdefault(
            seg.shot_id,
            {
                "shot_id": seg.shot_id,
                "segments": 0,
                "start_seconds": seg.start_seconds,
                "end_seconds": seg.end_seconds,
                "has_image": seg.has_image,
                "has_video": seg.has_video,
                "speakers": [],
            },
        )
        shot["segments"] += 1
        shot["end_seconds"] = seg.end_seconds
        if seg.speaker_name not in shot["speakers"]:
            shot["speakers"].append(seg.speaker_name)
    view.shots = list(grouped.values())
    return view


def _write_timeline(base: Path, segments: list[TimelineSegment], gap_seconds: float) -> Path:
    """改动后从头重算整条时间轴，绝不增量平移。"""
    cursor = 0.0
    payload: list[dict[str, Any]] = []
    for seg in segments:
        step_gap = gap_seconds * 0.6 if seg.kind == "dialogue" else gap_seconds
        start = cursor
        end = start + seg.duration_seconds
        seg.start_seconds = round(start, 4)
        seg.end_seconds = round(end, 4)
        payload.append(
            {
                "segment_id": seg.segment_id,
                "shot_id": seg.shot_id,
                "text": seg.text,
                "audio_path": seg.audio_path,
                "duration_seconds": round(seg.duration_seconds, 4),
                "start_seconds": seg.start_seconds,
                "end_seconds": seg.end_seconds,
                "pacing": seg.pacing,
                "speaker": seg.speaker,
                "speaker_name": seg.speaker_name,
                "kind": seg.kind,
                "voice_id": seg.voice_id,
            }
        )
        cursor = end + step_gap

    target = base / "audio" / "timeline.json"
    target.write_text(
        json.dumps(
            {"total_seconds": round(cursor, 4), "segments": payload},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return target


def regenerate_audio(
    slug: str,
    segment_ids: list[str],
    *,
    zone: ZoneConfig | None = None,
    tts_url: str | None = None,
    gap_seconds: float = 0.12,
    progress: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """只重合成选中的句子，然后重算整条时间轴。"""
    from autodrama.providers.tts.indextts import IndexTTS25Provider
    from autodrama.services.production import _emotion_from_hint, _tts_request
    from autodrama.services.voice_library import VoiceLibrary

    zone = zone or zones()
    base = _project_dir(slug, zone)
    view = load_timeline(slug, zone=zone)
    progress = progress or (lambda pct, msg: None)

    wanted = set(segment_ids)
    targets = [s for s in view.segments if s.segment_id in wanted]
    if not targets:
        raise TimelineEditError(f"没有匹配的片段：{segment_ids}")

    lib = VoiceLibrary(zone.work_root / "voices")
    provider = IndexTTS25Provider(
        base_url=tts_url or os.environ.get("IDX_TTS_URL", "http://127.0.0.1:9880"),
        weights_dir=str(zone.model_optional("indextts_25") or ""),
    )
    health = provider.health_check()
    if not health.get("ready"):
        raise TimelineEditError(
            "IndexTTS 未就绪：" + "; ".join(health.get("reasons") or ["未知"])
        )

    changes: list[dict[str, Any]] = []
    for i, seg in enumerate(targets, 1):
        if not seg.voice_id:
            raise TimelineEditError(f"片段 {seg.segment_id} 没有绑定音色，先跑 voices 阶段")
        ref = lib.resolve_audio(seg.voice_id)
        out = Path(seg.audio_path)
        result = provider.synthesize(
            request=_tts_request(seg.text, str(ref), _emotion_from_hint("")),
            output_path=out,
        )
        if not result.ok:
            raise TimelineEditError(f"{seg.segment_id} 重生成失败: {result.error_message}")
        old = seg.duration_seconds
        seg.duration_seconds = float(result.duration_seconds or 0)
        changes.append(
            {
                "segment_id": seg.segment_id,
                "old_seconds": round(old, 3),
                "new_seconds": round(seg.duration_seconds, 3),
            }
        )
        seg.has_image = (base / "images" / f"{seg.shot_id}.png").exists()
        progress(int(i / len(targets) * 100), f"重生成 {i}/{len(targets)}")

    _write_timeline(base, view.segments, gap_seconds)
    return {"regenerated": len(targets), "changes": changes}


def invalidate_visuals(
    slug: str,
    segment_ids: list[str],
    *,
    scope: str = "both",
    zone: ZoneConfig | None = None,
) -> dict[str, Any]:
    """删掉选中句所属镜头的图/视频，让下一次 images/videos 阶段重做。

    为什么是「删文件」而不是「标记脏」：现有阶段都以「文件存在即复用」为准，
    标记位需要额外状态机，反而容易出现「标记了没重跑」的半脏状态。
    删文件的语义最直白：文件没了，必然会重做。
    """
    if scope not in ("image", "video", "both"):
        raise TimelineEditError(f"scope 只能是 image/video/both，收到 {scope!r}")
    base = _project_dir(slug, zone)
    view = load_timeline(slug, zone=zone)
    wanted = {s.shot_id for s in view.segments if s.segment_id in set(segment_ids)}
    if not wanted:
        raise TimelineEditError("没有匹配的片段")

    removed: list[str] = []
    for shot_id in sorted(wanted):
        if scope in ("image", "both"):
            for suffix in (".png", ".jpg"):
                p = base / "images" / f"{shot_id}{suffix}"
                if p.exists():
                    p.unlink()
                    removed.append(str(p))
        if scope in ("video", "both"):
            p = base / "videos" / f"{shot_id}.mp4"
            if p.exists():
                p.unlink()
                removed.append(str(p))
    # 画面换了，旧的渲染分段也失效
    work = base / "render" / "work"
    if work.exists():
        for shot_id in wanted:
            for p in work.glob(f"{shot_id}.*"):
                p.unlink()
                removed.append(str(p))
    return {"shots": sorted(wanted), "removed": removed}
