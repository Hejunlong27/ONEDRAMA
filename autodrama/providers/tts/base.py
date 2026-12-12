"""TTS 统一接口（规范 §11.1）。

★ 关键设计：**时间戳能力必须显式声明**。

基础项目 MoneyPrinterTurbo 的字幕链路强依赖 `edge_tts.SubMaker` 的词级
WordBoundary。更换 TTS 提供商后这条链路必然断。因此本接口把「是否原生
返回时间戳」提升为一等属性，让上层的字幕策略可以按能力选择路径：

    supports_timestamps=True  → 直接消费原生时间戳
    supports_timestamps=False → 走 ASR 反向对齐（faster-whisper）或分段累加
"""

from __future__ import annotations

from abc import abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from autodrama.providers.base import Provider


@dataclass(slots=True)
class EmotionSpec:
    """★ 抽象情绪语义 —— 剧本层只存这个，不存厂商方言。

    厂商映射示例（由各 adapter 翻译）：
      IndexTTS-2.5 : 自然语言描述 / 情感向量
      豆包          : 文本内嵌 [急切而发颤]
      MiniMax       : emotion=angry + (sighs)
      Azure         : <mstts:express-as style="angry" styledegree="1.5">
    """

    #: 中性语义标签，如 neutral / fear / angry / sad / joy / surprise / whisper
    label: str = "neutral"
    #: 强度 0.0–1.0，None 表示不指定
    intensity: float | None = None
    #: 自由描述，供支持自然语言情感控制的模型使用（IndexTTS-2.5 / 豆包）
    text_hint: str | None = None
    #: 非语言发声请求，如 breath / sigh / laugh / gasp
    non_verbal: tuple[str, ...] = ()


@dataclass(slots=True)
class TTSRequest:
    text: str
    #: 音色标识。IndexTTS-2.5 为参考音频路径或已注册音色 ID
    voice_id: str
    #: 语种。IndexTTS-2.5 取 "ZH" / "EN" / "JA" / "ES" / "AR"（大写）
    lang: str = "ZH"
    emotion: EmotionSpec | None = None
    speed: float = 1.0
    output_format: str = "wav"
    #: 省略时由 adapter 按 provider 约定决定是否请求时间戳
    want_timestamps: bool = True
    extra: dict[str, Any] | None = None


@dataclass(slots=True)
class TTSResult:
    audio_path: Path | None
    duration_seconds: float | None
    sample_rate: int | None = None
    channels: int | None = None
    codec: str | None = None
    provider_task_id: str | None = None
    #: 句级/词级时间戳，格式 [(start_s, end_s, text), ...]
    timestamps: list[tuple[float, float, str]] | None = None
    error_message: str | None = None
    #: 非致命问题（如某个情绪请求未能映射）。会被如实上报，不静默丢弃。
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.audio_path is not None and self.error_message is None


class TTSProvider(Provider):
    """TTS 提供商接口。"""

    #: 声明是否原生返回时间戳 —— 决定上层字幕策略
    supports_timestamps: bool = False
    #: 声明是否支持文本级情绪控制
    supports_emotion: bool = False
    #: 声明是否支持「卡时长」（对漫剧镜头对齐是刚需）
    supports_duration_control: bool = False
    #: 支持的语种
    languages: tuple[str, ...] = ()

    @abstractmethod
    def synthesize(self, request: TTSRequest, output_path: Path) -> TTSResult:
        """合成语音并落盘。

        返回结构必须包含**真实时长**（规范 §11.2：禁止按字数推算时间线）。
        """

    def probe_capabilities(self) -> dict[str, Any]:
        """返回能力声明，供上层与文档自动生成使用。"""
        return {
            "name": self.name,
            "supports_timestamps": self.supports_timestamps,
            "supports_emotion": self.supports_emotion,
            "supports_duration_control": self.supports_duration_control,
            "languages": list(self.languages),
        }
