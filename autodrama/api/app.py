"""FastAPI 后端：可视化工作台的唯一入口。

## 三条设计约束

1. **不引入前端构建链**。前端是单个 `web/index.html`，原生 JS + fetch。
   这类单人工作台不需要 npm/Vite —— 多一层构建就多一个能坏的地方。
2. **阶段执行放线程，不占事件循环**。每个阶段是分钟级同步任务，
   接口立刻返回 job_id，前端轮询/订阅进度。
3. **所有路径都过白名单校验**。产物预览接口只允许读项目目录内的文件，
   防 `../` 穿越 —— 这个服务默认监听 127.0.0.1，但用户可能改成局域网
   （多机并行调试时需要），所以按不可信输入处理。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from autodrama.core.instances import (
    ComfyInstance,
    InstanceError,
    InstanceRegistry,
    NoInstanceAvailable,
)
from autodrama.core.zones import PROJECT_ROOT, ZoneError, resource_path, zones
from autodrama.services.production import STAGES, STAGE_LABELS, ProjectStore, StageError, run_stage
from autodrama.services.voice_library import VoiceLibrary, VoiceLibraryError

#: 打包后 web/ 在 _internal 里，源码态在项目根 —— resource_path 两种都能找到
WEB_DIR = resource_path("web")


# --------------------------------------------------------------------- 后台任务


@dataclass(slots=True)
class Job:
    id: str
    slug: str
    stage: str
    status: str = "running"  # running | done | failed
    progress: int = 0
    message: str = "排队中"
    started_at: float = 0.0
    finished_at: float | None = None
    result: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class JobRegistry:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def create(self, slug: str, stage: str) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], slug=slug, stage=stage, started_at=time.time())
        with self._lock:
            self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    def recent(self, limit: int = 20) -> list[Job]:
        return sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)[:limit]


# --------------------------------------------------------------------- 请求体


class ProjectCreate(BaseModel):
    slug: str = Field(..., min_length=1, max_length=60, description="只允许字母数字、-、_")
    title: str = ""
    settings: dict[str, Any] = Field(default_factory=dict)


class StageRun(BaseModel):
    options: dict[str, Any] = Field(default_factory=dict)


class InstanceCreate(BaseModel):
    name: str
    endpoint: str
    capabilities: list[str] = Field(default_factory=lambda: ["image"])
    max_concurrent: int = 1
    priority: int = 0
    enabled: bool = True
    group: str = ""
    note: str = ""
    auth_mode: str = "none"
    auth_header_name: str = "Authorization"
    token_env: str = ""
    timeout_seconds: int = 1800


class VoiceDesign(BaseModel):
    name: str
    instruct: str
    sample_text: str = "你好，这里是解说漫的音色测试。"
    language: str = "Chinese"
    seed: int | None = None


class VoiceImport(BaseModel):
    path: str
    name: str
    instruct: str = ""
    tags: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------- 应用


#: 新项目的默认设置。视频尺寸 1088x1920 是成片级（实测 120 s / 秒视频），
#: 但 480p 才是预览时该用的档 —— 所以导出页会再让使用者确认一次分辨率。
#:
#: `export_mode` 默认 single（整段）：分集是长片才需要的，短片分集反而添乱。
DEFAULT_PROJECT_SETTINGS: dict[str, Any] = {
    "width": 1088,
    "height": 1920,
    "fps": 24,
    "video_size": "1088x1920",
    "style_id": "guoman_3d",
    "style_prompt": "",
    "image_workflow": "moss_t2i",
    "episode_minutes": 8.0,
    "export_mode": "single",
    # font 留空 = 渲染时按系统可用字体自动选（见 services/subtitle.default_font）
    "subtitle": {"anchor_x": 0.5, "anchor_y": 0.6, "font": "", "size": 62},
}


#: 允许的分辨率档位（宽高必须都是 32 的倍数，tela 硬要求）
RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "480p": (480, 864),
    "768p": (768, 1344),
    "1088p": (1088, 1920),
}


def _normalize_settings(incoming: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """把一次设置更新归一成自洽的一组值。

    规则：
    1. 给了 `resolution`（档位名）→ 同时写 width/height/video_size
    2. 单独给了 width/height → 顺推 `resolution` 与 `video_size`
       （成片尺寸与生成尺寸不分家：分家会出现「成片 1088 但视频素材 480」，
        放大靠 ffmpeg 拉伸，观感比直接生成差得多）
    3. 宽高不是 32 的倍数 → 就近向上取整，并把原始值退回给前端看
    """
    out = dict(incoming)
    preset = out.get("resolution")
    if isinstance(preset, str) and preset in RESOLUTION_PRESETS:
        w, h = RESOLUTION_PRESETS[preset]
        out.update({"width": w, "height": h, "video_size": f"{w}x{h}", "resolution": preset})
        return out

    width = out.get("width", current.get("width"))
    height = out.get("height", current.get("height"))
    if width is None or height is None:
        return out

    try:
        w = int(width)
        h = int(height)
    except (TypeError, ValueError):
        out.pop("width", None)
        out.pop("height", None)
        return out

    # 32 对齐：1080 → 1088。只往上加，不裁掉画面
    w32 = (w + 31) // 32 * 32
    h32 = (h + 31) // 32 * 32
    out["width"], out["height"] = w32, h32
    out["video_size"] = f"{w32}x{h32}"
    for name, (pw, ph) in RESOLUTION_PRESETS.items():
        if (w32, h32) == (pw, ph):
            out["resolution"] = name
            break
    else:
        out.pop("resolution", None)
    if (w, h) != (w32, h32):
        out["_aligned_from"] = f"{w}x{h}"
    return out


def create_app() -> FastAPI:
    app = FastAPI(title="ONEDRAMA", version="1.0.0", docs_url="/api/docs")
    jobs = JobRegistry()
    store = ProjectStore()
    registry = InstanceRegistry()

    # ------------------------------------------------------------ 基础

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        z = zones()
        tts_health: dict[str, Any] = {"ready": False, "reasons": ["未探测"]}
        try:
            from autodrama.providers.tts.indextts import IndexTTS25Provider

            tts_health = IndexTTS25Provider().health_check()
        except Exception as exc:  # noqa: BLE001
            tts_health = {"ready": False, "reasons": [f"{type(exc).__name__}: {exc}"]}

        design_health: dict[str, Any] = {"ready": False, "reasons": ["未探测"]}
        try:
            from autodrama.providers.tts.qwen3tts import Qwen3TTSDesignProvider

            design_health = Qwen3TTSDesignProvider().health_check()
        except Exception as exc:  # noqa: BLE001
            design_health = {"ready": False, "reasons": [f"{type(exc).__name__}: {exc}"]}

        return {
            "zones": z.summary(),
            "stages": [{"key": s, "label": STAGE_LABELS[s]} for s in STAGES],
            "services": {"indextts": tts_health, "voice_design": design_health},
            "instances": [i.to_public_dict() for i in registry.list()],
        }

    @app.get("/api/stages")
    def stages() -> list[dict[str, str]]:
        return [{"key": s, "label": STAGE_LABELS[s]} for s in STAGES]

    # ------------------------------------------------------------ 项目

    @app.get("/api/projects")
    def list_projects() -> list[dict[str, Any]]:
        return store.list()

    @app.post("/api/projects")
    def create_project(body: ProjectCreate) -> dict[str, Any]:
        try:
            # 新项目一律落一份完整默认设置：设置面板的每一项都要有值，
            # 否则前端得为「没设过」写一层兜底，兜底和真实默认值两处会各说各话。
            merged = {**DEFAULT_PROJECT_SETTINGS, **(body.settings or {})}
            state = store.create(body.slug, body.title or body.slug, merged)
        except (StageError, ZoneError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return state.to_dict()

    @app.get("/api/projects/{slug}")
    def get_project(slug: str) -> dict[str, Any]:
        try:
            state = store.load(slug)
        except StageError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        data = state.to_dict()
        base = zones().project_dir(slug)
        data["artifacts"] = _list_artifacts(base)
        # 成片清单：整段和分集都放进来，前端不用猜文件名规则
        data["outputs"] = _list_outputs(base)
        return data

    @app.delete("/api/projects/{slug}")
    def delete_project(slug: str) -> dict[str, str]:
        try:
            store.delete(slug)
        except StageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"deleted": slug}

    @app.post("/api/projects/{slug}/settings")
    def update_settings(slug: str, settings: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """改项目设置。分辨率三个字段必须一起动，否则会出现「成片 1088、视频 480」。

        `subtitle` 是嵌套对象，用整体替换而不是深合并 —— 深合并会让「删掉一个字幕
        字段」变成做不到的事（前端取消勾选后字段还在）。
        """
        state = store.load(slug)
        merged = {**state.settings, **_normalize_settings(settings, state.settings)}
        state.settings = merged
        store.save(state)
        return state.to_dict()

    # ------------------------------------------------------------ 阶段执行

    @app.post("/api/projects/{slug}/run/{stage}")
    def run(slug: str, stage: str, body: StageRun | None = None) -> dict[str, Any]:
        if stage not in STAGES:
            raise HTTPException(status_code=400, detail=f"未知阶段 {stage}")
        try:
            store.load(slug)
        except StageError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        options = (body.options if body else {}) or {}
        job = jobs.create(slug, stage)

        def _worker() -> None:
            try:
                def _progress(pct: int, msg: str) -> None:
                    job.progress = max(0, min(100, int(pct)))
                    job.message = msg

                summary = run_stage(
                    slug,
                    stage,
                    store=store,
                    options=options,
                    progress=_progress,
                )
                job.status = "done"
                job.progress = 100
                job.message = "完成"
                job.result = summary
            except Exception as exc:  # noqa: BLE001 - 失败要写回 job 给前端看
                job.status = "failed"
                job.error = f"{type(exc).__name__}: {exc}"
                job.message = "失败"
            finally:
                job.finished_at = time.time()

        threading.Thread(target=_worker, name=f"stage-{stage}", daemon=True).start()
        return {"job_id": job.id, "slug": slug, "stage": stage}

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str) -> dict[str, Any]:
        try:
            job = jobs.get(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job 不存在") from exc
        return asdict(job)

    @app.get("/api/jobs")
    def job_list() -> list[dict[str, Any]]:
        return [asdict(j) for j in jobs.recent()]

    @app.get("/api/jobs/{job_id}/events")
    def job_events(job_id: str) -> StreamingResponse:
        try:
            jobs.get(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job 不存在") from exc

        def _stream():
            last = None
            deadline = time.time() + 3600
            while time.time() < deadline:
                job = jobs.get(job_id)
                payload = json.dumps(
                    {
                        "status": job.status,
                        "progress": job.progress,
                        "message": job.message,
                        "result": job.result,
                        "error": job.error,
                    },
                    ensure_ascii=False,
                )
                if payload != last:
                    yield f"data: {payload}\n\n"
                    last = payload
                if job.status in ("done", "failed"):
                    break
                time.sleep(0.6)

        return StreamingResponse(_stream(), media_type="text/event-stream")

    # ------------------------------------------------------------ 实例

    @app.get("/api/instances")
    def list_instances(probe: bool = Query(default=False)) -> list[dict[str, Any]]:
        if probe:
            health = {h["instance_id"]: h for h in registry.health_all(force=True)}
            return [
                {**i.to_public_dict(), "health": health.get(i.id, {})} for i in registry.list()
            ]
        return [{**i.to_public_dict(), "health": i.health} for i in registry.list()]

    @app.post("/api/instances")
    def add_instance(body: InstanceCreate) -> dict[str, Any]:
        try:
            inst = ComfyInstance(**body.model_dump())
            registry.add(inst)
        except (InstanceError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return inst.to_public_dict()

    @app.post("/api/instances/{instance_id}/probe")
    def probe_instance(instance_id: str) -> dict[str, Any]:
        try:
            return registry.probe(instance_id)
        except InstanceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/instances/{instance_id}")
    def remove_instance(instance_id: str) -> dict[str, str]:
        try:
            registry.remove(instance_id)
        except InstanceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"deleted": instance_id}

    # ------------------------------------------------------------ 音色

    def _library() -> VoiceLibrary:
        return VoiceLibrary(zones().work_root / "voices")

    @app.get("/api/voices")
    def list_voices() -> dict[str, Any]:
        return _library().summary()

    @app.post("/api/voices/design")
    def design_voice(body: VoiceDesign) -> dict[str, Any]:
        from autodrama.providers.base import ProviderNotReady
        from autodrama.providers.tts.qwen3tts import Qwen3TTSDesignProvider, VoiceDesignError

        provider = Qwen3TTSDesignProvider()
        tmp = zones().work_root / "voices" / f"_design_{uuid.uuid4().hex[:8]}.wav"
        try:
            result = provider.design(
                text=body.sample_text,
                instruct=body.instruct,
                output_path=tmp,
                language=body.language,
                seed=body.seed,
            )
            entry = _library().add_designed(
                result["audio_path"],
                name=body.name,
                instruct=body.instruct,
                sample_text=body.sample_text,
            )
        except ProviderNotReady as exc:
            # 服务没起 ≠ 参数错，给 503 让前端知道「先启动服务」
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (VoiceDesignError, VoiceLibraryError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if tmp.exists():
                tmp.unlink()
        return asdict(entry)

    @app.post("/api/voices/import")
    def import_voice(body: VoiceImport) -> dict[str, Any]:
        try:
            entry = _library().import_audio(
                body.path, name=body.name, instruct=body.instruct, tags=body.tags
            )
        except VoiceLibraryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(entry)

    @app.get("/api/voices/{voice_id}/audio")
    def voice_audio(voice_id: str) -> FileResponse:
        """试听音色的样音。

        音色库在 `work/voices/`，不在任何单个项目目录下，所以走不了
        `/api/projects/{slug}/file` 那套路径白名单。这里改用库自身的
        `resolve_audio` 解析 —— 只认库里登记过的 voice_id，不接受任意路径，
        等价于一份白名单。
        """
        from autodrama.services.voice_library import VoiceLibraryError

        try:
            path = _library().resolve_audio(voice_id)
        except (VoiceLibraryError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        target = Path(path)
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"样音文件缺失: {target.name}")
        return FileResponse(target, media_type="audio/wav")

    @app.delete("/api/voices/{voice_id}")
    def delete_voice(voice_id: str) -> dict[str, str]:
        try:
            _library().delete(voice_id)
        except VoiceLibraryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"deleted": voice_id}

    # ------------------------------------------------------------ 视频后端

    @app.get("/api/video/backends")
    def video_backends() -> dict[str, Any]:
        """两条视频后端的就绪状态，供前端显示「能不能用 tela」。

        刻意**不做**性能探测：探一次要加载 19.4 GB 权重（约 30 秒），
        代价比让用户多点一次「运行」高得多。这里只做静态就绪检查。
        """
        from autodrama.providers.video.tela import (
            TELA_DEFAULTS,
            TelaNotReady,
            TelaProvider,
        )

        tela: dict[str, Any] = {"ready": False, "reason": ""}
        try:
            provider = TelaProvider()
            provider.assert_ready()
            tela = {
                "ready": True,
                "reason": "",
                "home": str(TELA_DEFAULTS["home"]),
                "preset": provider.preset,
                "vram_budget": provider.vram_budget,
            }
        except TelaNotReady as exc:
            tela["reason"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - 状态查询不该 500
            tela["reason"] = f"{type(exc).__name__}: {exc}"

        return {
            "tela": tela,
            "comfy": {"ready": True, "reason": ""},
            "default": "auto",
        }

    # ------------------------------------------------------------ GPU 串行队列

    @app.get("/api/gpu/queue")
    def gpu_queue_stats() -> dict[str, Any]:
        """单卡串行队列的实时状态。

        这个端点的存在意义是排障：当用户觉得「卡住了」，先看是在排队、
        在跑、还是上一个任务的显存还没让出来。
        """
        from autodrama.core.serial_queue import gpu_queue

        return gpu_queue().stats()

    @app.post("/api/gpu/queue/cancel/{task_id}")
    def gpu_queue_cancel(task_id: str) -> dict[str, Any]:
        from autodrama.core.serial_queue import gpu_queue

        return {"cancelled": gpu_queue().cancel(task_id)}

    # ------------------------------------------------------------ 时间轴编辑

    @app.get("/api/projects/{slug}/timeline")
    def get_timeline(slug: str) -> dict[str, Any]:
        from autodrama.services.timeline_edit import TimelineEditError, load_timeline

        try:
            return load_timeline(slug).to_dict()
        except TimelineEditError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/projects/{slug}/timeline/regenerate")
    def regenerate_segments(slug: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """重生成选中句子的配音，并重算整条时间轴。"""
        from autodrama.services.timeline_edit import TimelineEditError, regenerate_audio

        ids = body.get("segment_ids") or []
        if not isinstance(ids, list) or not ids:
            raise HTTPException(status_code=400, detail="segment_ids 不能为空")
        try:
            return regenerate_audio(slug, [str(i) for i in ids])
        except TimelineEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/projects/{slug}/timeline/invalidate")
    def invalidate_segments(slug: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """让选中句所属镜头的画面失效（删文件），下次 images/videos 会重做。"""
        from autodrama.services.timeline_edit import TimelineEditError, invalidate_visuals

        ids = body.get("segment_ids") or []
        scope = str(body.get("scope") or "both")
        if not isinstance(ids, list) or not ids:
            raise HTTPException(status_code=400, detail="segment_ids 不能为空")
        try:
            return invalidate_visuals(slug, [str(i) for i in ids], scope=scope)
        except TimelineEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------ 产物预览

    @app.get("/api/projects/{slug}/file")
    def project_file(slug: str, path: str = Query(...)) -> FileResponse:
        base = zones().project_dir(slug).resolve()
        target = (base / path).resolve()
        if base not in target.parents and target != base:
            raise HTTPException(status_code=403, detail="路径越界")
        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(target)

    # ------------------------------------------------------------ 单镜重做

    @app.post("/api/projects/{slug}/shots/{shot_id}/invalidate")
    def invalidate_shot(
        slug: str,
        shot_id: str,
        kinds: list[str] = Body(default=["image", "video"], embed=True),
    ) -> dict[str, Any]:
        """删掉单个镜头的产物，让它下次重跑时被重新生成。

        ## 为什么用「删产物」而不是「加一个重生成接口」

        images / videos 阶段本来就跳过已存在的文件（这是断点续跑的基础）。
        所以「重新生成这一镜」= 把它的文件删掉再正常跑一遍，不需要给阶段加
        任何特殊的单镜分支 —— 加了分支就等于两条代码路径，早晚不一致。

        副作用是阶段状态会被标成 stale：这是对的，产物确实不全了。
        """
        base = zones().project_dir(slug)
        if not base.exists():
            raise HTTPException(status_code=404, detail=f"项目不存在: {slug}")

        # ★ shot_id 会拼进路径，必须限字符集。不校验等于开了个任意文件删除的口子。
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", shot_id or ""):
            raise HTTPException(status_code=400, detail="shot_id 非法")

        targets: list[Path] = []
        if "image" in kinds:
            targets.append(base / "images" / f"{shot_id}.png")
        if "video" in kinds:
            targets.append(base / "videos" / f"{shot_id}.mp4")

        removed: list[str] = []
        for path in targets:
            if path.exists() and base in path.resolve().parents:
                path.unlink()
                removed.append(path.name)

        state = store.load(slug)
        touched = []
        for name in ("images", "videos", "render"):
            rec = state.stages.get(name)
            if rec and rec.status == "done":
                rec.status = "stale"
                touched.append(name)
        store.save(state)
        return {"shot_id": shot_id, "removed": removed, "stale_stages": touched}

    # ------------------------------------------------------------ 画风库

    @app.get("/api/styles")
    def list_styles() -> dict[str, Any]:
        """精修预设（默认选项）+ 扩展库规模 + 缺省值。

        两级结构：`presets` 是给自己看的 10 条完整提示词；`library` 只是数量与
        分组，具体条目走 `/api/styles/search?q=`，避免一次吐 306 条把前端压死。
        """
        from autodrama.services.style_library import (
            DEFAULT_PROJECT_STYLE,
            curated_styles,
            load_library,
        )

        library_info: dict[str, Any] = {"available": False, "total": 0, "groups": []}
        try:
            lib = load_library()
            library_info = {
                "available": True,
                "total": len(lib),
                "groups": lib.summary().get("groups", []),
            }
        except Exception as exc:  # noqa: BLE001 - 库文件缺失不影响精修预设
            library_info["error"] = f"{type(exc).__name__}: {exc}"

        return {
            "default": DEFAULT_PROJECT_STYLE,
            "presets": curated_styles(),
            "library": library_info,
        }

    @app.get("/api/styles/search")
    def search_styles(q: str = "", limit: int = 30) -> list[dict[str, Any]]:
        from autodrama.services.style_library import load_library

        try:
            lib = load_library()
        except Exception:  # noqa: BLE001
            return []
        if not q.strip():
            return []
        return [
            {"id": st.key, "name": st.name, "group": st.group_name, "prompt": st.prompt("zh")[0]}
            for st in lib.search(q, limit=limit)
        ]

    # ------------------------------------------------------------ 制作方案

    @app.get("/api/projects/{slug}/plan")
    def get_plan(slug: str) -> dict[str, Any]:
        """读方案。还没跑过 plan 阶段时返回 404 —— 前端据此显示「先生成方案」。"""
        path = zones().project_dir(slug) / "plan" / "plan.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail="还没有制作方案，先跑「方案预览」")
        return json.loads(path.read_text(encoding="utf-8"))

    @app.post("/api/projects/{slug}/plan")
    def save_plan(slug: str, plan: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """保存人工修改后的方案，并写回 story.json。

        ★ 写回 story 是必须的：cast/script/images/videos 都读 story.json，
        只存 plan.json 等于「改了但没生效」。
        """
        from autodrama.services.project_plan import apply_plan

        base = zones().project_dir(slug)
        story_path = base / "story" / "story.json"
        if not story_path.exists():
            raise HTTPException(status_code=400, detail="还没有分镜，先跑「分析小说」与「方案预览」")
        story = json.loads(story_path.read_text(encoding="utf-8"))
        updated = apply_plan(story, plan)
        story_path.write_text(
            json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        plan_path = base / "plan" / "plan.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

        # 删掉的镜头 / 改过的提示词会让下游产物过期，标记失效便于前端提示重跑
        state = store.load(slug)
        for name in ("cast", "script", "segment", "images", "videos", "tts", "render"):
            record = state.stages.get(name)
            if record and record.status == "done":
                record.status = "stale"
        store.save(state)
        return {
            "saved": True,
            "shots": len(updated.get("shots") or []),
            "episodes": len(plan.get("episodes") or []),
        }

    @app.get("/api/workflows")
    def list_workflows() -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for kind in ("images", "video"):
            folder = resource_path("workflows", kind)
            out[kind] = sorted(p.name.replace(".api.json", "") for p in folder.glob("*.api.json")) if folder.exists() else []
        return out

    # ------------------------------------------------------------ 前端

    def _serve_page(name: str) -> Any:
        html = WEB_DIR / name
        if not html.exists():
            return HTMLResponse(
                f"<h1>ONEDRAMA</h1><p>web/{name} 缺失。检查安装完整性。</p>",
                status_code=500,
            )
        return HTMLResponse(html.read_text(encoding="utf-8"))

    @app.get("/", response_class=HTMLResponse)
    def index() -> Any:
        """新操作端。

        为什么另起 `studio.html` 而不是直接改 `index.html`：
        新界面在交互上重写了一遍（字幕拖拽、模块化导航），万一有回归，
        用户还能在 `/classic` 拿到功能齐全的旧版继续干活 —— 这比「新版出问题
        就只能等修」可靠。
        """
        target = "studio.html" if (WEB_DIR / "studio.html").exists() else "index.html"
        return _serve_page(target)

    @app.get("/classic", response_class=HTMLResponse)
    def classic() -> Any:
        """旧版单页工作台，保留作为回退入口。"""
        return _serve_page("index.html")

    @app.exception_handler(NoInstanceAvailable)
    def _no_instance(_request: Any, exc: NoInstanceAvailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    return app


def _list_outputs(base: Path) -> list[dict[str, Any]]:
    """列出 render/ 下已出的成片。

    `episode_01.mp4` 这类名字是分集导出的产物。这里不从文件名反推语义，
    只给「文件名 + 大小 + 修改时间」，让界面自己决定怎么显示 ——
    文件名规则以后可能变，接口不该绑死它。
    """
    folder = base / "render"
    if not folder.exists():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.mp4")):
        try:
            stat = path.stat()
        except OSError:
            continue
        name = path.name
        kind = "single" if name == "final.mp4" else ("episode" if name.startswith("episode") else "other")
        out.append(
            {
                "name": name,
                "kind": kind,
                "size_mb": round(stat.st_size / 1e6, 2),
                "mtime": round(stat.st_mtime, 0),
            }
        )
    return out


def _list_artifacts(base: Path) -> dict[str, int]:
    """列出产物目录里的文件数，供 UI 显示「哪一步已经有东西了」。"""
    out: dict[str, int] = {}
    if not base.exists():
        return out
    for sub in ("source", "story", "script", "images", "videos", "audio", "render", "voices"):
        folder = base / sub
        out[sub] = sum(1 for p in folder.iterdir() if p.is_file()) if folder.exists() else 0
    return out


app = create_app()
