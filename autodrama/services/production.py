"""项目状态机与阶段编排。

## 设计原则（对得起"可恢复"这三个字）

1. **每个阶段独立可重跑**。下游产物存在即复用，改一句台词不会重出全部图。
2. **状态只落 `project.json` 一份**。原子写（tmp + replace），不存在「写了一半」。
3. **阶段失败留痕**：`error` 字段记原始异常摘要，`logs/` 留全量日志。
4. **不猜外部条件**。缺 LLM key、缺工作流、缺服务，都直接抛带修复指引的错误，
   而不是产出一个空壳产物让下游莫名其妙地失败。

## 阶段与产物

    ingest    source/text.md          原文
    analyze   story/story.json        故事 bible + 镜头计划（含 narration/emotion）
    script    script/lines.json       解说稿（按镜头展平，可编辑）
    segment   script/segments.json    逐句拆段（IndexTTS 的合成单元）
    images    images/<shot>.png       分镜图
    videos    videos/<shot>.mp4       视频片段
    voices    voices/index.json       音色库（设计或导入）
    tts       audio/<seg>.wav + audio/timeline.json（句级时间戳）
    render    render/final.mp4        成片（烧字幕）
"""

from __future__ import annotations

import json
import os
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from autodrama.core.zones import ZoneConfig, zones

#: 阶段顺序即依赖顺序。UI 按这个顺序渲染进度条。
STAGES: tuple[str, ...] = (
    "ingest",
    "analyze",
    "script",
    "segment",
    "images",
    "videos",
    "voices",
    "tts",
    "render",
)

STAGE_LABELS: dict[str, str] = {
    "ingest": "导入原文",
    "analyze": "分析小说·生成分镜",
    "script": "解说稿",
    "segment": "拆句",
    "images": "分镜出图",
    "videos": "视频片段",
    "voices": "音色",
    "tts": "配音（逐句）",
    "render": "拼接·烧字幕",
}


class StageError(RuntimeError):
    """阶段执行失败。消息必须能指向修复动作。"""


# --------------------------------------------------------------------- 状态


@dataclass(slots=True)
class StageRecord:
    status: str = "pending"  # pending | running | done | failed
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    summary: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ProjectState:
    slug: str
    title: str
    created_at: float
    updated_at: float
    #: 用户可改的运行参数（画风、章数、音色分配等）
    settings: dict[str, Any] = field(default_factory=dict)
    stages: dict[str, StageRecord] = field(default_factory=dict)

    @property
    def current_stage(self) -> str | None:
        for name in STAGES:
            if self.stages.get(name, StageRecord()).status != "done":
                return name
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "settings": self.settings,
            "current_stage": self.current_stage,
            "stages": {k: asdict(v) for k, v in self.stages.items()},
        }


class ProjectStore:
    """工作区里的项目集合。每个项目一个目录 + 一份 project.json。"""

    def __init__(self, zone: ZoneConfig | None = None) -> None:
        self.zone = zone or zones()

    # ------------------------------------------------------------------ 读写

    def _path(self, slug: str) -> Path:
        return self.zone.project_dir(slug) / "project.json"

    def exists(self, slug: str) -> bool:
        return self._path(slug).exists()

    def load(self, slug: str) -> ProjectState:
        path = self._path(slug)
        if not path.exists():
            raise StageError(f"项目不存在: {slug}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        stages = {
            k: StageRecord(**v) for k, v in (raw.get("stages") or {}).items() if isinstance(v, dict)
        }
        for name in STAGES:
            stages.setdefault(name, StageRecord())
        return ProjectState(
            slug=raw["slug"],
            title=raw.get("title", raw["slug"]),
            created_at=raw.get("created_at", time.time()),
            updated_at=raw.get("updated_at", time.time()),
            settings=raw.get("settings") or {},
            stages=stages,
        )

    def save(self, state: ProjectState) -> None:
        state.updated_at = time.time()
        base = self.zone.ensure_project(state.slug)
        payload = state.to_dict()
        payload["stages"] = {k: asdict(v) for k, v in state.stages.items()}
        tmp = base / "project.json.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(base / "project.json")

    def create(self, slug: str, title: str = "", settings: dict[str, Any] | None = None) -> ProjectState:
        if self.exists(slug):
            raise StageError(f"项目已存在: {slug}")
        now = time.time()
        state = ProjectState(
            slug=slug,
            title=title or slug,
            created_at=now,
            updated_at=now,
            settings=settings or {},
            stages={name: StageRecord() for name in STAGES},
        )
        self.save(state)
        return state

    def list(self) -> list[dict[str, Any]]:
        root = self.zone.work_root / "projects"
        if not root.exists():
            return []
        out: list[dict[str, Any]] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not (child / "project.json").exists():
                continue
            try:
                out.append(self.load(child.name).to_dict())
            except Exception:  # noqa: BLE001 - 一个坏项目不该让列表整体 500
                out.append({"slug": child.name, "title": child.name, "broken": True})
        return out

    def delete(self, slug: str) -> None:
        """只允许删工作区内的项目目录，防路径穿越。"""
        base = self.zone.project_dir(slug)
        if not base.exists():
            raise StageError(f"项目不存在: {slug}")
        if base.parent != (self.zone.work_root / "projects").resolve():
            raise StageError(f"拒绝删除工作区外的目录: {base}")
        import shutil

        shutil.rmtree(base)


# --------------------------------------------------------------------- 阶段上下文


@dataclass(slots=True)
class StageContext:
    """一次阶段执行的全部上下文。所有外部依赖都从这里拿，方便测试替换。"""

    state: ProjectState
    zone: ZoneConfig
    options: dict[str, Any] = field(default_factory=dict)
    #: 进度回调 (百分比 0-100, 说明文字)
    progress: Callable[[int, str], None] = lambda pct, msg: None

    @property
    def dir(self) -> Path:
        return self.zone.project_dir(self.state.slug)

    def sub(self, name: str) -> Path:
        path = self.dir / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def read_json(self, relative: str) -> Any:
        path = self.dir / relative
        if not path.exists():
            raise StageError(
                f"缺少上游产物 {relative}。先跑前一个阶段（顺序: {' → '.join(STAGES)}）"
            )
        return json.loads(path.read_text(encoding="utf-8"))

    def write_json(self, relative: str, payload: Any) -> Path:
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


# --------------------------------------------------------------------- 执行器


def run_stage(
    slug: str,
    stage: str,
    *,
    store: ProjectStore | None = None,
    options: dict[str, Any] | None = None,
    progress: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """执行一个阶段并落盘状态。异常向上抛，但状态先记 failed。"""
    if stage not in STAGES:
        raise StageError(f"未知阶段 {stage!r}；可用: {STAGES}")
    store = store or ProjectStore()
    state = store.load(slug)
    ctx = StageContext(
        state=state,
        zone=store.zone,
        options=options or {},
        progress=progress or (lambda pct, msg: None),
    )

    record = state.stages[stage]
    record.status = "running"
    record.started_at = time.time()
    record.error = None
    store.save(state)

    log_dir = ctx.sub("logs")
    log_path = log_dir / f"{stage}.log"

    try:
        handler = _HANDLERS[stage]
        summary = handler(ctx) or {}
        record.status = "done"
        record.summary = summary
        record.finished_at = time.time()
        log_path.write_text(
            json.dumps(
                {"stage": stage, "ok": True, "summary": summary, "finished_at": record.finished_at},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return summary
    except Exception as exc:  # noqa: BLE001 - 失败要留痕再抛
        record.status = "failed"
        record.error = f"{type(exc).__name__}: {exc}"
        record.finished_at = time.time()
        log_path.write_text(
            json.dumps(
                {
                    "stage": stage,
                    "ok": False,
                    "error": record.error,
                    "traceback": traceback.format_exc()[-4000:],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        raise
    finally:
        store.save(state)


# --------------------------------------------------------------------- 各阶段


def _stage_ingest(ctx: StageContext) -> dict[str, Any]:
    """导入原文。来源二选一：options.text（API 直传）或已存在的 source/text.md。"""
    text = (ctx.options.get("text") or "").strip()
    target = ctx.sub("source") / "text.md"
    if text:
        target.write_text(text, encoding="utf-8")
    elif not target.exists():
        raise StageError(
            "没有原文。两种给法：POST 里带 {\"text\": \"...\"}，"
            "或先把文件放到 source/text.md 再重跑本阶段。"
        )
    body = target.read_text(encoding="utf-8")
    if len(body) < 200:
        raise StageError(f"原文太短（{len(body)} 字），至少 200 字才能分析出结构")
    ctx.progress(100, f"已导入 {len(body)} 字")
    return {"chars": len(body), "path": str(target)}


def _stage_analyze(ctx: StageContext) -> dict[str, Any]:
    """跑故事引擎，产出 story.json（bible + 每个镜头的 narration/emotion）。"""
    from autodrama.providers.llm.client import LLMClient, LLMNotConfigured
    from autodrama.services.story_engine.llm_pipeline import StoryPipeline

    api_key = ctx.options.get("llm_api_key") or os.environ.get("LLM_API_KEY", "")
    base_url = ctx.options.get("llm_base_url") or os.environ.get(
        "LLM_BASE_URL", "https://maas.qianwenaiapi.com/compatible-mode/v1"
    )
    model = ctx.options.get("llm_model") or os.environ.get("LLM_MODEL", "qwen-plus")
    if not api_key:
        raise LLMNotConfigured(
            "缺少 LLM_API_KEY。在 .env 或环境变量里配置（OpenAI 兼容端点即可）"
        )

    source = (ctx.dir / "source" / "text.md").read_text(encoding="utf-8")
    n_chapters = int(ctx.options.get("n_chapters") or ctx.state.settings.get("n_chapters") or 3)

    llm = LLMClient(base_url=base_url, api_key=api_key, model=model)
    pipeline = StoryPipeline(
        llm,
        on_stage=lambda stage, detail, extra: ctx.progress(0, f"{stage}: {detail}"),
    )
    pkg = pipeline.run(source, n_chapters=n_chapters)
    if not pkg.ok:
        problems = "; ".join(f"{i.code}: {i.detail}" for i in pkg.issues if i.severity == "error")
        raise StageError(f"故事结构校验未通过: {problems}")

    shots: list[dict[str, Any]] = []
    for scene_id, plans in pkg.shots.items():
        for plan in plans:
            shots.append(asdict(plan))

    payload = {
        "bible": asdict(pkg.bible),
        "chapters": [asdict(c) for c in pkg.chapters],
        "shots": shots,
        "originality": pkg.originality,
        "llm_usage": pkg.llm_usage,
    }
    ctx.write_json("story/story.json", payload)
    ctx.progress(100, f"{len(shots)} 个镜头")
    return {"shots": len(shots), "chapters": len(pkg.chapters), "llm_usage": pkg.llm_usage}


def _stage_script(ctx: StageContext) -> dict[str, Any]:
    """把镜头解说词展平成可编辑的解说稿。不调 LLM —— 词已在 analyze 生成。"""
    story = ctx.read_json("story/story.json")
    lines: list[dict[str, Any]] = []
    for shot in story.get("shots", []):
        narration = (shot.get("narration") or "").strip()
        if not narration:
            raise StageError(
                f"镜头 {shot.get('shot_id')} 没有 narration。"
                f"说明 analyze 阶段的解说词生成漏了该镜头 —— 重跑 analyze。"
            )
        lines.append(
            {
                "shot_id": shot["shot_id"],
                "order_index": shot.get("order_index", 0),
                "text": narration,
                "emotion": shot.get("emotion", ""),
                "pacing": shot.get("pacing", "normal"),
                "speaker": shot.get("speaker_id") or "narrator",
                "duration_target_seconds": shot.get("duration_target_seconds"),
            }
        )
    lines.sort(key=lambda item: item["order_index"])
    ctx.write_json("script/lines.json", {"lines": lines})
    chars = sum(len(item["text"]) for item in lines)
    ctx.progress(100, f"{len(lines)} 句 / {chars} 字")
    return {"lines": len(lines), "chars": chars}


def _stage_segment(ctx: StageContext) -> dict[str, Any]:
    """逐句拆段 —— IndexTTS 的合成单元，也是字幕的天然时间单位。"""
    from autodrama.providers.tts.segmenter import split_respecting_quotes

    script = ctx.read_json("script/lines.json")
    out: list[dict[str, Any]] = []
    for line in script["lines"]:
        segments = split_respecting_quotes(line["text"])
        for idx, seg in enumerate(segments):
            out.append(
                {
                    "segment_id": f"{line['shot_id']}_{idx:02d}",
                    "shot_id": line["shot_id"],
                    "text": seg.text if hasattr(seg, "text") else str(seg),
                    "emotion": line.get("emotion", ""),
                    "speaker": line.get("speaker", "narrator"),
                    "pacing": line.get("pacing", "normal"),
                }
            )
    if not out:
        raise StageError("拆句结果为空 —— 检查 script/lines.json 的 text 字段")
    ctx.write_json("script/segments.json", {"segments": out})
    ctx.progress(100, f"{len(out)} 段")
    return {"segments": len(out)}


def _stage_images(ctx: StageContext) -> dict[str, Any]:
    """分镜出图（ComfyUI，支持多实例）。"""
    from autodrama.core.instances import InstanceRegistry
    from autodrama.providers.image.comfyui import ComfyUIClient
    from autodrama.providers.video.comfy_video import IMAGE_WORKFLOW_DIR, VideoWorkflow, _http

    story = ctx.read_json("story/story.json")
    style = ctx.options.get("style") or ctx.state.settings.get("style") or "cel-shading"
    workflow_name = ctx.options.get("image_workflow") or "qwen_image_21"
    workflow = VideoWorkflow.load(workflow_name, directory=IMAGE_WORKFLOW_DIR)

    registry = InstanceRegistry()
    out_dir = ctx.sub("images")
    done: list[str] = []
    shots = story.get("shots", [])

    for i, shot in enumerate(shots, 1):
        prompt = shot.get("image_prompt") or shot.get("visual_content") or ""
        if not prompt:
            raise StageError(f"镜头 {shot['shot_id']} 没有 image_prompt")
        target = out_dir / f"{shot['shot_id']}.png"
        if target.exists():
            done.append(shot["shot_id"])
            ctx.progress(int(i / max(1, len(shots)) * 100), f"复用已有图 {i}/{len(shots)}")
            continue

        api = workflow.apply({"prompt": prompt, "seed": shot.get("order_index")})

        def _run(instance, api=api, target=target) -> str:
            resp = _http(
                instance,
                "/prompt",
                method="POST",
                body=json.dumps(
                    {"prompt": api, "client_id": f"onedrama-{uuid.uuid4().hex[:8]}"}
                ).encode("utf-8"),
                timeout=180,
            )
            if not isinstance(resp, dict) or not resp.get("prompt_id"):
                raise StageError(f"出图提交失败: {str(resp)[:200]}")
            client = ComfyUIClient(instance.endpoint, timeout=instance.timeout_seconds)
            entry = client.wait_for(resp["prompt_id"], timeout=instance.timeout_seconds)
            images = client.extract_images(entry)
            if not images:
                raise StageError("历史记录里没有图片产物")
            client.download_image(images[0], target)
            return str(target)

        registry.run_with_failover("image", _run)
        done.append(shot["shot_id"])
        ctx.progress(int(i / max(1, len(shots)) * 100), f"出图 {i}/{len(shots)}")

    return {"images": len(done), "style": style, "workflow": workflow_name}


def _stage_videos(ctx: StageContext) -> dict[str, Any]:
    """视频片段（MiniMax H3，走多实例池）。"""
    from autodrama.core.instances import InstanceRegistry
    from autodrama.providers.video.comfy_video import ComfyVideoProvider, VideoRequest

    story = ctx.read_json("story/story.json")
    provider = ComfyVideoProvider(InstanceRegistry())
    out_dir = ctx.sub("videos")
    workflow = ctx.options.get("video_workflow") or "minimax_h3"

    done = 0
    shots = story.get("shots", [])
    for i, shot in enumerate(shots, 1):
        target = out_dir / f"{shot['shot_id']}.mp4"
        if target.exists():
            done += 1
            continue
        first_frame = ctx.dir / "images" / f"{shot['shot_id']}.png"
        request = VideoRequest(
            shot_id=shot["shot_id"],
            prompt=shot.get("video_prompt") or shot.get("visual_content") or "",
            output_path=target,
            workflow_name=workflow,
            first_frame=first_frame if first_frame.exists() else None,
            duration_seconds=shot.get("duration_target_seconds"),
        )
        result = provider.generate(request)
        if not result.ok:
            raise StageError(
                f"镜头 {shot['shot_id']} 视频生成失败: {result.error_code}: {result.error_message}"
            )
        done += 1
        ctx.progress(int(i / max(1, len(shots)) * 100), f"视频 {i}/{len(shots)}")
    return {"videos": done, "workflow": workflow}


def _stage_voices(ctx: StageContext) -> dict[str, Any]:
    """音色阶段只做「确认」：音色库里必须已有可用音色并完成分配。

    真正的设计动作在 /api/voices/design 里（交互式试听），不在流水线里 ——
    设计需要人听，不适合无人值守跑。
    """
    from autodrama.services.voice_library import VoiceLibrary

    lib = VoiceLibrary(ctx.zone.work_root / "voices")
    voices = lib.list()
    if not voices:
        raise StageError(
            "音色库为空。先在「音色」页设计或导入至少一条音色，再跑本阶段"
        )
    mapping = ctx.state.settings.get("voice_map") or {}
    if not mapping:
        # 没分配就默认全部用第一条，并记进 settings 让用户能改
        mapping = {"narrator": voices[0].id}
        ctx.state.settings["voice_map"] = mapping

    missing = [vid for vid in mapping.values() if not lib.get(vid).ready]
    if missing:
        raise StageError(f"分配的音色文件缺失: {missing}")
    ctx.progress(100, f"{len(voices)} 条音色可用")
    return {"voices": len(voices), "map": mapping}


def _stage_tts(ctx: StageContext) -> dict[str, Any]:
    """逐句配音 —— 字幕时间戳就在这一步天然产生（实测时长累加）。"""
    from autodrama.providers.tts.indextts import IndexTTS25Provider
    from autodrama.providers.tts.base import EmotionSpec
    from autodrama.services.voice_library import VoiceLibrary

    segments = ctx.read_json("script/segments.json")["segments"]
    lib = VoiceLibrary(ctx.zone.work_root / "voices")
    voice_map: dict[str, str] = ctx.state.settings.get("voice_map") or {}

    provider = IndexTTS25Provider(
        base_url=ctx.options.get("tts_url")
        or os.environ.get("IDX_TTS_URL", "http://127.0.0.1:9880"),
        weights_dir=str(ctx.zone.model_optional("indextts_25") or ""),
    )
    health = provider.health_check()
    if not health.get("ready"):
        raise StageError(
            "IndexTTS 服务未就绪: " + "; ".join(health.get("reasons") or ["未知原因"])
            + "。启动方式: python scripts/indextts_server.py"
        )

    audio_dir = ctx.sub("audio")
    timeline: list[dict[str, Any]] = []
    cursor = 0.0
    gap = float(ctx.options.get("gap_seconds") or 0.12)

    for i, seg in enumerate(segments, 1):
        voice_id = voice_map.get(seg["speaker"]) or next(iter(voice_map.values()), "")
        if not voice_id:
            raise StageError("voice_map 为空，先跑 voices 阶段")
        ref = lib.resolve_audio(voice_id)
        out = audio_dir / f"{seg['segment_id']}.wav"
        emotion = None
        if seg.get("emotion"):
            emotion = EmotionSpec(label="neutral", text_hint=seg["emotion"])

        result = provider.synthesize(
            request=_tts_request(seg["text"], str(ref), emotion),
            output_path=out,
        )
        if not result.ok:
            raise StageError(f"第 {i} 段配音失败: {result.error_message}")

        dur = float(result.duration_seconds or 0)
        timeline.append(
            {
                "segment_id": seg["segment_id"],
                "shot_id": seg["shot_id"],
                "text": seg["text"],
                "audio_path": str(out),
                "duration_seconds": round(dur, 4),
                "start_seconds": round(cursor, 4),
                "end_seconds": round(cursor + dur, 4),
                "pacing": seg.get("pacing", "normal"),
            }
        )
        cursor += dur + gap
        ctx.progress(int(i / max(1, len(segments)) * 100), f"配音 {i}/{len(segments)}")

    ctx.write_json("audio/timeline.json", {"total_seconds": round(cursor, 4), "segments": timeline})
    return {"segments": len(timeline), "total_seconds": round(cursor, 3)}


def _tts_request(text: str, voice_id: str, emotion: Any) -> Any:
    from autodrama.providers.tts.base import TTSRequest

    return TTSRequest(text=text, voice_id=voice_id, emotion=emotion, speed=1.0)


def _stage_render(ctx: StageContext) -> dict[str, Any]:
    """拼接 + 按逐句实测时间戳烧字幕。"""
    from autodrama.render.pipeline import render_timeline
    from autodrama.services.timeline import Motion, Shot, compile_timeline

    timeline_data = ctx.read_json("audio/timeline.json")
    # story.json 只用来补 pacing 之类的元数据；timeline.json 已自带 pacing，
    # 所以这里缺了不影响出片 —— 不要为了一个可选字段卡住整条渲染。
    try:
        story = ctx.read_json("story/story.json")
    except StageError:
        story = {"shots": []}

    shots_meta = {s["shot_id"]: s for s in story.get("shots", [])}
    # 按镜头聚合音频，保持镜头顺序
    order: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for seg in timeline_data["segments"]:
        sid = seg["shot_id"]
        if sid not in grouped:
            grouped[sid] = []
            order.append(sid)
        grouped[sid].append(seg)

    shot_objs: list[Shot] = []
    audio_map: dict[str, Any] = {}
    from autodrama.services.timeline import AudioClip

    for sid in order:
        segs = grouped[sid]
        video = ctx.dir / "videos" / f"{sid}.mp4"
        image = ctx.dir / "images" / f"{sid}.png"
        meta = shots_meta.get(sid, {})
        clips: list[str] = []
        for seg in segs:
            aid = seg["segment_id"]
            clips.append(aid)
            audio_map[aid] = AudioClip(
                audio_id=aid,
                file_path=Path(seg["audio_path"]),
                duration_seconds=float(seg["duration_seconds"]),
                text=seg["text"],
            )
        shot_objs.append(
            Shot(
                shot_id=sid,
                image_path=image if image.exists() else video,
                audio_ids=clips,
                motion=Motion.KEN_BURNS_IN,
                generated_video_path=video if video.exists() else None,
                is_generated_dynamic=video.exists(),
                pacing=meta.get("pacing", "normal"),
            )
        )

    width = int(ctx.state.settings.get("width") or 1080)
    height = int(ctx.state.settings.get("height") or 1920)
    fps = int(ctx.state.settings.get("fps") or 24)
    tl = compile_timeline(
        shot_objs, audio_map, fps=fps, width=width, height=height,
        gap_seconds=float(ctx.options.get("gap_seconds") or 0.12),
    )

    out = ctx.dir / "render" / "final.mp4"
    # 用逐句实测起止时间生成字幕（比镜头均分精确到句）
    from autodrama.services.subtitle import SubtitleCue

    line_cues = [
        SubtitleCue(
            index=i,
            start=float(seg["start_seconds"]),
            end=float(seg["end_seconds"]),
            text=seg["text"],
            style="hook" if seg.get("pacing") == "hook" else ("fast" if seg.get("pacing") == "fast" else ""),
        )
        for i, seg in enumerate(timeline_data["segments"], start=1)
        if seg.get("text")
    ]
    report = render_timeline(tl, out, work_dir=ctx.sub("render") / "work", cues=line_cues)
    if not report.ok:
        raise StageError(f"渲染失败于 {report.failed_stage}: {report.error}")
    ctx.progress(100, f"{report.subtitle_count} 条字幕")
    return {
        "output": str(report.output_path),
        "subtitles": report.subtitle_count,
        "duration_seconds": round(tl.total_duration, 3),
        "segments_rendered": report.segments_rendered,
    }


_HANDLERS: dict[str, Callable[[StageContext], dict[str, Any]]] = {
    "ingest": _stage_ingest,
    "analyze": _stage_analyze,
    "script": _stage_script,
    "segment": _stage_segment,
    "images": _stage_images,
    "videos": _stage_videos,
    "voices": _stage_voices,
    "tts": _stage_tts,
    "render": _stage_render,
}
