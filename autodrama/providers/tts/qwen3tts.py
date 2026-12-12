"""Qwen3-TTS 音色设计适配器（HTTP 客户端）。

## 职责只有一件事

**把一段音色描述变成一段参考音频。**

它不做配音。配音由 IndexTTS 量产 —— 这是实测出来的分工：

    IndexTTS 2.5   单句 5.4s，RTF 1.06，但只能克隆，不能凭空造音色
    Qwen3-TTS      单句 30.2s，RTF 2.49，唯一能做「按文字描述造音色」

所以正确用法是：用 Qwen 反复试音色描述（每次几十秒）→ 挑中一条出 5~10 秒
干净样音 → 存进音色库 → 后面几百句都交给 IndexTTS 克隆。

一条音色只用 Qwen 生成一次，成本可忽略；量产全走 IndexTTS，速度差 5 倍。

## 服务端

见 `tools/qwen3tts_server.py`（独立进程，transformers 4.57 隔离环境）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from autodrama.providers.base import ProviderNotReady
from autodrama.services.media_probe import ProbeError, probe

DEFAULT_BASE_URL = "http://127.0.0.1:9890"


class VoiceDesignError(RuntimeError):
    pass


class Qwen3TTSDesignProvider:
    """音色设计能力。产出**参考音频**，不产出成片配音。"""

    name = "qwen3tts-voicedesign"

    #: 这是设计能力，不是批量合成能力 —— 上层据此决定路由
    capability = "voice_design"

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout_seconds: int = 420,
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.ffprobe_bin = ffprobe_bin

    # ------------------------------------------------------------------ 健康

    def health_check(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "provider": self.name,
            "base_url": self.base_url,
            "ready": False,
            "reasons": [],
        }
        try:
            with urllib.request.urlopen(f"{self.base_url}/health", timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            result.update({k: data.get(k) for k in ("model_exists", "isolated_exists", "transformers", "device")})
            result["ready"] = bool(data.get("model_exists")) and bool(data.get("isolated_exists"))
            if not data.get("model_exists"):
                result["reasons"].append(f"服务端模型缺失: {data.get('model_dir')}")
            if not data.get("isolated_exists"):
                result["reasons"].append(f"服务端隔离环境缺失: {data.get('isolated_dir')}")
        except urllib.error.URLError as exc:
            result["reasons"].append(
                f"服务未启动 ({exc.reason})。运行: python tools/qwen3tts_server.py"
            )
        except Exception as exc:  # noqa: BLE001
            result["reasons"].append(f"{type(exc).__name__}: {exc}")
        return result

    # ------------------------------------------------------------------ 设计

    def design(
        self,
        text: str,
        instruct: str,
        output_path: str | Path,
        *,
        language: str | None = "Chinese",
        seed: int | None = None,
    ) -> dict[str, Any]:
        """生成一段音频并用 ffprobe 校验真实时长。

        `text` 是试听台词（建议 10~25 字，能听出音色和语气即可）；
        `instruct` 是音色描述（自然语言，越具体越好）。
        """
        if not text.strip():
            raise VoiceDesignError("试听台词不能为空")
        if not instruct.strip():
            raise VoiceDesignError("音色描述不能为空 —— 这是 VoiceDesign 的唯一输入")

        payload = json.dumps(
            {"text": text, "instruct": instruct, "language": language, "seed": seed},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/design",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                body = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            raise VoiceDesignError(f"设计失败 HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ProviderNotReady(
                f"音色设计服务不可达 {self.base_url}: {exc.reason}。"
                f"先启动: python tools/qwen3tts_server.py"
            ) from exc

        if not ctype.startswith("audio/") and body[:4] != b"RIFF":
            raise VoiceDesignError(f"服务返回的不是音频（content-type={ctype}）: {body[:200]}")
        out.write_bytes(body)

        try:
            info = probe(out, self.ffprobe_bin)
        except ProbeError as exc:
            raise VoiceDesignError(f"生成的音频无法解析: {exc}") from exc
        if not info.has_audio:
            raise VoiceDesignError("生成的音频没有音轨")

        return {
            "audio_path": str(info.path),
            "duration_seconds": info.duration_seconds,
            "sample_rate": info.sample_rate,
            "provider": self.name,
        }
