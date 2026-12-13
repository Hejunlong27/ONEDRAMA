"""YuE2 Studio MCP 客户端（BGM 生成入口）。

## 协议是实测出来的，不是猜的

本机 `YuE2-Studio.exe` 在 **8791** 端口暴露一个 MCP over HTTP 服务，218 个工具。
握手要点（错一个就是 404/415）：

    POST http://127.0.0.1:8791/mcp
    Content-Type: application/json
    Accept: application/json, text/event-stream
    MCP-Protocol-Version: 2026-07-28     ← 版本号写错会被拒
    body: {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{...}}

响应可能是 `application/json`，也可能是 SSE（`text/event-stream`，取最后一个
`data: ` 帧）。两种都要处理，否则会随机解析失败。

## 为什么不用它的 Python SDK

没有 SDK。引擎是 C++，Studio 是 Tauri，协议就是裸 JSON-RPC。
用 httpx 直接打，比引依赖稳。

## 模型

    YuE2-3B-Q8_0.gguf        3.6 GB   主干
    YuE2-Vae-F32.gguf        506 MB   声码器
    SheetSage2-Q8_0.gguf     101 MB   ABC 记谱
    MERT-v2-FullSong-Q8_0    861 MB   特征
    nar_lora_joint_v9.safetensors     135 MB  解码 adapter
    adapters/yue2-instrumental/       纯器乐 LoRA

8GB 卡上它与 IndexTTS / Qwen3-TTS **不能共存**，走 GPU 租约切换。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx


class YuE2Error(RuntimeError):
    pass


class YuE2Offline(YuE2Error):
    pass


#: 引擎 MCP 端点的协议版本。硬编码是不得已 —— 它是引擎实现的一部分，
#: 写在引擎源码里，没有发现接口。
MCP_PROTOCOL = "2026-07-28"
DEFAULT_URL = "http://127.0.0.1:8791/mcp"
#: /health 与 /mcp 同端口
DEFAULT_HEALTH = "http://127.0.0.1:8791/health"


@dataclass(slots=True)
class SongJob:
    job_id: str
    status: str
    phase: str = ""
    message: str = ""
    raw: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.raw is None:
            self.raw = {}

    @property
    def finished(self) -> bool:
        return self.status in ("done", "failed", "cancelled", "error")


class YuE2Client:
    """YuE2 Studio 的 MCP 客户端。线程安全靠 httpx 内部池。"""

    def __init__(
        self,
        url: str = DEFAULT_URL,
        *,
        timeout_seconds: float = 180.0,
        health_url: str = DEFAULT_HEALTH,
    ) -> None:
        self.url = url
        self.timeout_seconds = timeout_seconds
        self.health_url = health_url
        self._rpc_id = 0
        self._tools: dict[str, dict] | None = None

    # ------------------------------------------------------------------ 传输

    def _post(self, payload: dict, timeout: float | None = None) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL,
        }
        try:
            # trust_env=False：系统代理会把 127.0.0.1 也代理掉，导致「引擎离线」
            with httpx.Client(timeout=timeout or self.timeout_seconds, trust_env=False) as client:
                resp = client.post(self.url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise YuE2Offline(
                f"无法连接 YuE2 引擎（{self.url}）：{exc}\n"
                f"启动方式：双击 D:\\编程\\ai音乐创作工作台\\vendor\\YuE2-Studio\\YuE2-Studio.exe"
            ) from exc
        if resp.status_code >= 400:
            raise YuE2Error(f"引擎 HTTP {resp.status_code}: {resp.text[:300]}")

        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            frames = [l[6:] for l in resp.text.splitlines() if l.startswith("data: ")]
            if not frames:
                raise YuE2Error("引擎返回空 SSE 流")
            return json.loads(frames[-1])
        return resp.json()

    def _rpc(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        self._rpc_id += 1
        body = self._post(
            {"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": params or {}},
            timeout=timeout,
        )
        if "error" in body:
            raise YuE2Error(str(body["error"])[:400])
        return body.get("result", {})

    def call(self, tool: str, arguments: dict | None = None, timeout: float | None = None) -> dict:
        """调一个工具，返回解析后的 JSON（引擎把结果塞在 content[].text 里）。"""
        result = self._rpc(
            "tools/call", {"name": tool, "arguments": arguments or {}}, timeout=timeout
        )
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        joined = "\n".join(t for t in texts if t).strip()
        if not joined:
            return {}
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return {"_text": joined}

    # ------------------------------------------------------------------ 能力

    def health(self) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=5, trust_env=False) as c:
                r = c.get(self.health_url)
            return {"online": r.status_code == 200, "body": r.json() if r.status_code == 200 else r.text[:200]}
        except httpx.HTTPError as exc:
            return {"online": False, "error": str(exc)[:200]}

    def tools(self, refresh: bool = False) -> dict[str, dict]:
        if self._tools is None or refresh:
            result = self._rpc("tools/list")
            self._tools = {t["name"]: t for t in result.get("tools", [])}
        return self._tools

    def defaults(self) -> dict[str, Any]:
        return self.call("song_defaults")

    # ------------------------------------------------------------------ 生成

    def create_song(
        self,
        *,
        style: str,
        lyrics: str = "",
        title: str = "",
        duration_seconds: float | None = None,
        output_format: str = "flac",
        adapters: list[str] | None = None,
        seed: int | None = None,
        steps: int | None = None,
    ) -> SongJob:
        """提交生成任务。纯器乐 = lyrics 留空 + instrumental adapter。"""
        args: dict[str, Any] = {"style": style, "lyrics": lyrics, "output_format": output_format}
        if title:
            args["title"] = title
        if duration_seconds:
            args["duration_seconds"] = float(duration_seconds)
        if adapters:
            args["adapters"] = adapters
        if seed is not None:
            args["seed"] = int(seed)
        if steps is not None:
            args["steps"] = int(steps)

        data = self.call("song_create", args, timeout=240)
        job_id = str(data.get("id") or data.get("job_id") or "")
        if not job_id:
            raise YuE2Error(f"song_create 未返回 job id: {json.dumps(data, ensure_ascii=False)[:300]}")
        return SongJob(
            job_id=job_id,
            status=str(data.get("status") or "queued"),
            phase=str(data.get("phase") or ""),
            message=str(data.get("message") or ""),
            raw=data,
        )

    def job(self, job_id: str) -> SongJob:
        data = self.call("song_job_get", {"job_id": job_id}, timeout=90)
        return SongJob(
            job_id=str(data.get("job_id") or job_id),
            status=str(data.get("status") or "unknown"),
            phase=str(data.get("phase") or ""),
            message=str(data.get("message") or ""),
            raw=data,
        )

    def wait(
        self,
        job_id: str,
        *,
        timeout_seconds: float = 900,
        poll_seconds: float = 6.0,
        on_progress: Any = None,
    ) -> SongJob:
        """轮询到结束。超时返回最后一次状态，**不重提**（重提会白烧一遍 GPU）。"""
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            job = self.job(job_id)
            if on_progress:
                on_progress(job)
            if job.finished:
                return job
            time.sleep(poll_seconds)
        return self.job(job_id)

    def library_files(self, song_id: str) -> dict[str, Any]:
        return self.call("library_song_files", {"song_id": song_id}, timeout=60)

    def library_songs(self) -> dict[str, Any]:
        return self.call("library_songs_list", {}, timeout=60)


@dataclass(slots=True)
class BgmRequest:
    """一条 BGM 生成请求。"""

    mood: str
    style: str
    duration_seconds: float
    title: str = ""
    seed: int | None = None


def request_id() -> str:
    return uuid.uuid4().hex[:8]
