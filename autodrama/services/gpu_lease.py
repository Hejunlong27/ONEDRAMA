"""GPU 租约：保证同一块卡上任意时刻只驻留一套 TTS。

## 为什么需要这层

本机 8GB 显存，两套模型的常驻需求是：

    Qwen3-TTS（音色设计）  4.18 GB
    IndexTTS 2.5（量产配音） 3.8  GB

加起来 8GB 出头，实测直接 `CUDA error: unknown error` —— 不是慢，是崩。
所以流水线必须严格遵守「先设计、后量产」，且切换瞬间就把上一套卸掉。

## 三种状态与对应动作

| 想做的事 | 检测到对方在跑 | 动作 |
|---|---|---|
| 设计音色 | IndexTTS 活着且已加载模型 | 拒绝并给出人工操作指引（不让它静默崩） |
| 量产配音 | Qwen3-TTS 活着且可能有模型 | 调它的 `/unload`，等显存回落再放行 |
| 任意 | 对方服务没起 | 直接放行 |

## 为什么不自动启停 IndexTTS

它的冷启动要 ~100 秒（11GB 权重 + codec 加载）。在流水线里自动停掉它，
下一次量产就要多等两分钟，体验比省那 4GB 更差。所以策略是**保 IndexTTS 常驻、
让 Qwen 按需加载卸载** —— 后者重载只要 7 秒。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

VOICE_DESIGN_URL = "http://127.0.0.1:9890"
TTS_URL = "http://127.0.0.1:9880"

#: 卸载后等显存真正回落的超时。CUDA 释放不是瞬时的，实测 1~3 秒。
RELEASE_TIMEOUT_SECONDS = 15.0


class GPUBusy(RuntimeError):
    """显存被另一套模型占着，且无法自动让出。"""


@dataclass(slots=True)
class LeaseState:
    voice_design_alive: bool
    voice_design_loaded: bool
    tts_alive: bool
    tts_loaded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "voice_design_alive": self.voice_design_alive,
            "voice_design_loaded": self.voice_design_loaded,
            "tts_alive": self.tts_alive,
            "tts_loaded": self.tts_loaded,
        }


def _get(url: str, timeout: float = 4.0) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def _post(url: str, timeout: float = 20.0) -> dict[str, Any] | None:
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def inspect(design_url: str = VOICE_DESIGN_URL, tts_url: str = TTS_URL) -> LeaseState:
    design = _get(f"{design_url.rstrip('/')}/health")
    tts = _get(f"{tts_url.rstrip('/')}/health")
    return LeaseState(
        voice_design_alive=design is not None,
        voice_design_loaded=bool(design and design.get("ready")),
        tts_alive=tts is not None,
        tts_loaded=bool(tts and tts.get("ready")),
    )


def release_voice_design(
    design_url: str = VOICE_DESIGN_URL,
    *,
    timeout: float = RELEASE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """让音色设计服务卸掉模型。服务没起或本来就没加载，都算成功。"""
    state = inspect(design_url=design_url, tts_url="http://127.0.0.1:1")
    if not state.voice_design_alive:
        return {"unloaded": False, "reason": "音色设计服务未运行"}

    started = time.time()
    result = _post(f"{design_url.rstrip('/')}/unload")
    while time.time() - started < timeout:
        health = _get(f"{design_url.rstrip('/')}/health", timeout=2)
        if health is not None and not health.get("ready"):
            return {
                "unloaded": True,
                "elapsed_ms": round((time.time() - started) * 1000),
                "vram_free_gb": (result or {}).get("vram_free_gb"),
            }
        time.sleep(0.5)
    return {
        "unloaded": False,
        "reason": f"{timeout}s 内未见 ready=false，可能未真正释放；若后端无 /unload 接口需手工重启服务",
        "raw": result,
    }


def ensure_tts_can_run(
    design_url: str = VOICE_DESIGN_URL,
    tts_url: str = TTS_URL,
) -> dict[str, Any]:
    """量产配音前的准入检查：把 Qwen3-TTS 挤走，确认 IndexTTS 在。"""
    state = inspect(design_url, tts_url)
    released: dict[str, Any] = {"unloaded": False, "reason": "无需释放"}

    if state.voice_design_alive and state.voice_design_loaded:
        released = release_voice_design(design_url)

    if not state.tts_alive:
        raise GPUBusy(
            f"IndexTTS 服务未启动（{tts_url}）。\n"
            "启动命令：python scripts/indextts_server.py"
        )
    return {"released_voice_design": released, "tts_alive": True}


def ensure_design_can_run(
    design_url: str = VOICE_DESIGN_URL,
    tts_url: str = TTS_URL,
) -> dict[str, Any]:
    """音色设计前的准入检查：IndexTTS 常驻就不能设计，明确拒绝而不是让它崩。"""
    state = inspect(design_url, tts_url)
    if not state.voice_design_alive:
        raise GPUBusy(
            f"音色设计服务未启动（{design_url}）。\n"
            "启动命令见 README「音色设计服务」一节（需 transformers 4.57 隔离环境）"
        )
    if state.tts_alive and state.tts_loaded:
        raise GPUBusy(
            "检测到 IndexTTS 常驻显存（3.8GB），与 Qwen3-TTS（4.18GB）相加会超过 8GB，"
            "实测直接 CUDA error。\n"
            "操作：先停掉 IndexTTS 服务（关闭它的终端窗口），设计完再启动。\n"
            "为什么不做自动停：它冷启动要 ~100 秒，自动停掉的代价比省显存更大。"
        )
    return {"design_alive": True, "tts_occupied": False}
