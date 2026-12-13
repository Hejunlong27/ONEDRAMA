"""ComfyUI 版 BGM 生成（YuE2 safetensors，全部能力走同一个 ComfyUI 接口）。

## 为什么换成这一版

之前接的是 `YuE2 Studio`（独立 Tauri 应用 + C++ ggml 引擎，MCP 协议）。
它能用，但把项目拆成了两个世界：图像/视频在 ComfyUI，BGM 在另一个进程的
私有协议里。后果是——

1. **两套显存管理**：ComfyUI 有自己的模型缓存与卸载策略，Studio 有自己的，
   互相不知道对方占了多少，8GB 卡上切换时只能靠人肉协调。
2. **两套任务语义**：ComfyUI 是 prompt_id + history 轮询，Studio 是 job_id +
   song_job_get，编排层要为每种能力写一套。
3. **两套部署**：多机并行时，每台机器都要装 Studio 并配 MCP 端口。

换成 ComfyUI 的 YuE2 节点后，BGM 与出图/出视频走**完全相同的路径**：
`InstanceRegistry` 选实例 → 提交 API 工作流 → 轮询 history → 取回文件。
显存、失败转移、多镜像调度全部复用，不需要第二套。

## 与视频 provider 的差异

只有两处：产物扩展名是音频，取回后要用 ffprobe 校验（ComfyUI 偶尔会
产出 0 字节文件而当成功）。其余逻辑直接复用 `VideoWorkflow` 的工作流加载
与参数注入——因为它本质就是「API 工作流 + 语义映射」，与模态无关。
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

from autodrama.core.instances import ComfyInstance, InstanceRegistry
from autodrama.core.zones import resource_path
from autodrama.providers.video.comfy_video import (
    VideoProviderError,
    VideoWorkflow,
    _http,
)

#: BGM 工作流目录（随程序分发，打包后位置会变）
MUSIC_WORKFLOW_DIR = resource_path("workflows", "music")

#: ComfyUI 的 SaveAudio 节点产出的扩展名
AUDIO_EXTENSIONS = (".flac", ".wav", ".mp3", ".ogg", ".m4a")


class MusicError(VideoProviderError):
    pass


@dataclass(slots=True)
class BgmResult:
    ok: bool
    audio_path: Path | None = None
    duration_seconds: float | None = None
    sample_rate: int | None = None
    provider_task_id: str = ""
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def _extract_audio(history_entry: dict[str, Any], output_nodes: list[str]) -> list[dict[str, Any]]:
    """从 history 里挑音频产物。按扩展名判定，不依赖节点类型名。"""
    found: list[dict[str, Any]] = []
    for node_id, node_out in (history_entry.get("outputs") or {}).items():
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
                if str(item.get("filename", "")).lower().endswith(AUDIO_EXTENSIONS):
                    found.append({**item, "node_id": node_id})
    return found


class ComfyMusicProvider:
    """BGM 生成：与图像/视频共用实例池与工作流机制。"""

    name = "comfy-music"
    capability = "music"

    def __init__(
        self,
        registry: InstanceRegistry | None = None,
        *,
        poll_seconds: float = 3.0,
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.registry = registry or InstanceRegistry()
        self.poll_seconds = poll_seconds
        self.ffprobe_bin = ffprobe_bin
        self._workflows: dict[str, VideoWorkflow] = {}

    def workflow(self, name: str = "yue2_bgm") -> VideoWorkflow:
        if name not in self._workflows:
            self._workflows[name] = VideoWorkflow.load(name, directory=MUSIC_WORKFLOW_DIR)
        return self._workflows[name]

    # ------------------------------------------------------------------ 提交

    def submit(
        self,
        *,
        style: str,
        duration_seconds: float = 60.0,
        seed: int | None = None,
        workflow_name: str = "yue2_bgm",
    ) -> str:
        """提交生成任务，返回 `<instance_id>::<prompt_id>`。"""
        wf = self.workflow(workflow_name)
        api = wf.apply(
            {
                "prompt": style,
                "seed": seed if seed is not None else int(time.time()) % 2**31,
                "duration": float(duration_seconds),
            }
        )

        def _do(instance: ComfyInstance) -> str:
            payload = json.dumps(
                {"prompt": api, "client_id": f"onedrama-{uuid.uuid4().hex[:8]}"}
            ).encode("utf-8")
            resp = _http(instance, "/prompt", method="POST", body=payload, timeout=180)
            if not isinstance(resp, dict):
                raise MusicError(f"/prompt 返回非 JSON: {str(resp)[:200]}")
            if resp.get("node_errors"):
                raise MusicError(
                    "工作流校验失败: "
                    + json.dumps(resp["node_errors"], ensure_ascii=False)[:600]
                )
            prompt_id = resp.get("prompt_id")
            if not prompt_id:
                raise MusicError(f"/prompt 响应缺少 prompt_id: {str(resp)[:300]}")
            return f"{instance.id}::{prompt_id}"

        # run_with_failover 返回 (instance, result) —— 只取 task_id，
        # 实例信息已经编码在 "<instance_id>::<prompt_id>" 里了
        _, task_id = self.registry.run_with_failover(self.capability, _do)
        return task_id

    # ------------------------------------------------------------------ 等待

    def wait(self, task_id: str, *, timeout_seconds: int = 1800) -> dict[str, Any]:
        instance_id, prompt_id = task_id.split("::", 1)
        instance = self.registry.get(instance_id)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            hist = _http(instance, f"/history/{prompt_id}", timeout=30)
            if isinstance(hist, dict) and prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    raise MusicError(f"工作流执行失败: {str(status.get('messages'))[:600]}")
                return entry
            time.sleep(self.poll_seconds)
        raise MusicError(
            f"等待 {timeout_seconds}s 仍未完成。任务可能仍在跑，先查实例队列: "
            f"{instance.endpoint}/queue"
        )

    # ------------------------------------------------------------------ 取回

    def fetch(self, task_id: str, entry: dict[str, Any], output_path: Path) -> BgmResult:
        instance_id, _ = task_id.split("::", 1)
        instance = self.registry.get(instance_id)
        wf = self.workflow()
        audios = _extract_audio(entry, wf.output_nodes)
        if not audios:
            return BgmResult(
                ok=False,
                provider_task_id=task_id,
                error=(
                    "历史记录里没有音频产物。检查输出节点是否为 SaveAudio，"
                    f"以及 mapping 的 output_nodes。outputs: {list((entry.get('outputs') or {}))}"
                ),
            )

        first = audios[0]
        query = urllib.parse.urlencode(
            {
                "filename": first.get("filename", ""),
                "subfolder": first.get("subfolder", ""),
                "type": first.get("type", "output"),
            }
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            payload, _ = _http(instance, f"/view?{query}", timeout=900, raw=True)
        except Exception as exc:  # noqa: BLE001
            return BgmResult(ok=False, provider_task_id=task_id, error=f"下载失败: {exc}")
        output_path.write_bytes(payload)

        # ComfyUI 偶尔会产出 0 字节文件并报成功 —— 必须校验
        if output_path.stat().st_size < 1024:
            return BgmResult(
                ok=False,
                provider_task_id=task_id,
                error=f"产物过小（{output_path.stat().st_size} 字节），工作流可能没真正出音频",
            )

        from autodrama.services.media_probe import ProbeError, probe

        try:
            info = probe(output_path, self.ffprobe_bin)
        except ProbeError as exc:
            return BgmResult(ok=False, provider_task_id=task_id, error=f"产物无法解析: {exc}")

        return BgmResult(
            ok=True,
            audio_path=output_path,
            duration_seconds=info.duration_seconds,
            sample_rate=info.sample_rate,
            provider_task_id=task_id,
        )

    # ------------------------------------------------------------------ 一步到位

    def generate(
        self,
        *,
        style: str,
        output_path: Path,
        duration_seconds: float = 60.0,
        seed: int | None = None,
        timeout_seconds: int = 1800,
    ) -> BgmResult:
        task_id = self.submit(
            style=style, duration_seconds=duration_seconds, seed=seed
        )
        try:
            entry = self.wait(task_id, timeout_seconds=timeout_seconds)
        except MusicError as exc:
            return BgmResult(ok=False, provider_task_id=task_id, error=str(exc))
        return self.fetch(task_id, entry, output_path)
