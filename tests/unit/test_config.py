"""配置系统单测（规范 §16.1 相关；§15 密钥纪律）。"""

from __future__ import annotations

from autodrama.core.config import (
    MODEL_CATALOG,
    Capability,
    ComputeBackend,
    Settings,
)


def test_default_bindings_match_boss_decision():
    """三个能力位的默认绑定必须与已定案的选型一致。"""
    s = Settings()

    assert s.tts.key == "indextts-2.5"
    assert s.tts.backend is ComputeBackend.LOCAL_GPU, "TTS 走开源本地推理以控制成本"
    assert s.tts.is_local() is True

    # 图像默认改为即梦 4.0（会员权益下 0 积分，实测 12.2s/张）
    assert s.image.key == "dreamina-4.0"
    assert s.image.backend is ComputeBackend.LOCAL_CLI
    # 本地 ComfyUI 保留为备选通道
    assert s.comfyui_image.key == "qwen-image-2.1"
    assert s.comfyui_image.backend is ComputeBackend.LOCAL_GPU

    assert s.video.key == "ltx-2.3"
    assert s.video.backend is ComputeBackend.RUNNINGHUB_WORKFLOW


def test_binding_for_all_capabilities():
    s = Settings()
    assert s.binding_for(Capability.TTS).key == "indextts-2.5"
    assert s.binding_for(Capability.IMAGE).key == "dreamina-4.0"
    assert s.binding_for(Capability.VIDEO).key == "ltx-2.3"


def test_migrate_backend_is_config_only():
    """★ 迁移只改配置，业务代码零改动。"""
    s = Settings()
    # 视频还在 RunningHub 云端工作流上
    assert s.image.is_cloud_workflow() is False
    assert s.video.is_cloud_workflow() is True

    migrated = s.migrate_backend(Capability.VIDEO, ComputeBackend.LOCAL_GPU)

    assert migrated.video.backend is ComputeBackend.LOCAL_GPU
    assert migrated.video.is_local() is True
    assert migrated.video.key == "ltx-2.3", "迁移不应改变模型选型"
    # 原对象不被就地修改
    assert s.video.backend is ComputeBackend.RUNNINGHUB_WORKFLOW


def test_migrate_backend_accepts_plain_string():
    s = Settings()
    migrated = s.migrate_backend(Capability.TTS, "local_cpu")
    assert migrated.tts.backend is ComputeBackend.LOCAL_CPU


def test_secrets_are_masked_in_repr():
    s = Settings(runninghub_api_key="rh-super-secret-123")
    text = repr(s)
    assert "rh-super-secret-123" not in text
    assert "**********" in text or "SecretStr" in text

    assert s.secrets().runninghub_api_key is not None
    assert s.secrets().runninghub_api_key.get_secret_value() == "rh-super-secret-123"


def test_license_metadata_is_captured_for_review():
    """规范 §18 第 8 条：必须留存来源与许可。"""
    s = Settings()
    assert s.tts.license_name == "bilibili-model-license"
    note = s.tts.license_note
    assert "1亿" in note or "书面授权" in note, "必须记录许可门槛"
    assert s.image.license_name == "commercial-service"
    assert s.comfyui_image.license_name == "apache-2.0"
    # 未核实的许可必须显式标注，不能留空糊过去
    assert s.video.license_name == "TO_VERIFY"


def test_model_catalog_declares_vram_for_capacity_planning():
    assert MODEL_CATALOG["indextts-2.5"]["min_vram_gb"] == 6.0
    assert MODEL_CATALOG["qwen-image-2.1"]["params_b"] == 7
    assert MODEL_CATALOG["indextts-2.5"]["open_source"] is True


def test_budget_defaults_are_config_not_hardcoded():
    b = Settings().budget
    assert b.project_budget_limit > 0
    assert b.halt_on_budget_exhausted is True
    assert len(b.backoff_seconds) >= 3
