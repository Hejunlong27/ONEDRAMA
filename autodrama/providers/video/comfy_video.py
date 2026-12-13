"""视频生成 provider（ComfyUI 后端，支撑 MiniMax H3 等模型）。

## 为什么不直接写死 H3 的参数

视频模型三个月换一茬。如果把「H3 的 node_id 12 是提示词」写进代码，
换个工作流就得改代码 + 重新测试。

所以这里把「工作流」当**数据**：
  - `workflows/video/<name>.api.json`   ComfyUI 的 API 格式工作流（整份 JSON）
  - `workflows/video/<name>.mapping.json` 字段映射：哪些 node_id 的哪个 input 装什么

代码只认 mapping 里的语义键（prompt / first_frame / last_frame / seed / duration / fps），
新增模型 = 加两个 JSON 文件，零代码改动。

## 与图像 provider 的关键差异

1. 视频是**长任务**（几十秒到十几分钟），必须走「提交 → 轮询 → 取回」三段式，
   不能像图像那样 merge 成一个同步调用，否则 HTTP 会先超时。
2. 产物在 history 的 `outputs` 里，键名随节点类型变（`gifs` / `videos` / `images`），
   所以按**扩展名**判定而不是按键名。
3. 跨实例任务：`provider_task_id` 里编码实例 id，否则换了实例就查不到状态。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from autodrama.core.instances import ComfyInstance, InstanceRegistry, NoInstanceAvailable
from autodrama.providers.base import ProviderResult, ProviderStatus

from autodrama.core.zones import resource_path

#: 工作流目录随程序分发，打包后位置会变（见 zones.resource_path）
VIDEO_WORKFLOW_DIR = resource_path("workflows", "video")
IMAGE_WORKFLOW_DIR = resource_path("workflows", "images")

#: 语义键 → mapping 里允许出现的字段。写错键名要报错，不能静默不生效。
#: megapixels / aspect / steps 是 H3 这类「按像素预算 + 采样步数」的工作流需要的：
#: 分辨率不直接给宽高，而是给 megapixels 由 ResolutionSelector 换算
#: （0.4mp → 864×480，0.98mp → 1344×768）
SEMANTIC_KEYS = (
    "prompt", "negative_prompt", "first_frame", "last_frame", "seed",
    "duration", "fps", "width", "height", "megapixels", "aspect", "steps",
)

VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".mkv", ".gif")


class VideoProviderError(RuntimeError):
    pass


class ComfyUnreachable(VideoProviderError):
    pass


# --------------------------------------------------------------------- 工作流资产


@dataclass(slots=True)
class FieldBinding:
    """一个语义键绑到 `node_id.inputs.<field>`。"""

    node_id: str
    field: str


@dataclass(slots=True)
class VideoWorkflow:
    """一份可提交的视频工作流 + 参数映射。"""

    name: str
    api_workflow: dict[str, Any]
    bindings: dict[str, FieldBinding] = field(default_factory=dict)
    #: 输出节点 id（可空；空则按扩展名扫描全部 outputs）
    output_nodes: list[str] = field(default_factory=list)
    #: 所需的模型文件名，用于提交前做「实例是否具备该模型」的预检
    required_models: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, name: str, directory: Path | None = None) -> "VideoWorkflow":
        base = (directory or VIDEO_WORKFLOW_DIR) / name
        wf_path = base.with_suffix(".api.json")
        map_path = base.with_suffix(".mapping.json")
        if not wf_path.exists():
            raise VideoProviderError(
                f"视频工作流不存在: {wf_path}\n"
                f"  获取方式: ComfyUI 里打开工作流 → 菜单「导出 (API)」→ 存为该文件名\n"
                f"  同一目录下还需 .mapping.json 声明参数落到哪个节点"
            )
        api = json.loads(wf_path.read_text(encoding="utf-8"))
        if not isinstance(api, dict) or not api:
            raise VideoProviderError(f"{wf_path} 不是合法的 API 格式工作流（应为 {{node_id: {{...}}}}）")

        raw_map: dict[str, Any] = {}
        output_nodes: list[str] = []
        required: list[str] = []
        if map_path.exists():
            raw_map = json.loads(map_path.read_text(encoding="utf-8"))
            output_nodes = list(raw_map.pop("output_nodes", []) or [])
            required = list(raw_map.pop("required_models", []) or [])

        bindings: dict[str, FieldBinding] = {}
        for key, spec in raw_map.items():
            if key.startswith("_"):
                continue
            if key not in SEMANTIC_KEYS:
                raise VideoProviderError(
                    f"{map_path.name} 含未知语义键 {key!r}；可用: {SEMANTIC_KEYS}"
                )
            if not isinstance(spec, dict) or "node_id" not in spec or "field" not in spec:
                raise VideoProviderError(
                    f"{map_path.name} 的 {key} 必须形如 "
                    f'{{"node_id": "12", "field": "text"}}'
                )
            node_id = str(spec["node_id"])
            if node_id not in api:
                raise VideoProviderError(
                    f"{map_path.name} 引用了不存在的 node_id {node_id}；"
                    f"工作流里可用: {sorted(api)[:10]}"
                )
            bindings[key] = FieldBinding(node_id=node_id, field=str(spec["field"]))

        return cls(
            name=name,
            api_workflow=api,
            bindings=bindings,
            output_nodes=output_nodes,
            required_models=required,
        )

    def apply(self, values: dict[str, Any]) -> dict[str, Any]:
        """把语义参数写进工作流副本。未提供的键保持工作流原值。"""
        wf = json.loads(json.dumps(self.api_workflow))
        for key, value in values.items():
            binding = self.bindings.get(key)
            if binding is None or value is None:
                continue
            node = wf.get(binding.node_id)
            if node is None:
                raise VideoProviderError(f"工作流缺少节点 {binding.node_id}")
            inputs = node.setdefault("inputs", {})
            if binding.field not in inputs:
                raise VideoProviderError(
                    f"节点 {binding.node_id}（{node.get('class_type')}）没有输入字段 "
                    f"{binding.field!r}；现有: {sorted(inputs)}"
                )
            inputs[binding.field] = value
        return wf

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "nodes": len(self.api_workflow),
            "bindings": {
                k: {"node_id": v.node_id, "field": v.field} for k, v in self.bindings.items()
            },
            "output_nodes": self.output_nodes,
            "required_models": self.required_models,
        }


# --------------------------------------------------------------------- HTTP 细节


def _http(
    instance: ComfyInstance,
    path: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    timeout: int = 30,
    raw: bool = False,
) -> Any:
    url = instance.endpoint.rstrip("/") + path
    req = urllib.request.Request(url, data=body, method=method, headers=instance.headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:500].decode("utf-8", "replace")
        raise VideoProviderError(f"HTTP {exc.code} {path}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ComfyUnreachable(
            f"ComfyUI 不可达 {instance.endpoint}: {exc.reason}。"
            f"实例 {instance.name} 可能未启动"
        ) from exc
    if raw:
        return payload, ctype
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return payload


def _upload_image(instance: ComfyInstance, path: Path, subfolder: str = "onedrama") -> str:
    """上传首帧/尾帧图，返回 ComfyUI 侧的文件名（供 LoadImage 节点引用）。"""
    boundary = f"----onedrama{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for key, value in (("subfolder", subfolder), ("type", "input"), ("overwrite", "true")):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; '
        f'filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
    )
    parts.append(path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    url = instance.endpoint.rstrip("/") + "/upload/image"
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            **{k: v for k, v in instance.headers().items() if k.lower() != "content-type"},
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise ComfyUnreachable(f"上传参考图失败: {exc}") from exc
    name = data.get("name")
    if not name:
        raise VideoProviderError(f"上传响应缺少 name: {data}")
    return f"{subfolder}/{name}" if data.get("subfolder") else name


def _extract_videos(history_entry: dict[str, Any], output_nodes: list[str]) -> list[dict[str, Any]]:
    """从 history 里挑出视频产物。按扩展名判定，不依赖节点类型名。"""
    found: list[dict[str, Any]] = []
    outputs = history_entry.get("outputs") or {}
    for node_id, node_out in outputs.items():
        if output_nodes and node_id not in output_nodes:
            continue
        if not isinstance(node_out, dict):
            continue
        for value in node_out.values():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict):
                    continue
                filename = str(item.get("filename", ""))
                if filename.lower().endswith(VIDEO_EXTENSIONS):
                    found.append({**item, "node_id": node_id})
    return found


# --------------------------------------------------------------------- Provider


@dataclass(slots=True)
class VideoRequest:
    shot_id: str
    prompt: str
    output_path: Path
    workflow_name: str = "minimax_h3"
    first_frame: Path | None = None
    last_frame: Path | None = None
    negative_prompt: str | None = None
    seed: int | None = None
    duration_seconds: float | None = None
    fps: int | None = None
    width: int | None = None
    height: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class ComfyVideoProvider:
    """把「生成一段视频」抽象成 submit / wait / fetch 三段。"""

    name = "comfy-video"

    def __init__(
        self,
        registry: InstanceRegistry | None = None,
        *,
        capability: str = "video",
        poll_seconds: float = 3.0,
    ) -> None:
        # registry 可选：交互式调试时不想先建注册表。
        # 与 ComfyMusicProvider 保持同一签名，避免「一个要传一个不用传」的坑。
        self.registry = registry or InstanceRegistry()
        self.capability = capability
        self.poll_seconds = poll_seconds
        self._workflows: dict[str, VideoWorkflow] = {}

    def workflow(self, name: str) -> VideoWorkflow:
        if name not in self._workflows:
            self._workflows[name] = VideoWorkflow.load(name)
        return self._workflows[name]

    # ------------------------------------------------------------------ 提交

    def submit(self, request: VideoRequest) -> ProviderResult:
        wf = self.workflow(request.workflow_name)

        def _do(instance: ComfyInstance) -> ProviderResult:
            values: dict[str, Any] = {
                "prompt": request.prompt,
                "negative_prompt": request.negative_prompt,
                "seed": request.seed,
                "duration": request.duration_seconds,
                "fps": request.fps,
                "width": request.width,
                "height": request.height,
            }
            if request.first_frame and "first_frame" in wf.bindings:
                values["first_frame"] = _upload_image(instance, request.first_frame)
            if request.last_frame and "last_frame" in wf.bindings:
                values["last_frame"] = _upload_image(instance, request.last_frame)
            values.update(request.extra)

            api = wf.apply(values)
            payload = json.dumps(
                {"prompt": api, "client_id": f"onedrama-{uuid.uuid4().hex[:8]}"}
            ).encode("utf-8")
            resp = _http(instance, "/prompt", method="POST", body=payload, timeout=180)
            if not isinstance(resp, dict):
                raise VideoProviderError(f"/prompt 返回非 JSON: {str(resp)[:200]}")
            if resp.get("node_errors"):
                raise VideoProviderError(
                    "工作流校验失败（参数名或连线不对）: "
                    + json.dumps(resp["node_errors"], ensure_ascii=False)[:600]
                )
            prompt_id = resp.get("prompt_id")
            if not prompt_id:
                raise VideoProviderError(f"/prompt 响应缺少 prompt_id: {str(resp)[:300]}")

            return ProviderResult(
                provider=self.name,
                provider_task_id=encode_task_id(instance.id, prompt_id),
                status=ProviderStatus.RUNNING,
                raw={"instance_id": instance.id, "prompt_id": prompt_id},
            )

        # run_with_failover 返回 (instance, result)；直接返回会让调用方拿到 tuple
        _, result = self.registry.run_with_failover(self.capability, _do)
        return result

    # ------------------------------------------------------------------ 等待

    def wait(
        self,
        task_id: str,
        *,
        timeout_seconds: int | None = None,
    ) -> ProviderResult:
        instance_id, prompt_id = decode_task_id(task_id)
        instance = self.registry.get(instance_id)
        deadline = time.time() + (timeout_seconds or instance.timeout_seconds)

        while time.time() < deadline:
            hist = _http(instance, f"/history/{prompt_id}", timeout=30)
            if isinstance(hist, dict) and prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    return ProviderResult(
                        provider=self.name,
                        provider_task_id=task_id,
                        status=ProviderStatus.FAILED,
                        error_code="workflow_error",
                        error_message=str(status.get("messages"))[:600],
                    )
                return ProviderResult(
                    provider=self.name,
                    provider_task_id=task_id,
                    status=ProviderStatus.SUCCEEDED,
                    raw={"history": entry, "instance_id": instance_id},
                )
            time.sleep(self.poll_seconds)

        return ProviderResult(
            provider=self.name,
            provider_task_id=task_id,
            status=ProviderStatus.SUBMISSION_UNKNOWN,
            error_code="timeout",
            error_message=(
                f"等待 {timeout_seconds or instance.timeout_seconds}s 仍未完成。"
                f"任务可能仍在跑 —— 不要盲目重提，先查实例队列: "
                f"{instance.endpoint}/queue"
            ),
        )

    # ------------------------------------------------------------------ 取回

    def fetch(self, task_id: str, output_path: Path) -> ProviderResult:
        instance_id, prompt_id = decode_task_id(task_id)
        instance = self.registry.get(instance_id)
        hist = _http(instance, f"/history/{prompt_id}", timeout=30)
        if not isinstance(hist, dict) or prompt_id not in hist:
            return ProviderResult(
                provider=self.name,
                provider_task_id=task_id,
                status=ProviderStatus.FAILED,
                error_code="not_found",
                error_message=f"实例 {instance.name} 的 history 里没有 {prompt_id}",
            )
        entry = hist[prompt_id]
        # 取回阶段不依赖具体工作流：history 里任何以视频扩展名结尾的产物都算。
        # 这样即使换模型、换输出节点类型，取回逻辑也不用改。
        videos = _extract_videos(entry, [])
        if not videos:
            return ProviderResult(
                provider=self.name,
                provider_task_id=task_id,
                status=ProviderStatus.FAILED,
                error_code="no_video_output",
                error_message=(
                    "历史记录里没有视频产物。检查工作流是否用了 VideoCombine 类节点，"
                    f"以及是否在 mapping 的 output_nodes 里声明。outputs: "
                    f"{list((entry.get('outputs') or {}))}"
                ),
            )

        first = videos[0]
        query = urllib.parse.urlencode(
            {
                "filename": first.get("filename", ""),
                "subfolder": first.get("subfolder", ""),
                "type": first.get("type", "output"),
            }
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            payload, _ = _http(
                instance, f"/view?{query}", timeout=600, raw=True
            )
        except VideoProviderError as exc:
            return ProviderResult(
                provider=self.name,
                provider_task_id=task_id,
                status=ProviderStatus.FAILED,
                error_code="download_failed",
                error_message=str(exc),
            )
        output_path.write_bytes(payload)
        return ProviderResult(
            provider=self.name,
            provider_task_id=task_id,
            status=ProviderStatus.SUCCEEDED,
            result_assets=[str(output_path)],
        )

    # ------------------------------------------------------------------ 一步到位

    def generate(self, request: VideoRequest) -> ProviderResult:
        submitted = self.submit(request)
        if submitted.status is not ProviderStatus.RUNNING:
            return submitted

        assert submitted.provider_task_id
        waited = self.wait(submitted.provider_task_id)
        if waited.status is not ProviderStatus.SUCCEEDED:
            return waited
        return self.fetch(submitted.provider_task_id, request.output_path)


def encode_task_id(instance_id: str, prompt_id: str) -> str:
    return f"{instance_id}::{prompt_id}"


def decode_task_id(task_id: str) -> tuple[str, str]:
    if "::" not in task_id:
        raise VideoProviderError(
            f"非法的 provider_task_id {task_id!r}；应为 '<instance_id>::<prompt_id>'"
        )
    instance_id, prompt_id = task_id.split("::", 1)
    return instance_id, prompt_id
