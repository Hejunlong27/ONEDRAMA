"""分区解析：三级优先级、绝对/相对路径、ASCII 约束、slug 安全。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from autodrama.core.zones import ZoneConfig, ZoneError, load_zones


def _write_cfg(tmp_path: Path, body: str) -> Path:
    """按真实布局放：<root>/config/zones.toml —— 相对路径的锚点是 config 的父目录。"""
    folder = tmp_path / "config"
    folder.mkdir(parents=True, exist_ok=True)
    cfg = folder / "zones.toml"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def test_env_overrides_config_file(tmp_path: Path) -> None:
    cfg = _write_cfg(
        tmp_path,
        """
[model]
root = "./models_from_file"
[work]
root = "./work_from_file"
[models.demo]
path = "demo"
""",
    )
    zone = load_zones(config_path=cfg, env={"ONEDRAMA_MODELS": str(tmp_path / "env_models")})
    assert zone.model_root == (tmp_path / "env_models").resolve()
    # 未覆盖的那个仍走文件
    assert zone.work_root == (tmp_path / "work_from_file").resolve()
    assert any("环境变量" in line for line in zone.trace)


def test_relative_model_path_resolves_under_root(tmp_path: Path) -> None:
    model_root = tmp_path / "models"
    (model_root / "qwen").mkdir(parents=True)
    cfg = _write_cfg(
        tmp_path,
        f"""
[model]
root = "{model_root.as_posix()}"
[work]
root = "{(tmp_path / 'work').as_posix()}"
[models.qwen]
path = "qwen"
""",
    )
    zone = load_zones(config_path=cfg, env={})
    assert zone.model_dir("qwen") == (model_root / "qwen").resolve()


def test_absolute_model_path_is_used_as_is(tmp_path: Path) -> None:
    """权重已经在别处（整合包 / ComfyUI 实例）时，不该逼用户搬目录。"""
    elsewhere = tmp_path / "elsewhere" / "weights"
    elsewhere.mkdir(parents=True)
    cfg = _write_cfg(
        tmp_path,
        f"""
[model]
root = "{(tmp_path / 'models').as_posix()}"
[work]
root = "{(tmp_path / 'work').as_posix()}"
[models.ext]
path = "{elsewhere.as_posix()}"
""",
    )
    zone = load_zones(config_path=cfg, env={})
    assert zone.model_dir("ext") == elsewhere.resolve()


def test_missing_model_raises_with_fix_hint(tmp_path: Path) -> None:
    cfg = _write_cfg(
        tmp_path,
        f"""
[model]
root = "{(tmp_path / 'models').as_posix()}"
[work]
root = "{(tmp_path / 'work').as_posix()}"
[models.gone]
path = "not-there"
""",
    )
    zone = load_zones(config_path=cfg, env={})
    with pytest.raises(ZoneError) as exc:
        zone.model_dir("gone")
    assert "ONEDRAMA_MODELS" in str(exc.value)


def test_ascii_required_path_rejects_chinese_dir(tmp_path: Path) -> None:
    """kaldifst 在中文路径下会静默炸，必须在这里拦住。"""
    chinese = tmp_path / "整合包" / "tts"
    chinese.mkdir(parents=True)
    cfg = _write_cfg(
        tmp_path,
        f"""
[model]
root = "{(tmp_path / 'models').as_posix()}"
[work]
root = "{(tmp_path / 'work').as_posix()}"
[models.tts]
path = "{chinese.as_posix()}"
ascii_path_required = true
""",
    )
    zone = load_zones(config_path=cfg, env={})
    with pytest.raises(ZoneError) as exc:
        zone.model_dir("tts")
    assert "kaldifst" in str(exc.value)


def test_unknown_model_key_lists_known_ones(tmp_path: Path) -> None:
    cfg = _write_cfg(
        tmp_path,
        f"""
[model]
root = "{(tmp_path / 'models').as_posix()}"
[work]
root = "{(tmp_path / 'work').as_posix()}"
[models.alpha]
path = "alpha"
""",
    )
    zone = load_zones(config_path=cfg, env={})
    with pytest.raises(ZoneError) as exc:
        zone.model_dir("beta")
    assert "alpha" in str(exc.value)


def test_project_dir_rejects_path_traversal(tmp_path: Path) -> None:
    zone = ZoneConfig(model_root=tmp_path / "models", work_root=tmp_path / "work")
    safe = zone.project_dir("my-drama_01")
    assert safe.parent == (tmp_path / "work" / "projects").resolve()
    with pytest.raises(ZoneError):
        zone.project_dir("../../etc")


def test_ensure_project_creates_skeleton(tmp_path: Path) -> None:
    zone = ZoneConfig(model_root=tmp_path / "models", work_root=tmp_path / "work")
    base = zone.ensure_project("demo")
    for sub in ("source", "story", "script", "shots", "images", "videos", "audio", "render"):
        assert (base / sub).is_dir()


def test_missing_config_file_falls_back_to_defaults(tmp_path: Path) -> None:
    zone = load_zones(config_path=tmp_path / "nope.toml", env={})
    assert zone.model_root.name == "models"
    assert any("配置文件不存在" in line for line in zone.trace)


def test_onedrama_home_env_relocates_project_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """打包成 exe 后靠这个环境变量把根目录指到 exe 旁边。

    注意：只测纯函数，**不 reload 模块** —— reload 会让其他测试文件里
    已经 import 的旧对象与新模块并存，导致 fixture 相互污染。
    """
    from autodrama.core.zones import _resolve_project_root

    monkeypatch.setenv("ONEDRAMA_HOME", str(tmp_path))
    assert _resolve_project_root() == tmp_path.resolve()
    monkeypatch.delenv("ONEDRAMA_HOME")
    assert _resolve_project_root().name == "ONEDRAMA"
