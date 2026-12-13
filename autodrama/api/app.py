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
            state = store.create(body.slug, body.title or body.slug, body.settings)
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
        data["artifacts"] = _list_artifacts(zones().project_dir(slug))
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
        state = store.load(slug)
        state.settings.update(settings)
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
