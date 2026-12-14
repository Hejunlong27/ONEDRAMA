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

import shutil
import subprocess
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
    # plan 是唯一「先算再干」的阶段：把 story.json 换算成分集、镜头表、成本估算，
    # 交给人审阅修改后才继续。放在 analyze 之后、cast 之前 ——
    # 角色与台词归属依赖镜头内容，如果等到 cast 之后再改分集，台词会被重切一遍。
    "plan",
    "cast",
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
    "plan": "制作方案·分集与预算",
    "cast": "角色识别·台词归属",
    "script": "解说稿",
    "segment": "拆句",
    "images": "分镜出图",
    "videos": "视频片段",
    "voices": "音色分配",
    "tts": "配音（逐句·多角色）",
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


def _llm_config(ctx: StageContext) -> tuple[str, str, str]:
    """解析 LLM 连接三要素：api_key / base_url / model。

    优先级：阶段 options > 环境变量 > `.env`（经 Settings 读取）。

    ## 为什么要走 Settings 而不是只读 os.environ

    `.env` 由 pydantic-settings 加载，**不会写回 os.environ**。所以只读
    `os.environ["LLM_API_KEY"]` 的代码在「.env 里配了 key」的机器上仍然报
    「缺少 LLM_API_KEY」—— 用户会看着 `.env` 一脸问号。systemd 用
    `EnvironmentFile` 的机器碰不到这个问题，本机和开发机必碰。

    返回空 api_key 表示未配置，由调用方决定抛错还是降级。
    """
    api_key = str(ctx.options.get("llm_api_key") or os.environ.get("LLM_API_KEY") or "")
    base_url = str(ctx.options.get("llm_base_url") or os.environ.get("LLM_BASE_URL") or "")
    model = str(ctx.options.get("llm_model") or os.environ.get("LLM_MODEL") or "")

    if not api_key or not base_url or not model:
        try:
            from autodrama.core.config import Settings

            conf = Settings()
            if not api_key and conf.llm_api_key:
                api_key = conf.llm_api_key.get_secret_value()
            base_url = base_url or conf.llm_base_url or ""
            model = model or conf.llm_model or ""
        except Exception:  # noqa: BLE001 - 配置读不到就只用 env，不阻断
            pass

    return api_key, base_url or "https://maas.qianwenaiapi.com/compatible-mode/v1", model or "qwen-plus"


def _stage_analyze(ctx: StageContext) -> dict[str, Any]:
    """跑故事引擎，产出 story.json（bible + 每个镜头的 narration/emotion）。"""
    from autodrama.providers.llm.client import LLMClient, LLMNotConfigured
    from autodrama.services.story_engine.llm_pipeline import StoryPipeline

    api_key, base_url, model = _llm_config(ctx)
    if not api_key:
        raise LLMNotConfigured(
            "缺少 LLM_API_KEY。在 .env 或环境变量里配置（OpenAI 兼容端点即可）"
        )

    source = (ctx.dir / "source" / "text.md").read_text(encoding="utf-8")
    # 章数是「用户明确要几章」还是「没说过，按单篇默认 3 章」——两者必须区分。
    # 分卷时 n_chapters 被当成**全篇总章数**，若把默认的 3 也带进去，
    # 100 万字切 9 卷就变成「每卷 0.3 章」→ 每卷保底 1 章，全片只有 9 章。
    explicit_chapters = ctx.options.get("n_chapters") or ctx.state.settings.get("n_chapters")
    auto_chapters = not bool(explicit_chapters)
    n_chapters = int(explicit_chapters) if explicit_chapters else 3

    llm = LLMClient(base_url=base_url, api_key=api_key, model=model)
    pipeline = StoryPipeline(
        llm,
        on_stage=lambda stage, detail, extra: ctx.progress(0, f"{stage}: {detail}"),
    )

    # ---- 分卷：原文超过单次可读量时必须切，否则只有一个头（前 14000 字）会被读到
    from autodrama.services.story_engine.chunked import (
        MAX_SOURCE_CHARS_PER_CHUNK,
        run_chunked,
    )

    want_chunked = ctx.options.get("chunked")
    if want_chunked is None:
        want_chunked = len(source) > MAX_SOURCE_CHARS_PER_CHUNK
    chunked_report: dict[str, Any] | None = None

    if want_chunked and len(source) > MAX_SOURCE_CHARS_PER_CHUNK:
        result = run_chunked(
            pipeline,
            source,
            # 分卷时 n_chapters 是**全篇总章数**，各卷按字数比例分。
            # 不这么算的话，14 卷各要 3 章 → 42 章，每章被摊到 3 个镜头，节奏会碎。
            # 传 None 让 chunked 自己按「约 4000 字一章」推算。
            # 没显式指定就传 None，让 chunked 按「约 4000 字一章」自己推算
            total_chapters=None if auto_chapters else n_chapters,
            max_chunks=int(ctx.options.get("max_chunks") or 200),
            on_progress=ctx.progress,
        )
        if not result.ok:
            raise StageError(
                "分卷分析没有产出镜头: " + "; ".join(result.issues[:3] or ["未知原因"])
            )
        payload = dict(result.payload)
        payload["chunk_meta"] = {
            "chunks": result.chunks,
            "ok_chunks": result.ok_chunks,
            "failed_chunks": result.failed_chunks,
            "elapsed_seconds": result.elapsed_seconds,
            "issues": result.issues,
        }
        chunked_report = payload["chunk_meta"]
        shots = payload.get("shots") or []
        if result.issues:
            ctx.progress(0, "分卷提示: " + " / ".join(result.issues[:2]))
    else:
        # embed_style=False：画风留到出图阶段合成。理由见 StoryPipeline.run 的 docstring ——
        # 烧进 story.json 的话，换一次画风就得重跑 analyze（LLM 花钱又慢）。
        pkg = pipeline.run(source, n_chapters=n_chapters, embed_style=False)
        if not pkg.ok:
            problems = "; ".join(f"{i.code}: {i.detail}" for i in pkg.issues if i.severity == "error")
            raise StageError(f"故事结构校验未通过: {problems}")

        shots = []
        for scene_id, plans in pkg.shots.items():
            for plan in plans:
                shots.append(asdict(plan))
        payload = {
            "bible": asdict(pkg.bible),
            "chapters": [asdict(c) for c in pkg.chapters],
            "originality": pkg.originality,
            "llm_usage": pkg.llm_usage,
        }

    # ★ 覆盖度必须落盘并在界面上说出来。
    #   S1 分析阶段对原文有硬截断（`stage1_analyze` 的 max_chars=14000），
    #   也就是说 20 万字的小说**只用前 7%**。这个截断原本是静默的 ——
    #   使用者会以为自己在做 120 分钟的长片，实际只覆盖了开头。
    if chunked_report and "coverage" in payload:
        coverage = payload["coverage"]
    else:
        # 未分卷：S1 只读了前 14000 字，这里如实记下来（别静默）
        analyzed_chars = min(len(source), 14000)
        coverage = {
            "source_chars": len(source),
            "analyzed_chars": analyzed_chars,
            "ratio": round(analyzed_chars / max(1, len(source)), 4),
            "truncated": len(source) > analyzed_chars,
        }

    payload["shots"] = shots
    payload["coverage"] = coverage
    ctx.write_json("story/story.json", payload)
    ctx.progress(100, f"{len(shots)} 个镜头")

    result: dict[str, Any] = {
        "shots": len(shots),
        "chapters": len(payload.get("chapters") or []),
        "llm_usage": payload.get("llm_usage") or {},
        "chunked": bool(chunked_report),
    }
    if chunked_report:
        result["chunk_meta"] = chunked_report
    if coverage.get("truncated"):
        result["coverage_warning"] = (
            f"原文 {coverage['source_chars']} 字，实际分析 {coverage['analyzed_chars']} 字"
            f"（{coverage['ratio'] * 100:.1f}%）。有卷失败或被预算截断。"
        )
        ctx.progress(
            100,
            f"⚠ 只覆盖了原文的 {coverage['ratio'] * 100:.1f}% —— 看分卷提示",
        )
    return result


def _stage_plan(ctx: StageContext) -> dict[str, Any]:
    """把 story.json 换算成「制作方案」，并落成可审阅、可编辑的 plan/plan.json。

    ## 为什么这一步不花 GPU 也不花 token

    全是纯计算：字数 → 时长、时长 → 分集、镜头数 × 实测速率 → 工时与盘占用。
    成本为零，所以在流水线最前面就能给使用者一个「要不要这么干」的判断依据。

    ## 重跑时怎么对待人工修改

    方案是人改过的，重跑不能静默覆盖 —— 那等于把审阅白做。所以：

      - 已有 plan.json 时，把人工改过的**镜头字段**（时长/解说词/画面提示词/节奏）
        搬进新方案，再按新时长重新分集
      - 人工删掉的镜头，如果同一份原文（字数一致）就不复活
      - 集数是算出来的，永远以本次分集结果为准（改了某镜时长，集数当然可能变）

    ## 为什么顺手写回 story.json

    cast / script / images / videos 都读 story.json。方案里的 `episode_no` 和
    `duration_target_seconds` 必须在那个文件里才算生效。写回去，下游零改动。
    """
    from autodrama.services.project_plan import (
        EDITABLE_SHOT_FIELDS,
        apply_plan,
        build_plan,
        plan_summary,
    )
    from autodrama.services.style_library import resolve_style

    story = ctx.read_json("story/story.json")
    source_path = ctx.dir / "source" / "text.md"
    source_chars = len(source_path.read_text(encoding="utf-8")) if source_path.exists() else 0

    settings = ctx.state.settings
    style = resolve_style(settings)

    try:
        disk_free_gb = round(shutil.disk_usage(str(ctx.zone.work_root)).free / 1e9, 1)
    except OSError:
        disk_free_gb = None

    # 有配音时间轴就用实测时长 —— 估算只为「还没配音时」服务。
    # 实测与估算能差 39%（ep_test：8 镜估 28 秒，实际 39 秒），
    # 用错会让分集少一集，渲染时才被发现。
    measured_seconds: dict[str, float] = {}
    try:
        timeline_data = ctx.read_json("audio/timeline.json")
        for seg in timeline_data.get("segments") or []:
            sid = str(seg.get("shot_id") or "")
            if sid:
                measured_seconds[sid] = measured_seconds.get(sid, 0.0) + float(
                    seg.get("duration_seconds") or 0.0
                )
    except StageError:
        measured_seconds = {}

    plan = build_plan(
        story,
        settings,
        source_chars=source_chars,
        style=style,
        disk_free_gb=disk_free_gb,
        measured_seconds=measured_seconds,
        coverage=(story.get("coverage") or None),
    )

    # ---- 继承上一版方案里的人工修改
    plan_path = ctx.dir / "plan" / "plan.json"
    inherited = 0
    if plan_path.exists():
        try:
            previous = json.loads(plan_path.read_text(encoding="utf-8"))
            prev_shots = {str(x.get("shot_id")): x for x in (previous.get("shots") or [])}
            same_source = int(previous.get("source_chars") or 0) == source_chars
            kept: list[dict[str, Any]] = []
            for shot in plan["shots"]:
                edit = prev_shots.get(shot["shot_id"])
                if edit is None and same_source and prev_shots:
                    # 同一份原文里上一版没有这镜 = 使用者删掉了
                    continue
                if edit:
                    for field in EDITABLE_SHOT_FIELDS:
                        if field == "episode_no":  # 集数重新算，不吃旧值
                            continue
                        # 有配音实测时不吃旧的 seconds：那是上一版的**估算**，
                        # 不是人改的。吃掉它会让「实测 39 秒」被「估 28 秒」永久覆盖。
                        if field == "seconds" and measured_seconds.get(shot["shot_id"]):
                            continue
                        if field in edit:
                            shot[field] = edit[field]
                    inherited += 1
                kept.append(shot)
            if kept:
                plan["shots"] = kept
                from autodrama.services.project_plan import group_episodes

                seconds_per_episode = float(plan["target"]["episode_minutes"]) * 60.0
                plan["episodes"] = group_episodes(plan["shots"], seconds_per_episode)
                ep_of = {sid: ep["no"] for ep in plan["episodes"] for sid in ep["shot_ids"]}
                for shot in plan["shots"]:
                    shot["episode_no"] = ep_of.get(shot["shot_id"], 1)
        except (StageError, ValueError, OSError):
            # 旧方案坏了不该拦住重跑
            pass

    # ---- 落盘：方案 + 写回 story
    ctx.write_json("plan/plan.json", plan)
    story = apply_plan(story, plan)
    ctx.write_json("story/story.json", story)

    est = plan["estimate"]
    ctx.progress(100, plan_summary(plan))
    return {
        "shots": est["shots"],
        "episodes": est["episodes"],
        "minutes": est["total_minutes"],
        "gpu_hours": est["gpu_hours_total"],
        "disk_gb": est["disk_with_work_gb"],
        "resolution": est["resolution"],
        "style": style["name"],
        "warnings": plan["warnings"],
        "inherited_edits": inherited,
    }


def _stage_cast(ctx: StageContext) -> dict[str, Any]:
    """识别角色 + 把原文拆成「旁白 / 台词」并归属说话人。

    有 story.json 就用它的角色表（LLM 产出，准）；没有就走规则引擎兜底。
    这一步是后面多角色配音的唯一角色真相源 —— 音色、字幕、时间轴都读它。
    """
    from autodrama.services.cast import attach_shots, build_cast, read_cast, write_cast

    text = (ctx.dir / "source" / "text.md").read_text(encoding="utf-8")
    try:
        story = ctx.read_json("story/story.json")
    except StageError:
        story = {}

    bible = story.get("bible") if isinstance(story, dict) else None
    cast = build_cast(text, bible)
    attach_shots(cast.lines, story.get("shots") or [])

    # 规则引擎精确率 75%、召回 50%；按场景整段喂 LLM 实测 100%（《罗网》16/16）。
    # LLM 不可用（未配置/额度耗尽/网络）时静默保留规则结果 —— 归属不够准可以人工改，
    # 整条流水线不能因为外部服务挂了停摆。
    if ctx.options.get("llm_attribution", True):
        try:
            import os as _os

            from autodrama.providers.llm.client import LLMClient
            from autodrama.services.cast_llm import attribute_by_scenes

            api_key, base_url, model = _llm_config(ctx)
            if api_key:
                llm = LLMClient(
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    max_retries=2,
                )
                result = attribute_by_scenes(text, cast, llm, progress=ctx.progress)
                if result.failed:
                    ctx.progress(0, f"LLM 归属部分失败 {result.failed} 批，保留规则结果")
        except Exception as exc:  # noqa: BLE001 - 降级不阻断
            ctx.progress(0, f"LLM 归属跳过（{type(exc).__name__}），使用规则结果")

    # 重跑 cast 时保留已绑定的音色 —— 否则每次重抽台词都要重新设计 5 条音色，
    # 白花 5 分钟 GPU，而且新音色和之前听过的又不一样。
    old_path = ctx.dir / "cast" / "cast.json"
    if old_path.exists():
        try:
            previous = read_cast(old_path)
            by_name = {c.name: c.voice_id for c in previous.characters if c.voice_id}
            for char in cast.characters:
                if not char.voice_id and by_name.get(char.name):
                    char.voice_id = by_name[char.name]
        except Exception:  # noqa: BLE001 - 旧文件坏了不该拦住重跑
            pass
    write_cast(ctx.dir / "cast" / "cast.json", cast)

    ctx.progress(100, f"{len(cast.characters)} 角色 / {len(cast.lines)} 句")
    return {
        "characters": [{"id": c.id, "name": c.name, "mentions": c.mention_count} for c in cast.characters],
        **cast.stats,
    }


def _stage_script(ctx: StageContext) -> dict[str, Any]:
    """把 cast 里的台词展平成可编辑的解说稿（保留 speaker 与 kind）。

    有 cast.json 就以它为准（多角色）；没有则退回老的「镜头 narration」路径，
    保证老项目还能跑。
    """
    try:
        cast = ctx.read_json("cast/cast.json")
    except StageError:
        cast = None

    lines: list[dict[str, Any]] = []
    if cast and cast.get("lines"):
        name_of = {c["id"]: c["name"] for c in cast.get("characters", [])}
        for item in cast["lines"]:
            lines.append(
                {
                    "shot_id": item.get("shot_id") or "",
                    "order_index": item.get("index", 0),
                    "text": item.get("text", ""),
                    "emotion": item.get("emotion", ""),
                    "pacing": item.get("pacing", "normal"),
                    "speaker": item.get("speaker", "narrator"),
                    "speaker_name": name_of.get(item.get("speaker", ""), "旁白"),
                    "kind": item.get("kind", "narration"),
                }
            )
    else:
        story = ctx.read_json("story/story.json")
        for shot in story.get("shots", []):
            narration = (shot.get("narration") or "").strip()
            if not narration:
                raise StageError(
                    f"镜头 {shot.get('shot_id')} 没有 narration，且没有 cast.json。"
                    "先跑 cast 阶段，或重跑 analyze"
                )
            lines.append(
                {
                    "shot_id": shot["shot_id"],
                    "order_index": shot.get("order_index", 0),
                    "text": narration,
                    "emotion": shot.get("emotion", ""),
                    "pacing": shot.get("pacing", "normal"),
                    "speaker": shot.get("speaker_id") or "narrator",
                    "speaker_name": "旁白",
                    "kind": "narration",
                }
            )

    lines.sort(key=lambda item: item["order_index"])
    if not lines:
        raise StageError("解说稿为空：cast.json 与 story.json 都没有可用台词")
    ctx.write_json("script/lines.json", {"lines": lines})
    chars = sum(len(item["text"]) for item in lines)
    dialogues = sum(1 for item in lines if item["kind"] == "dialogue")
    ctx.progress(100, f"{len(lines)} 句 / {chars} 字（对白 {dialogues}）")
    return {"lines": len(lines), "chars": chars, "dialogues": dialogues}


def _stage_segment(ctx: StageContext) -> dict[str, Any]:
    """逐句拆段 —— IndexTTS 的合成单元，也是字幕的天然时间单位。"""
    from autodrama.providers.tts.segmenter import split_respecting_quotes

    script = ctx.read_json("script/lines.json")
    out: list[dict[str, Any]] = []
    # ★ segment_id 必须**全局唯一**：它同时是音频文件名和缓存键。
    #   早前用 f"{shot_id}_{idx}" 派生，虚拟镜头编号一重复就撞车，
    #   后写的段覆盖前面的 wav，听感变成「同一句反复播」—— 这个坑踩过一次。
    seq = 0
    for line in script["lines"]:
        segments = split_respecting_quotes(line["text"])
        for idx, seg in enumerate(segments):
            seq += 1
            out.append(
                {
                    "segment_id": f"seg_{seq:04d}",
                    "shot_id": line["shot_id"],
                    "text": seg.text if hasattr(seg, "text") else str(seg),
                    "emotion": line.get("emotion", ""),
                    "speaker": line.get("speaker", "narrator"),
                    # ★ 必须透传：tts 的对话间隙、时间轴的类型列、字幕样式全靠它
                    "speaker_name": line.get("speaker_name", "旁白"),
                    "kind": line.get("kind", "narration"),
                    "pacing": line.get("pacing", "normal"),
                }
            )
    if not out:
        raise StageError("拆句结果为空 —— 检查 script/lines.json 的 text 字段")
    ctx.write_json("script/segments.json", {"segments": out})
    ctx.progress(100, f"{len(out)} 段")
    return {"segments": len(out)}


def _default_image_workflow() -> str:
    """挑一个本机真有的出图工作流。

    历史上这里写死 `qwen_image_21`，而本机从来没有过这个文件 —— 于是不显式传
    `image_workflow` 的项目必失败。改成按目录探测，顺带把 moss_t2i 排在前面
    （它是当前唯一验证过 2.2MP 竖屏出图的工作流）。
    """
    from autodrama.providers.video.comfy_video import IMAGE_WORKFLOW_DIR

    preferred = ("moss_t2i", "anima_t2i")
    for name in preferred:
        if (IMAGE_WORKFLOW_DIR / f"{name}.api.json").exists():
            return name
    try:
        for path in sorted(IMAGE_WORKFLOW_DIR.glob("*.api.json")):
            return path.name[: -len(".api.json")]
    except OSError:
        pass
    raise StageError(f"没有可用的出图工作流（目录: {IMAGE_WORKFLOW_DIR}）")


def _stage_images(ctx: StageContext) -> dict[str, Any]:
    """分镜出图（ComfyUI，支持多实例）。"""
    from autodrama.core.instances import InstanceRegistry
    from autodrama.providers.image.comfyui import ComfyUIClient
    from autodrama.providers.video.comfy_video import IMAGE_WORKFLOW_DIR, VideoWorkflow, _http

    from autodrama.services.style_library import (
        CURATED_NEGATIVE,
        already_styled,
        compose_prompt,
        resolve_style,
    )

    story = ctx.read_json("story/story.json")
    # 画风在这里合成，而不是在 analyze 里。这样「换个画风重出图」不需要重跑分析，
    # 改 settings.style_id 直接重跑本阶段即可。
    style = resolve_style(ctx.state.settings, ctx.options)
    workflow_name = (
        ctx.options.get("image_workflow")
        or ctx.state.settings.get("image_workflow")
        or _default_image_workflow()
    )
    workflow = VideoWorkflow.load(workflow_name, directory=IMAGE_WORKFLOW_DIR)

    #: 反向提示词 = 通用负向 + 画风专属负向 + 本次覆盖。不出彩的图八成是没给反向词。
    negative = ", ".join(
        x for x in (CURATED_NEGATIVE, style.get("negative") or "", str(ctx.options.get("negative_prompt") or "")) if x
    )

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

        # ★ 分镜规划阶段可能已经写过画风前缀（老项目里有）。再拼一次会让同一条
        #   风格描述出现两遍，模型会加重它 —— 实测色彩偏灰、材质过锐。
        composed = prompt if already_styled(prompt, style["prompt"]) else compose_prompt(prompt, style["prompt"])
        api = workflow.apply(
            {
                "prompt": composed,
                "negative_prompt": negative,
                "seed": shot.get("order_index"),
            }
        )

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

        # 进全局串行队列：跨项目也只占一块卡（8GB 上并行只会互相换出）
        from autodrama.core.serial_queue import TaskKind, gpu_queue

        gpu_queue().run(
            lambda: registry.run_with_failover("image", _run),
            kind=TaskKind.IMAGE,
            label=f"image:{shot['shot_id']}",
            timeout_seconds=float(ctx.options.get("image_timeout") or 900),
        )
        done.append(shot["shot_id"])
        ctx.progress(int(i / max(1, len(shots)) * 100), f"出图 {i}/{len(shots)}")

    return {
        "images": len(done),
        "style": style["name"],
        "style_id": style["id"],
        "style_source": style["source"],
        "workflow": workflow_name,
    }


def _video_backend_name(ctx: StageContext) -> str:
    """决定这一跑用哪个视频后端。

    `auto` 的判定是「tela 能就绪就用 tela」，判据是 `assert_ready()` 通过
    （二进制、preset、模型根三者都在）。**不做性能探测** —— 探测本身要加载
    19.4 GB 权重，成本比猜一次高得多。

    这个默认是刻意的：tela 只是更快（本机实测 1.75x），不是唯一可行路径。
    不该因为它缺一个 preset 就让整条流水线停摆。
    """
    want = str(ctx.options.get("video_backend") or "auto").lower()
    if want in ("comfy", "comfyui"):
        return "comfy"
    if want == "tela":
        return "tela"
    if want != "auto":
        raise StageError(f"未知的 video_backend: {want!r}（可选 auto / tela / comfy）")

    try:
        from autodrama.providers.video.tela import TelaProvider

        TelaProvider().assert_ready()
        return "tela"
    except Exception:  # noqa: BLE001 - 就绪检查的任何失败都落到 comfy
        return "comfy"


def _tela_quant(ctx: StageContext) -> dict[str, str]:
    """决定 tela 的三处量化档：DiT / text encoder / 视频 VAE 解码。

    ## 为什么要有这一层（而不是在调用点写死）

    text encoder 的档位取决于**机器**，不取决于代码：
      - 8 GB 卡的笔记本只能 w4a8（14.73 GB 权重）
      - 24 GB 卡 + 56 GB 内存可以用 int8（27.14 GB），画质更好

    tela 自己的 `text=auto` 按「nvfp4 → int4 → int8」顺序挑，
    所以只放 int8 进镜像它也能选到；但**同时放了 int4 和 int8 时 auto 会挑 int4**，
    想用 int8 必须显式传。写死任一档都会让另一类机器跑不起来。

    优先级：阶段 options.quant > 项目 settings.tela_quant > 环境变量 > **不传（交由 tela auto）**。

    `dit` 与 `vae-video-dec` 默认 int8 —— 对应 int8 量化过的 checkpoint，
    这正是镜像里的形态。若换成 w4a8/int4 的 ckpt，用 settings.tela_quant 覆盖。
    """
    # ★ text 默认**不传**，让 tela 用自己的 `text=auto`。
    #
    #   原因：镜像里放哪一档（int8 27 GB / w4a8 14.7 GB）取决于机器，代码不该假设。
    #   写死 w4a8 的结果是「镜像里只有 int8」时 tela 报 missing model ——
    #   而 `auto` 会挑目录里**实际存在**的那一档，单份权重时永远正确。
    #   只有两份共存（auto 会挑 int4 而非 int8）时才需要显式指定。
    quant: dict[str, str] = {
        "dit": "int8",
        "vae-video-dec": "int8",
    }
    text_quant = os.environ.get("TELA_QUANT_TEXT") or ""
    if text_quant:
        quant["text"] = text_quant
    project_quant = ctx.state.settings.get("tela_quant") or {}
    if isinstance(project_quant, dict):
        quant.update({str(k): str(v) for k, v in project_quant.items() if v})
    option_quant = ctx.options.get("quant") or {}
    if isinstance(option_quant, dict):
        quant.update({str(k): str(v) for k, v in option_quant.items() if v})
    return quant


def _stage_videos(ctx: StageContext) -> dict[str, Any]:
    """视频片段（首帧生视频）。

    两个后端：

    | 后端 | 294 帧 / 12.25 s 实测 | 显存峰值 | 显存归还 |
    |---|---|---|---|
    | tela（8 步 + Spark） | **237.9 s** | 6995 MiB | 进程退出即归还 |
    | comfy（6 步 + speed slider） | 417 s | —— | 需显式 `/free` |

    tela 步数更多却快 1.75 倍 —— 差距来自它的流式驻留规划与稀疏注意力，
    不是「少跑几步」。
    """
    from autodrama.providers.video.comfy_video import VideoRequest

    story = ctx.read_json("story/story.json")
    out_dir = ctx.sub("videos")
    backend = _video_backend_name(ctx)

    # 生成端分辨率：0.4 MP 竖屏。成品要靠后续放大，不在生成端烧算力。
    size = str(
        ctx.options.get("video_size")
        or ctx.state.settings.get("video_size")
        or "480x864"
    )
    try:
        vw, vh = (int(x) for x in size.lower().split("x"))
    except ValueError as exc:
        raise StageError(f"video_size 格式应为 WxH，收到 {size!r}") from exc

    # ★ tela 硬要求宽高都是 32 的倍数。这里前置拦截，而不是等它在加载完 19 GB
    #   权重之后才报错 —— 1080×1920 是使用者最容易手填的一组数（1080/32=33.75），
    #   而报错发生在 6 小时的任务末尾是不可接受的。
    if backend == "tela" and (vw % 32 or vh % 32):
        raise StageError(
            f"tela 要求宽高都是 32 的倍数，{vw}x{vh} 不是"
            f"（{vw}%32={vw % 32}, {vh}%32={vh % 32}）。"
            f"竖屏 1080p 请用 1088x1920。"
        )
    fps = int(ctx.state.settings.get("fps") or 24)

    if backend == "tela":
        from autodrama.providers.video.tela import TelaProvider

        provider = TelaProvider(
            timeout_seconds=float(ctx.options.get("video_timeout") or 1200)
        )
    else:
        from autodrama.core.instances import InstanceRegistry
        from autodrama.providers.video.comfy_video import ComfyVideoProvider

        provider = ComfyVideoProvider(InstanceRegistry())
    workflow = ctx.options.get("video_workflow") or (
        "tela:onedrama" if backend == "tela" else "minimax_h3"
    )

    # 有实测时间轴时，镜头时长以**台词实测时长**为准，而不是分镜里的目标值。
    # 理由：TTS 实际时长和预估能差 30%（实测同一句 3.2 字/秒 vs 预估 3 秒），
    # 按目标值生成视频，到 render 阶段就得截断或冻结画面去凑音频 ——
    # 那是补救，不如一开始就按实测长度生成。
    try:
        measured_timeline = ctx.read_json("audio/timeline.json")
        measured_shot_seconds: dict[str, float] = {}
        for seg in measured_timeline.get("segments", []):
            sid = str(seg.get("shot_id") or "")
            if sid:
                measured_shot_seconds[sid] = measured_shot_seconds.get(sid, 0.0) + float(
                    seg.get("duration_seconds") or 0.0
                )
    except StageError:
        measured_shot_seconds = {}

    done = 0
    missing_first_frame: list[str] = []
    shots = story.get("shots", [])
    for i, shot in enumerate(shots, 1):
        target = out_dir / f"{shot['shot_id']}.mp4"
        if target.exists():
            done += 1
            continue

        first_frame = ctx.dir / "images" / f"{shot['shot_id']}.png"
        if not first_frame.exists():
            # 不阻断：tela/Comfy 都能退化成文生视频。但要在结果里如实记账，
            # 否则「明明是首帧生视频项目，跑出来却是 T2V」会一直没人发现。
            missing_first_frame.append(shot["shot_id"])

        request = VideoRequest(
            shot_id=shot["shot_id"],
            # 三级回退：视频专用提示词 → 视觉描述 → 出图提示词。
            # 只有 image_prompt 的分镜（本项目的常态）必须能跑，
            # 否则 videos 阶段会因为空 prompt 直接拒绝提交。
            prompt=(
                shot.get("video_prompt")
                or shot.get("visual_content")
                or shot.get("image_prompt")
                or ""
            ),
            output_path=target,
            workflow_name=workflow,
            first_frame=first_frame if first_frame.exists() else None,
            seed=shot.get("seed"),
            duration_seconds=(
                measured_shot_seconds.get(shot["shot_id"])
                or shot.get("duration_target_seconds")
            ),
            width=vw,
            height=vh,
            fps=fps,
            extra={"audio": "generate", "size": size, "quant": _tela_quant(ctx)},
        )
        from autodrama.core.serial_queue import TaskKind, gpu_queue

        result = gpu_queue().run(
            lambda req=request: provider.generate(req),
            kind=TaskKind.VIDEO,
            label=f"video:{shot['shot_id']}",
            timeout_seconds=float(ctx.options.get("video_timeout") or 1800),
        )
        if not result.ok:
            raise StageError(
                f"镜头 {shot['shot_id']} 视频生成失败: "
                f"{result.error_code}: {result.error_message}"
            )
        done += 1
        ctx.progress(int(i / max(1, len(shots)) * 100), f"视频 {i}/{len(shots)}")

    summary: dict[str, Any] = {
        "videos": done,
        "backend": backend,
        "durations_from": "audio/timeline.json" if measured_shot_seconds else "story.json 目标值",
        "workflow": workflow,
        "size": size,
        "fps": fps,
    }
    if missing_first_frame:
        summary["missing_first_frame"] = missing_first_frame
        ctx.progress(
            100,
            f"警告：{len(missing_first_frame)} 个镜头缺首帧，已退化为文生视频",
        )
    return summary


def _stage_voices(ctx: StageContext) -> dict[str, Any]:
    """按角色设计音色并绑定。

    多角色项目的核心阶段：每个角色一条音色，写回 cast.json 的 voice_id，
    同时把 character_id → voice_id 的映射存进 settings.voice_map 供 tts 路由。

    `options.design=false` 时只做「校验 + 读取已有绑定」，不调 Qwen3-TTS ——
    适合已经设计好、只想重跑配音的场景（也避开显存冲突）。
    """
    from autodrama.services.cast import read_cast, write_cast
    from autodrama.services.voice_casting import (
        CastingError,
        build_voice_map,
        design_cast_voices,
    )
    from autodrama.services.voice_library import VoiceLibrary

    lib = VoiceLibrary(ctx.zone.work_root / "voices")
    cast_path = ctx.dir / "cast" / "cast.json"
    if not cast_path.exists():
        raise StageError("缺少 cast/cast.json —— 先跑「角色识别」阶段")

    cast = read_cast(cast_path)
    want_design = ctx.options.get("design", True)

    if want_design:
        from autodrama.core.serial_queue import TaskKind, gpu_queue

        report = gpu_queue().run(
            lambda: design_cast_voices(
            cast,
            lib,
            force=bool(ctx.options.get("force")),
            only=ctx.options.get("only") or None,
                progress=ctx.progress,
            ),
            kind=TaskKind.VOICE_DESIGN,
            label="voice_design",
            timeout_seconds=float(ctx.options.get("design_timeout") or 3600),
        )
        write_cast(cast_path, cast)
        if report.failed:
            detail = "; ".join(f"{n}: {e[:80]}" for n, e in report.failed)
            raise StageError(f"部分角色音色设计失败 —— {detail}")
    elif not any(c.voice_id for c in cast.characters if not c.is_narrator):
        raise StageError(
            "cast 里没有任何角色绑定音色，且 design=false。"
            "去掉 design=false，或先在界面里设计音色"
        )

    mapping = build_voice_map(cast)
    ctx.state.settings["voice_map"] = mapping
    ctx.progress(100, f"{len(mapping)} 个角色已有音色")
    return {
        "characters": len(cast.characters),
        "mapping": mapping,
        "designed": bool(want_design),
    }


def _stage_tts(ctx: StageContext) -> dict[str, Any]:
    """逐句配音 —— 字幕时间戳就在这一步天然产生（实测时长累加）。"""
    from autodrama.providers.tts.indextts import IndexTTS25Provider
    from autodrama.providers.tts.base import EmotionSpec
    from autodrama.services.voice_library import VoiceLibrary

    segments = ctx.read_json("script/segments.json")["segments"]
    lib = VoiceLibrary(ctx.zone.work_root / "voices")
    voice_map: dict[str, str] = ctx.state.settings.get("voice_map") or {}

    # 量产前先把音色设计服务的显存要回来（顺序：先设计、后量产）
    from autodrama.services.gpu_lease import ensure_tts_can_run

    ensure_tts_can_run()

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
        emotion = _emotion_from_hint(seg.get("emotion", ""))

        from autodrama.core.serial_queue import TaskKind, gpu_queue

        result = gpu_queue().run(
            lambda: provider.synthesize(
                request=_tts_request(
                    seg["text"],
                    str(ref),
                    emotion,
                    speed=float(ctx.options.get("tts_speed") or 1.0),
                ),
                output_path=out,
            ),
            kind=TaskKind.TTS,
            label=f"tts:{seg['segment_id']}",
            timeout_seconds=float(ctx.options.get("tts_timeout") or 300),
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
                # ★ 多角色关键字段：时间轴与字幕都靠它区分「谁在说」和「是旁白还是对话」
                "speaker": seg.get("speaker", "narrator"),
                "speaker_name": seg.get("speaker_name", "旁白"),
                "kind": seg.get("kind", "narration"),
                "voice_id": voice_id,
            }
        )
        # 对白之间留短间隙（接话要快），旁白之间留长一点（给画面呼吸）
        step_gap = gap * 0.6 if seg.get("kind") == "dialogue" else gap
        cursor += dur + step_gap
        ctx.progress(int(i / max(1, len(segments)) * 100), f"配音 {i}/{len(segments)}")

    ctx.write_json("audio/timeline.json", {"total_seconds": round(cursor, 4), "segments": timeline})
    return {"segments": len(timeline), "total_seconds": round(cursor, 3)}


def _tts_request(text: str, voice_id: str, emotion: Any, speed: float = 1.0) -> Any:
    """构造 TTS 请求。

    `speed` 之所以可调：实测同一个音色配不同文本，语速会差到 3 倍 ——
    「飞机落地，不过三个小时。」10 字用了 6.34 s（1.6 字/秒），而
    「你知道地址的。」6 字只用 1.15 s（5.2 字/秒）。前者是「阴冷旁白」
    这条音色被设计成「语速偏慢」后的结果，念长句会明显拖沓。
    逐句很难自动判断，所以留一个整片级的旋钮，由使用者按听感调。
    """
    from autodrama.providers.tts.base import TTSRequest

    return TTSRequest(text=text, voice_id=voice_id, emotion=emotion, speed=speed)


#: 中文情绪描述 → IndexTTS 8 维标签。
#:
#: 为什么需要这层映射：IndexTTS 服务端默认 `IDX_QWEN_EMO=0`（实测 Qwen0.6B 会让
#: Wav2Vec2Bert 加载时段错误），所以 `emo_text`（自然语言情绪）这条路是关着的，
#: 只剩 8 维 `emo_vector`。剧本里的「压着嗓子、尾音发颤」这种话必须落到具体维度
#: 才有效果，否则等于没传。
#:
#: 顺序即优先级：越具体的表演描述排越前。
_EMOTION_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("急促", "慌乱", "吓", "慌", "跑", "呼吸变浅", "恐惧"), "fear"),
    (("威胁", "居高临下", "冷", "怒", "斥", "一字一顿", "切割"), "angry"),
    (("疲惫", "沙哑", "虚弱", "气声", "苦笑", "自嘲", "无力", "困"), "melancholic"),
    (("温柔", "心疼", "怀念", "柔", "轻快"), "tender"),
    (("停顿", "不安", "收紧", "悬", "压着", "沉"), "tense"),
)


def _emotion_from_hint(hint: str) -> Any:
    """把一句中文表演提示映射成 IndexTTS 的情绪向量；认不出来就走 calm（轻度压低）。"""
    from autodrama.providers.tts.base import EmotionSpec

    text = (hint or "").strip()
    if not text:
        return None
    for keywords, label in _EMOTION_HINTS:
        if any(word in text for word in keywords):
            # 不传 text_hint：服务端没启用 QwenEmotion，带 emo_text 会被拒一次再降级，
            # 每条白跑一趟超时。只走 8 维向量。
            return EmotionSpec(label=label, intensity=0.7)
    return EmotionSpec(label="calm", intensity=0.5)


def _subtitle_style(ctx: StageContext, width: int, height: int) -> dict[str, Any]:
    """把项目设置里的字幕样式翻译成 `build_ass` 的参数。

    设置项（`settings.subtitle`）：

    | 键 | 含义 | 缺省 |
    |---|---|---|
    | `anchor_x` | 水平锚点，0~1 | 0.5（居中） |
    | `anchor_y` | 垂直锚点，0~1 | 0.6（6:4 分界处） |
    | `font` | 字体名 | 系统自动探测（Linux: Noto Sans CJK SC / Windows: 微软雅黑） |
    | `size` | 字号，**1080 宽基准** | 62 |

    字号为什么按 1080 基准存：同一个项目会出 480p / 768p / 1088p 三种尺寸，
    存绝对像素就得存三份，改一次要改三处。存基准值，渲染时按真实宽等比换算，
    三种分辨率下字幕的相对大小才一致。

    三档样式（hook / fast）按 `size / 62` 等比跟随，避免主字号改了、
    强调档还是老大小。
    """
    raw = ctx.state.settings.get("subtitle") or {}
    if not isinstance(raw, dict):
        return {}

    def _clamp(value: Any, low: float, high: float, default: float) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, num))

    base_size = 62
    size = int(_clamp(raw.get("size"), 16, 160, base_size))
    ratio = size / base_size

    style: dict[str, Any] = {
        "anchor_x": _clamp(raw.get("anchor_x"), 0.0, 1.0, 0.5),
        # 默认 0.6 = 画面上下按 6:4 分，字幕压在分界线上
        "anchor_y": _clamp(raw.get("anchor_y"), 0.0, 1.0, 0.6),
        # 没设字体就让系统挑（Linux 上是 Noto CJK，Windows 上是雅黑）。
        # 写死雅黑在 Linux 上会整片方框 —— 这个坑只会在部署后才炸。
        "font": str(raw.get("font") or ""),
        "fontsize": size,
        "hook_fontsize": int(round(80 * ratio)),
        "fast_fontsize": int(round(68 * ratio)),
    }
    return style


def _overlay_bgm(
    ctx: "StageContext", video_path: Path, timeline_data: dict[str, Any]
) -> dict[str, Any]:
    """把 BGM 叠到已渲染的成片上（人声保留、BGM 做 sidechain ducking）。

    ## 为什么放在 render 之后而不是之前

    `render_timeline` 负责「画面 + 人声 + 字幕」的精确对齐（按句级实测时间戳）。
    再往里塞 BGM 会污染那套时间逻辑。BGM 只依赖成片总时长，后叠最干净：
    提取成片音轨 → 混 BGM → 把混音轨封回视频（`-c:v copy`，不重编码画面）。

    ## 失败一律降级，不阻断

    BGM 是增强项不是必需项。曲库为空、ffmpeg 失败、盘满 —— 都只记进返回值，
    成片照样保留纯人声版本。把「没有配乐」当成渲染失败，会让整条流水线
    因为一个可选素材而停摆。
    """
    from autodrama.services import audio_mixer

    enabled = ctx.options.get("bgm")
    if enabled is False or str(enabled).lower() in ("0", "off", "false"):
        return {"enabled": False, "reason": "options.bgm 关闭"}

    library = ctx.zone.work_root / "bgm_library"
    if not library.exists():
        return {"enabled": False, "reason": f"曲库目录不存在: {library}"}

    total = float(timeline_data.get("total_seconds") or 0)
    if total <= 0:
        return {"enabled": False, "reason": "timeline 总时长为 0"}

    # 按成片名隔离工作目录：分集导出时多集先后走同一个函数，
    # 共用一个目录会让 voice_from_final.m4a / mixed.m4a 互相覆盖。
    work = ctx.sub("render") / f"bgm_work_{Path(video_path).stem}"
    work.mkdir(parents=True, exist_ok=True)

    try:
        segments = audio_mixer.plan_segments(timeline_data)
        if not segments:
            return {"enabled": False, "reason": "段落表为空"}
        for seg in segments:
            track, why = audio_mixer.pick_track(seg.mood, library, min_duration=seg.duration)
            if not track:
                return {"enabled": False, "reason": f"曲库无可用曲目（{why}）"}
            seg.track = track

        bgm_path = audio_mixer.concat_bgm(segments, total, work)

        # 从成片里取音轨当「人声」输入：此时它已经是完整对白轨
        voice = work / "voice_from_final.m4a"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-c:a", "aac", "-b:a", "192k", str(voice)],
            check=True, capture_output=True, timeout=300,
        )

        mixed = work / "mixed.m4a"
        audio_mixer.mix_tracks(voice, bgm_path, mixed, total_seconds=total)

        final = work / "with_bgm.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", str(video_path),
                "-i", str(mixed),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-shortest", str(final),
            ],
            check=True, capture_output=True, timeout=600,
        )
        # 原地替换，下游只认 final.mp4 这个名字
        final.replace(video_path)

        return {
            "enabled": True,
            "output": str(video_path),
            "segments": [{"mood": seg.mood, "start": seg.start, "end": seg.end} for seg in segments],
            "loudness": audio_mixer.measure_loudness(video_path),
        }
    except Exception as exc:  # noqa: BLE001 - BGM 是增强项，失败不该让成片作废
        return {"enabled": False, "reason": f"{type(exc).__name__}: {exc}"}


def _slice_timeline(timeline: Any, items: list[Any], cues: list[Any]) -> tuple[Any, list[Any]]:
    """从整段时间线里切出一集：时间归零，字幕跟着平移。

    ## 为什么用「平移」而不是「重编译」

    `compile_timeline` 会按 `gap_seconds` 重算每镜起止。分集时重编译会让镜头间的
    0.12 秒间隙和整段版对不上 —— 同一句台词在第 2 集里可能比整段版早 40 毫秒，
    观众听不出来，但音画对不齐会在字幕上显形。平移是精确的：第 N 集第 k 帧
    与整段版第 (offset + k) 帧完全一致。

    返回 (新 Timeline, 平移后的字幕列表)。
    """
    from dataclasses import replace as _replace

    from autodrama.services.timeline import Timeline

    if not items:
        return (
            Timeline(
                items=[],
                fps=timeline.fps,
                width=timeline.width,
                height=timeline.height,
            ),
            [],
        )

    offset = float(items[0].start_seconds)
    sliced = [
        _replace(
            it,
            start_seconds=round(it.start_seconds - offset, 4),
            end_seconds=round(it.end_seconds - offset, 4),
        )
        for it in items
    ]
    end = sliced[-1].end_seconds
    shifted_cues = [
        _replace(
            c,
            start=round(max(0.0, c.start - offset), 4),
            end=round(min(end, c.end - offset), 4),
        )
        for c in cues
        if c.end > offset
    ]
    return (
        Timeline(
            items=sliced,
            fps=timeline.fps,
            width=timeline.width,
            height=timeline.height,
            warnings=list(timeline.warnings),
        ),
        shifted_cues,
    )


def _group_by_episode(
    timeline: Any, cue_pairs: list[tuple[Any, str]], ep_of_shot: dict[str, int]
) -> list[dict[str, Any]]:
    """把整段时间线按集分组，保持顺序。

    没有 `episode_no` 的镜头全部落到第 1 集 —— 老项目（没有 plan 阶段产出的）
    走这条默认路径，行为与分集功能上线前一致。
    """
    order: list[int] = []
    grouped: dict[int, list[Any]] = {}
    for item in timeline.items:
        try:
            no = int(ep_of_shot.get(item.shot_id, 1))
        except (TypeError, ValueError):
            no = 1
        if no not in grouped:
            grouped[no] = []
            order.append(no)
        grouped[no].append(item)

    out: list[dict[str, Any]] = []
    for no in sorted(order):
        items = grouped[no]
        shot_ids = {it.shot_id for it in items}
        cues = [c for c, sid in cue_pairs if sid in shot_ids]
        out.append({"no": no, "items": items, "cues": cues, "shot_ids": shot_ids})
    return out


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

    # 字幕与它所属的镜头一起存（`cue_pairs`）：分集导出时要按镜头把字幕分到各集，
    # 只留一个 cue 列表就得反查时间轴，容易错。这里顺手记下来。
    cue_pairs: list[tuple[SubtitleCue, str]] = [
        (
            SubtitleCue(
                index=i,
                start=float(seg["start_seconds"]),
                end=float(seg["end_seconds"]),
                text=seg["text"],
                style="hook" if seg.get("pacing") == "hook" else ("fast" if seg.get("pacing") == "fast" else ""),
            ),
            str(seg.get("shot_id") or ""),
        )
        for i, seg in enumerate(timeline_data["segments"], start=1)
        if seg.get("text")
    ]
    line_cues = [c for c, _sid in cue_pairs]
    work_dir = ctx.sub("render") / "work"
    style_kwargs = _subtitle_style(ctx, width, height)

    def _render_once(items, cues, target, segments):
        """把一组时间线片段渲染成一个文件，并叠加 BGM。

        分集导出复用同一个 `work_dir`：分段文件按 `shot_id` 命名，
        整段和分集都命中同一份缓存，不会重复渲染。

        `segments` 必须是**这一组**的句级段落（且已按切片起点平移）——
        只给总时长是不够的：BGM 段落表是从句子里推情绪出来的，
        没有 segments 就永远「段落表为空」，成片会静默地没有配乐。
        """
        offset = float(items[0].start_seconds) if items else 0.0
        sub_tl, shifted_cues = _slice_timeline(tl, items, cues)
        rep = render_timeline(
            sub_tl,
            target,
            work_dir=work_dir,
            cues=shifted_cues,
            subtitle_style=style_kwargs,
        )
        if not rep.ok:
            raise StageError(f"渲染失败于 {rep.failed_stage}（{Path(target).name}）: {rep.error}")
        local_segments = [
            {
                **seg,
                "start_seconds": round(max(0.0, float(seg["start_seconds"]) - offset), 4),
                "end_seconds": round(max(0.0, float(seg["end_seconds"]) - offset), 4),
            }
            for seg in segments
        ]
        bgm = _overlay_bgm(
            ctx,
            Path(target),
            {"total_seconds": sub_tl.total_duration, "segments": local_segments},
        )
        return rep, bgm

    # ---- 导出方式：single（整段）| episodes（分集）| both（两者）
    export_mode = str(ctx.state.settings.get("export_mode") or "single").lower()
    if export_mode not in ("single", "episodes", "both"):
        export_mode = "single"

    # 镜头 → 集号。story.json 的 episode_no 由 plan 阶段写入；
    # 没有 plan 的老项目全部落到第 1 集。
    ep_of_shot: dict[str, int] = {}
    for shot in story.get("shots") or []:
        try:
            ep_of_shot[str(shot.get("shot_id"))] = int(shot.get("episode_no") or 1)
        except (TypeError, ValueError):
            ep_of_shot[str(shot.get("shot_id"))] = 1

    episodes: list[dict[str, Any]] = []
    want_single = export_mode in ("single", "both")
    want_episodes = export_mode in ("episodes", "both")

    # 整段先渲：它会把所有分段填进缓存，后面逐集只是拼接 + 混流，几乎不花时间。
    single_info: dict[str, Any] = {}
    if want_single:
        report, bgm_info = _render_once(
            tl.items, line_cues, out, timeline_data.get("segments") or []
        )
        single_info = {
            "output": str(bgm_info.get("output") or report.output_path),
            "bgm": bgm_info,
            "subtitles": report.subtitle_count,
            "duration_seconds": round(tl.total_duration, 3),
            "segments_rendered": report.segments_rendered,
        }

    if want_episodes:
        for group in _group_by_episode(tl, cue_pairs, ep_of_shot):
            no, items, cues = group["no"], group["items"], group["cues"]
            target = ctx.dir / "render" / f"episode_{no:02d}.mp4"
            ctx.progress(0, f"渲染第 {no} 集（{len(items)} 镜）")
            ep_segments = [
                seg for seg in (timeline_data.get("segments") or [])
                if str(seg.get("shot_id") or "") in group["shot_ids"]
            ]
            report, bgm_info = _render_once(items, cues, target, ep_segments)
            episodes.append(
                {
                    "no": no,
                    "output": str(bgm_info.get("output") or report.output_path),
                    "shots": len(items),
                    "duration_seconds": round(
                        sum(it.duration for it in items), 3
                    ),
                    "subtitles": report.subtitle_count,
                    "bgm": bool(bgm_info.get("enabled")),
                }
            )

    if not want_single and not episodes:
        raise StageError("导出方式为「仅分集」，但时间里没有可渲染的片段")

    ctx.progress(100, f"{len(episodes) or 1} 个成片")
    primary = single_info.get("output") or (episodes[0]["output"] if episodes else "")
    return {
        "output": primary,
        "export_mode": export_mode,
        "subtitles": single_info.get("subtitles") or sum(e["subtitles"] for e in episodes),
        "duration_seconds": round(tl.total_duration, 3),
        "segments_rendered": single_info.get("segments_rendered", 0),
        "bgm": single_info.get("bgm") or {"enabled": any(e["bgm"] for e in episodes)},
        "episodes": episodes,
    }


_HANDLERS: dict[str, Callable[[StageContext], dict[str, Any]]] = {
    "ingest": _stage_ingest,
    "analyze": _stage_analyze,
    "plan": _stage_plan,
    "cast": _stage_cast,
    "script": _stage_script,
    "segment": _stage_segment,
    "images": _stage_images,
    "videos": _stage_videos,
    "voices": _stage_voices,
    "tts": _stage_tts,
    "render": _stage_render,
}
