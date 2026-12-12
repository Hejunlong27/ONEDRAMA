"""资产管理：内容哈希与缓存键（规范 §6.10 / §10.3）。

为什么单列一个模块：
基础项目没有资产层，产物直接落在任务目录里、靠文件名区分。
长篇生产必须能回答两个问题——「这个产物是怎么来的」和「能不能复用」。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


def sha256_file(path: str | Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(obj: Any) -> str:
    """稳定序列化：字典键排序，保证同语义输入产生同哈希。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def cache_key(
    *,
    model_key: str,
    model_version: str,
    prompt: str,
    params: dict[str, Any],
    input_hashes: Iterable[str] = (),
    reference_versions: Iterable[str] = (),
    aspect_ratio: str | None = None,
) -> str:
    """生成缓存键。

    ★ 规范 §10.3 要求：输入内容或**模型版本**变化后，不应错误复用旧结果。
      少任何一个维度都会导致「改了参数还命中旧缓存」的静默错误，
      对漫剧是灾难（角色外观漂移、镜头风格断裂）。
    """
    payload = {
        "model_key": model_key,
        "model_version": model_version,
        "prompt": prompt,
        "params": params,
        "inputs": sorted(input_hashes),
        "refs": sorted(reference_versions),
        "aspect_ratio": aspect_ratio,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


@dataclass(slots=True)
class AssetRecord:
    project_id: str
    asset_type: str  # image | video | audio | subtitle
    storage_path: str
    sha256: str
    mime_type: str | None = None
    file_size_bytes: int | None = None
    duration_seconds: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    provider: str | None = None
    provider_task_id: str | None = None
    model_version: str | None = None
    cache_key: str | None = None
    #: 许可元数据（规范 §18 第 8 条：必须留存来源与许可）
    license_metadata: dict[str, Any] = field(default_factory=dict)
    quality: str = "unverified"
    asset_id: int | None = None


class AssetManager:
    """资产台账。同一 cache_key 命中即复用，不重复付费生成。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def find_by_cache_key(self, project_id: str, key: str) -> AssetRecord | None:
        row = self.conn.execute(
            """
            SELECT id, project_id, asset_type, storage_path, sha256, mime_type,
                   file_size_bytes, duration_seconds, width, height, fps, provider,
                   provider_task_id, model_version, cache_key, license_metadata_json,
                   quality
            FROM assets WHERE project_id=? AND cache_key=? AND quality<>'rejected'
            ORDER BY id DESC LIMIT 1
            """,
            (project_id, key),
        ).fetchone()
        if not row:
            return None
        return AssetRecord(
            asset_id=row[0],
            project_id=row[1],
            asset_type=row[2],
            storage_path=row[3],
            sha256=row[4],
            mime_type=row[5],
            file_size_bytes=row[6],
            duration_seconds=row[7],
            width=row[8],
            height=row[9],
            fps=row[10],
            provider=row[11],
            provider_task_id=row[12],
            model_version=row[13],
            cache_key=row[14],
            license_metadata=json.loads(row[15]) if row[15] else {},
            quality=row[16],
        )

    def register(self, rec: AssetRecord) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO assets
              (project_id, asset_type, storage_path, sha256, mime_type,
               file_size_bytes, duration_seconds, width, height, fps, provider,
               provider_task_id, model_version, cache_key, license_metadata_json,
               quality, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, datetime('now'), datetime('now'))
            """,
            (
                rec.project_id,
                rec.asset_type,
                rec.storage_path,
                rec.sha256,
                rec.mime_type,
                rec.file_size_bytes,
                rec.duration_seconds,
                rec.width,
                rec.height,
                rec.fps,
                rec.provider,
                rec.provider_task_id,
                rec.model_version,
                rec.cache_key,
                json.dumps(rec.license_metadata, ensure_ascii=False),
                rec.quality,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def set_quality(self, asset_id: int, quality: str) -> None:
        """质量状态与任务状态分离（规范 §7.1）。"""
        self.conn.execute(
            "UPDATE assets SET quality=?, updated_at=datetime('now') WHERE id=?",
            (quality, asset_id),
        )
        self.conn.commit()

    def verify_integrity(self, rec: AssetRecord) -> bool:
        """落盘复核：文件还在、且内容哈希未变。

        规范 §8.4 要求不得仅凭外部服务返回 success 就认定资产合格。
        """
        p = Path(rec.storage_path)
        if not p.exists():
            return False
        return sha256_file(p) == rec.sha256
