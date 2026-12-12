"""音色库：设计出来的音色、导入的参考音，统一登记成可复用条目。

## 存在的理由

解说漫的核心资产不是某一集，是**角色音色**。一条好音色要反复用几十集，
所以必须落成文件 + 元数据，而不是散落在各集的临时目录里。

一条音色 = 一段 wav（IndexTTS 的 `spk_audio_prompt`）+ 一段描述（可再设计）。

设计音色（Qwen3-TTS）和克隆音色（IndexTTS）在**下游完全等价** ——
都只是「一段参考音频」。所以库里不区分来源，只记 `source` 供追溯。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from autodrama.services.media_probe import ProbeError, probe


class VoiceLibraryError(RuntimeError):
    pass


@dataclass(slots=True)
class VoiceEntry:
    id: str
    name: str
    audio_path: str
    duration_seconds: float | None = None
    instruct: str = ""
    #: design = Qwen3-TTS 造出来的；import = 外部导入的参考音
    source: str = "import"
    sample_text: str = ""
    tags: list[str] = field(default_factory=list)
    created_at: float = 0.0
    note: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.audio_path) and Path(self.audio_path).exists()


class VoiceLibrary:
    """一个目录 + 一份 index.json。目录结构简单到可以直接拿资源管理器管理。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.json"
        self._entries: dict[str, VoiceEntry] = {}
        self._load()

    # ------------------------------------------------------------------ 持久化

    def _load(self) -> None:
        if not self.index_path.exists():
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise VoiceLibraryError(f"音色索引损坏 {self.index_path}: {exc}") from exc
        for item in raw.get("voices", []):
            try:
                entry = VoiceEntry(**item)
            except TypeError:
                continue
            self._entries[entry.id] = entry

    def _save(self) -> None:
        payload = {
            "version": 1,
            "voices": [asdict(e) for e in self._entries.values()],
        }
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)  # 原子替换，避免半截文件

    # ------------------------------------------------------------------ 查询

    def list(self) -> list[VoiceEntry]:
        return sorted(self._entries.values(), key=lambda e: e.created_at, reverse=True)

    def get(self, voice_id: str) -> VoiceEntry:
        entry = self._entries.get(voice_id)
        if entry is None:
            raise VoiceLibraryError(f"音色不存在: {voice_id}")
        return entry

    def resolve_audio(self, voice_id: str) -> Path:
        """给 IndexTTS 用的参考音频路径。文件丢了就明确报错。"""
        entry = self.get(voice_id)
        path = Path(entry.audio_path)
        if not path.exists():
            raise VoiceLibraryError(
                f"音色 {entry.name} 的参考音频丢失: {path}\n"
                f"  修复: 重新导入音频，或删除该条目"
            )
        return path

    # ------------------------------------------------------------------ 写入

    def _slug(self, name: str) -> str:
        base = re.sub(r"[^\w\-]+", "_", name, flags=re.UNICODE).strip("_") or "voice"
        return base[:40]

    def import_audio(
        self,
        path: str | Path,
        *,
        name: str,
        instruct: str = "",
        tags: list[str] | None = None,
        note: str = "",
    ) -> VoiceEntry:
        src = Path(path)
        if not src.exists():
            raise VoiceLibraryError(f"音频不存在: {src}")
        try:
            info = probe(src)
        except ProbeError as exc:
            raise VoiceLibraryError(f"不是可用的音频: {exc}") from exc
        if not info.has_audio:
            raise VoiceLibraryError(f"文件里没有音轨: {src}")
        if info.duration_seconds and info.duration_seconds > 60:
            # IndexTTS 的参考音越短越稳，超过 60s 反而容易带入口音漂移
            note = (note + " | 参考音超过 60s，建议截取 5~15s").strip(" |")

        vid = uuid.uuid4().hex[:10]
        dest = self.root / f"{self._slug(name)}_{vid}{src.suffix or '.wav'}"
        if src.resolve() != dest.resolve():
            dest.write_bytes(src.read_bytes())

        entry = VoiceEntry(
            id=vid,
            name=name,
            audio_path=str(dest),
            duration_seconds=info.duration_seconds,
            instruct=instruct,
            source="import",
            tags=tags or [],
            created_at=time.time(),
            note=note,
        )
        self._entries[vid] = entry
        self._save()
        return entry

    def add_designed(
        self,
        audio_path: str | Path,
        *,
        name: str,
        instruct: str,
        sample_text: str = "",
        tags: list[str] | None = None,
    ) -> VoiceEntry:
        """登记 Qwen3-TTS 设计出来的音色。文件已在库里则直接接管。"""
        src = Path(audio_path)
        if not src.exists():
            raise VoiceLibraryError(f"设计产物不存在: {src}")
        try:
            info = probe(src)
        except ProbeError as exc:
            raise VoiceLibraryError(f"设计产物无法解析: {exc}") from exc

        vid = uuid.uuid4().hex[:10]
        dest = self.root / f"{self._slug(name)}_{vid}.wav"
        if src.resolve() != dest.resolve():
            dest.write_bytes(src.read_bytes())

        entry = VoiceEntry(
            id=vid,
            name=name,
            audio_path=str(dest),
            duration_seconds=info.duration_seconds,
            instruct=instruct,
            source="design",
            sample_text=sample_text,
            tags=tags or [],
            created_at=time.time(),
        )
        self._entries[vid] = entry
        self._save()
        return entry

    def delete(self, voice_id: str, *, remove_file: bool = True) -> None:
        entry = self.get(voice_id)
        self._entries.pop(voice_id, None)
        self._save()
        if remove_file:
            path = Path(entry.audio_path)
            if path.exists() and path.parent.resolve() == self.root.resolve():
                path.unlink()

    def summary(self) -> dict[str, Any]:
        items = self.list()
        return {
            "root": str(self.root),
            "count": len(items),
            "ready": sum(1 for e in items if e.ready),
            "designed": sum(1 for e in items if e.source == "design"),
            "voices": [asdict(e) for e in items],
        }
