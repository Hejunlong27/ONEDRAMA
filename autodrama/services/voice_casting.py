"""按角色批量设计音色 —— 把 cast 里的 `voice_brief` 变成音色库条目。

## 为什么用「角色自己的第一句台词」做试听样本

音色设计（VoiceDesign）对**样本文本**敏感：同一段描述，配「你好，这是测试」
和配「你放过我吧」，出来的音色成熟度不一样 —— 后者自带情绪语境，模型会把
语速和气息往那个方向拉。所以这里优先用该角色在原文里的第一句台词，
没有台词（纯旁白角色）才退回通用样本。

## 显存硬约束

Qwen3-TTS 占 4.18GB，IndexTTS 占 3.8GB，8GB 卡装不下两个。
所以本阶段必须**独占**运行：跑之前先停配音服务，跑完再起。
代码里不做自动启停（会引入进程管理复杂度），改为运行时探测：
检测到 IndexTTS 在跑就直接拒绝，并给出操作指引。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from autodrama.providers.tts.qwen3tts import Qwen3TTSDesignProvider, VoiceDesignError
from autodrama.services.cast import Cast, CastCharacter
from autodrama.services.voice_library import VoiceLibrary, VoiceLibraryError

DEFAULT_SAMPLE = "你放过我吧。"


class CastingError(RuntimeError):
    """音色分配失败。"""


@dataclass(slots=True)
class CastingReport:
    designed: int = 0
    reused: int = 0
    failed: list[tuple[str, str]] = None  # type: ignore[assignment]
    mapping: dict[str, str] = None  # type: ignore[assignment]
    #: 设计结束后显存释放结果，供 UI/日志核对
    released: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.failed is None:
            self.failed = []
        if self.mapping is None:
            self.mapping = {}
        if self.released is None:
            self.released = {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "designed": self.designed,
            "reused": self.reused,
            "failed": [{"character": n, "error": e} for n, e in self.failed],
            "mapping": self.mapping,
            "released": self.released,
        }


def _index_tts_running(base_url: str = "http://127.0.0.1:9880") -> bool:
    """探测配音服务是否**已加载模型**（仅活着但未加载不算占显存）。"""
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/health", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ready"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return False


def _first_dialogue(cast: Cast, character: CastCharacter) -> str:
    for line in cast.lines:
        if line.speaker == character.id and line.kind == "dialogue" and len(line.text) <= 40:
            cleaned = re.sub(r"[“”\"']", "", line.text).strip()
            if cleaned:
                return cleaned
    return DEFAULT_SAMPLE


def design_cast_voices(
    cast: Cast,
    library: VoiceLibrary,
    *,
    provider: Qwen3TTSDesignProvider | None = None,
    force: bool = False,
    only: list[str] | None = None,
    progress: Callable[[int, str], None] | None = None,
    tts_url: str = "http://127.0.0.1:9880",
) -> CastingReport:
    """为 cast 里每个还没有 voice_id 的角色设计音色。

    Args:
        force: 已有 voice_id 也重新设计（换了描述想重来）
        only: 只处理指定 character_id（时间轴上单个角色重做）
    """
    provider = provider or Qwen3TTSDesignProvider()
    progress = progress or (lambda pct, msg: None)
    report = CastingReport()

    if _index_tts_running(tts_url):
        raise CastingError(
            f"检测到 IndexTTS 已加载模型（{tts_url}），显存被占 3.8GB。\n"
            "Qwen3-TTS 需要 4.18GB，8GB 卡上两者相加必定 CUDA error。\n"
            "操作：先停掉 IndexTTS 服务，设计完音色再启动 —— 它冷启动要 ~100 秒，"
            "所以不做自动停。"
        )

    targets = [
        c for c in cast.characters
        if (only is None or c.id in only)
    ]
    total = max(1, len(targets))

    for i, char in enumerate(targets, 1):
        if char.voice_id and not force:
            report.reused += 1
            report.mapping[char.id] = char.voice_id
            progress(int(i / total * 100), f"{char.name} 复用已有音色")
            continue

        instruct = (char.voice_brief or "").strip()
        if not instruct:
            report.failed.append((char.name, "voice_brief 为空，没有音色描述可喂给 TTS"))
            continue

        sample = _first_dialogue(cast, char)
        tmp = library.root / f"_cast_{char.id}_{i}.wav"
        progress(int((i - 1) / total * 100), f"设计 {char.name} 的音色…")
        try:
            result = provider.design(
                text=sample,
                instruct=instruct,
                output_path=tmp,
                language="Chinese",
            )
            entry = library.add_designed(
                result["audio_path"],
                name=f"{char.name}",
                instruct=instruct,
                sample_text=sample,
                tags=["cast", char.id],
            )
            char.voice_id = entry.id
            report.mapping[char.id] = entry.id
            report.designed += 1
        except (VoiceDesignError, VoiceLibraryError) as exc:
            report.failed.append((char.name, str(exc)))
        except Exception as exc:  # noqa: BLE001 - 单个角色失败不该中断整批
            report.failed.append((char.name, f"{type(exc).__name__}: {exc}"))
        finally:
            if tmp.exists():
                tmp.unlink()

    # ★ 设计完立刻把模型卸掉，把显存让给 IndexTTS 量产。
    #   这一步不能省：用户下一步就是跑 tts，不卸载必 CUDA error。
    try:
        from autodrama.services.gpu_lease import release_voice_design

        report.released = release_voice_design()
    except Exception as exc:  # noqa: BLE001 - 卸载失败不该判定设计失败
        report.released = {"unloaded": False, "reason": f"{type(exc).__name__}: {exc}"}

    progress(100, f"完成：新设计 {report.designed}，复用 {report.reused}，失败 {len(report.failed)}")
    return report


def build_voice_map(cast: Cast) -> dict[str, str]:
    """character_id → voice_id，喂给 tts 阶段做音色路由。"""
    mapping: dict[str, str] = {}
    missing: list[str] = []
    for char in cast.characters:
        if char.voice_id:
            mapping[char.id] = char.voice_id
        elif not char.is_narrator:
            missing.append(char.name)
    if missing:
        raise CastingError(
            f"以下角色还没有音色：{missing}。先跑「音色分配」阶段"
        )
    if "narrator" not in mapping:
        # 旁白没配就借用第一个有音色的角色，并明确记录
        first = next(iter(mapping.values()), "")
        if first:
            mapping["narrator"] = first
    return mapping
