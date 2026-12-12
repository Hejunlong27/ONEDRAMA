"""多镜像调度：候选排序、并发上限、熔断、失败转移、配置校验。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from autodrama.core.instances import (
    ComfyInstance,
    InstanceError,
    InstanceRegistry,
    NoInstanceAvailable,
)


def _registry(tmp_path: Path, instances: list[ComfyInstance]) -> InstanceRegistry:
    reg = InstanceRegistry(tmp_path / "machines.yaml", health_ttl_seconds=0)
    for inst in instances:
        reg.add(inst)
    return reg


def _fake_health(reg: InstanceRegistry, instance_id: str, *, status: str = "online", queue: int = 0) -> None:
    """跳过真实 HTTP：直接写缓存，模拟探活结果。"""
    inst = reg.get(instance_id)
    inst.health = {
        "instance_id": instance_id,
        "status": status,
        "queue_running": queue,
        "queue_pending": 0,
        "cached_at": time.time() + 3600,  # 永不过期，避免触发真实探测
    }


def test_candidates_filter_by_capability(tmp_path: Path) -> None:
    reg = _registry(
        tmp_path,
        [
            ComfyInstance(id="a", name="A", endpoint="http://127.0.0.1:1", capabilities=["image"]),
            ComfyInstance(id="b", name="B", endpoint="http://127.0.0.1:2", capabilities=["video"]),
        ],
    )
    _fake_health(reg, "a")
    _fake_health(reg, "b")
    assert [i.id for i in reg.candidates("image")] == ["a"]
    assert [i.id for i in reg.candidates("video")] == ["b"]
    assert reg.candidates("tts") == []


def test_candidates_order_by_queue_depth_then_priority(tmp_path: Path) -> None:
    reg = _registry(
        tmp_path,
        [
            ComfyInstance(id="busy", name="busy", endpoint="http://x", capabilities=["image"], priority=99),
            ComfyInstance(id="idle", name="idle", endpoint="http://x", capabilities=["image"], priority=0),
            ComfyInstance(id="mid", name="mid", endpoint="http://x", capabilities=["image"], priority=50),
        ],
    )
    _fake_health(reg, "busy", queue=5)
    _fake_health(reg, "idle", queue=0)
    _fake_health(reg, "mid", queue=0)
    # 队列短的优先；队列相同再看 priority（大者在前）
    assert [i.id for i in reg.candidates("image")] == ["mid", "idle", "busy"]


def test_disabled_instance_is_never_picked(tmp_path: Path) -> None:
    reg = _registry(
        tmp_path,
        [ComfyInstance(id="off", name="off", endpoint="http://x", capabilities=["image"], enabled=False)],
    )
    _fake_health(reg, "off")
    with pytest.raises(NoInstanceAvailable):
        reg.pick("image")


def test_max_concurrent_is_respected(tmp_path: Path) -> None:
    reg = _registry(
        tmp_path,
        [ComfyInstance(id="one", name="one", endpoint="http://x", capabilities=["image"], max_concurrent=1)],
    )
    _fake_health(reg, "one")
    assert reg.candidates("image")
    reg._inflight["one"] = 1  # 模拟已占满
    assert reg.candidates("image") == []


def test_run_with_failover_moves_to_next_instance(tmp_path: Path) -> None:
    reg = _registry(
        tmp_path,
        [
            ComfyInstance(id="bad", name="bad", endpoint="http://x", capabilities=["image"], priority=10),
            ComfyInstance(id="good", name="good", endpoint="http://x", capabilities=["image"], priority=0),
        ],
    )
    _fake_health(reg, "bad")
    _fake_health(reg, "good")
    tried: list[str] = []

    def action(instance: ComfyInstance) -> str:
        tried.append(instance.id)
        if instance.id == "bad":
            raise RuntimeError("上游 502")
        return "ok"

    inst, result = reg.run_with_failover("image", action)
    assert tried == ["bad", "good"]
    assert inst.id == "good"
    assert result == "ok"


def test_breaker_opens_after_threshold_and_skips_instance(tmp_path: Path) -> None:
    reg = InstanceRegistry(
        tmp_path / "m.yaml", breaker_threshold=2, breaker_cooldown_seconds=999, health_ttl_seconds=0
    )
    reg.add(ComfyInstance(id="flaky", name="flaky", endpoint="http://x", capabilities=["image"]))
    _fake_health(reg, "flaky")

    def boom(_instance: ComfyInstance) -> None:
        raise RuntimeError("挂了")

    for _ in range(2):
        with pytest.raises(NoInstanceAvailable):
            reg.run_with_failover("image", boom)

    # 熔断已开：不再进入候选
    assert reg.candidates("image") == []
    with pytest.raises(NoInstanceAvailable) as exc:
        reg.pick("image")
    assert "熔断" in str(exc.value)


def test_all_failures_surface_every_error(tmp_path: Path) -> None:
    reg = _registry(
        tmp_path,
        [
            ComfyInstance(id="a", name="A", endpoint="http://x", capabilities=["image"]),
            ComfyInstance(id="b", name="B", endpoint="http://x", capabilities=["image"]),
        ],
    )
    _fake_health(reg, "a")
    _fake_health(reg, "b")

    def boom(instance: ComfyInstance) -> None:
        raise RuntimeError(f"{instance.name} 炸了")

    with pytest.raises(NoInstanceAvailable) as exc:
        reg.run_with_failover("image", boom)
    message = str(exc.value)
    assert "A 炸了" in message and "B 炸了" in message


def test_unknown_field_in_config_is_rejected(tmp_path: Path) -> None:
    """配置写错字段名要报错 —— 静默忽略会让人以为生效了。"""
    path = tmp_path / "machines.yaml"
    path.write_text(
        "version: 1\ninstances:\n  - name: x\n    endpoint: http://x\n    capabilites: [image]\n",
        encoding="utf-8",
    )
    with pytest.raises(InstanceError) as exc:
        InstanceRegistry(path)
    assert "capabilites" in str(exc.value)


def test_save_and_reload_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "machines.yaml"
    reg = InstanceRegistry(path)
    reg.add(
        ComfyInstance(
            id="round", name="往返", endpoint="http://127.0.0.1:8188",
            capabilities=["image", "video"], priority=7,
        )
    )
    again = InstanceRegistry(path)
    inst = again.get("round")
    assert inst.name == "往返"
    assert inst.capabilities == ["image", "video"]
    assert inst.priority == 7


def test_public_dict_hides_token_env(tmp_path: Path) -> None:
    inst = ComfyInstance(
        id="x", name="x", endpoint="http://x", token_env="MY_SECRET_TOKEN"
    )
    public = inst.to_public_dict()
    assert "token_env" not in public
    assert public["has_token"] is True
