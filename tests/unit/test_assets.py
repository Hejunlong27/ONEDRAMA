"""资产与缓存键单测（规范 §16.1：资产哈希和缓存键）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autodrama.core.db import connect_memory
from autodrama.services.assets import (
    AssetManager,
    AssetRecord,
    cache_key,
    sha256_bytes,
    sha256_file,
)


def test_cache_key_is_stable_regardless_of_dict_order():
    a = cache_key(
        model_key="ltx-2.3",
        model_version="v1",
        prompt="walk forward",
        params={"resolution": "720p", "duration": 5},
    )
    b = cache_key(
        model_key="ltx-2.3",
        model_version="v1",
        prompt="walk forward",
        params={"duration": 5, "resolution": "720p"},
    )
    assert a == b, "参数字典键序不应影响缓存键"


@pytest.mark.parametrize(
    "field,value",
    [
        ("model_key", "ltx-2.4"),
        ("model_version", "v2"),
        ("prompt", "walk backward"),
        ("aspect_ratio", "9:16"),
    ],
)
def test_cache_key_changes_when_any_dimension_changes(field, value):
    base = dict(
        model_key="ltx-2.3",
        model_version="v1",
        prompt="walk forward",
        params={"duration": 5},
        aspect_ratio="16:9",
    )
    k1 = cache_key(**base)  # type: ignore[arg-type]
    k2 = cache_key(**{**base, field: value})  # type: ignore[arg-type]
    assert k1 != k2, f"变更 {field} 后必须产生新缓存键，否则会错误复用旧产物"


def test_cache_key_changes_when_input_hash_changes():
    k1 = cache_key(
        model_key="m", model_version="v", prompt="p", params={}, input_hashes=["aaa"]
    )
    k2 = cache_key(
        model_key="m", model_version="v", prompt="p", params={}, input_hashes=["bbb"]
    )
    assert k1 != k2


def test_cache_key_changes_when_reference_version_changes():
    k1 = cache_key(
        model_key="m",
        model_version="v",
        prompt="p",
        params={},
        reference_versions=["char_v1"],
    )
    k2 = cache_key(
        model_key="m",
        model_version="v",
        prompt="p",
        params={},
        reference_versions=["char_v2"],
    )
    assert k1 != k2, "角色设定升版后必须重新生成，否则会角色漂移"


def test_sha256_file_matches_sha256_bytes(tmp_path: Path):
    p = tmp_path / "sample.bin"
    payload = b"autodrama" * 1000
    p.write_bytes(payload)

    assert sha256_file(p) == sha256_bytes(payload)


def test_asset_cache_hit_and_reuse(tmp_path: Path):
    conn = connect_memory()
    mgr = AssetManager(conn)

    f = tmp_path / "shot.png"
    f.write_bytes(b"fake-image")
    key = cache_key(
        model_key="qwen-image-2.1", model_version="v1", prompt="a city", params={}
    )
    rec = AssetRecord(
        project_id="p1",
        asset_type="image",
        storage_path=str(f),
        sha256=sha256_file(f),
        cache_key=key,
        provider="runninghub",
        quality="accepted",
        license_metadata={"model": "qwen-image-2.1", "license": "apache-2.0"},
    )
    mgr.register(rec)

    hit = mgr.find_by_cache_key("p1", key)
    assert hit is not None
    assert hit.storage_path == str(f)
    assert hit.license_metadata["license"] == "apache-2.0"

    # 不同项目不串用
    assert mgr.find_by_cache_key("p2", key) is None


def test_rejected_asset_is_not_reused(tmp_path: Path):
    conn = connect_memory()
    mgr = AssetManager(conn)
    f = tmp_path / "bad.png"
    f.write_bytes(b"bad")
    key = "k"

    aid = mgr.register(
        AssetRecord(
            project_id="p",
            asset_type="image",
            storage_path=str(f),
            sha256=sha256_file(f),
            cache_key=key,
            quality="accepted",
        )
    )
    mgr.set_quality(aid, "rejected")
    assert mgr.find_by_cache_key("p", key) is None


def test_verify_integrity_detects_tampering(tmp_path: Path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"original")
    rec = AssetRecord(
        project_id="p",
        asset_type="image",
        storage_path=str(f),
        sha256=sha256_file(f),
    )
    assert AssetManager(connect_memory()).verify_integrity(rec) is True

    f.write_bytes(b"tampered")
    assert AssetManager(connect_memory()).verify_integrity(rec) is False


def test_verify_integrity_detects_missing_file(tmp_path: Path):
    rec = AssetRecord(
        project_id="p",
        asset_type="image",
        storage_path=str(tmp_path / "gone.bin"),
        sha256="deadbeef",
    )
    assert AssetManager(connect_memory()).verify_integrity(rec) is False
