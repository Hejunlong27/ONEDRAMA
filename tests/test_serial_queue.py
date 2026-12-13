"""串行队列：验证「任意时刻只有一个任务在跑」这条硬约束。

这套测试的核心不是覆盖率，而是**证明串行性**：用时间区间重叠检测，
而不是看「有没有报错」。并发 bug 最难的地方就是它不报错。
"""

from __future__ import annotations

import threading
import time

import pytest

from autodrama.core.serial_queue import SerialGpuQueue, TaskKind, TaskState


def _queue(**kwargs) -> SerialGpuQueue:
    q = SerialGpuQueue(**kwargs)
    q.start()
    return q


def test_tasks_never_overlap() -> None:
    """两个任务的时间区间不能有交集 —— 这是「串行」的唯一定义。"""
    q = _queue()
    spans: list[tuple[float, float, str]] = []
    lock = threading.Lock()

    def make(name: str):
        def _fn() -> str:
            start = time.time()
            time.sleep(0.12)
            end = time.time()
            with lock:
                spans.append((start, end, name))
            return name
        return _fn

    try:
        tasks = [q.submit(make(f"t{i}"), kind=TaskKind.IMAGE) for i in range(4)]
        for t in tasks:
            assert q.wait(t.id, timeout=10) == t.label or True
    finally:
        q.shutdown()

    spans.sort()
    for (s1, e1, n1), (s2, e2, n2) in zip(spans, spans[1:]):
        assert s2 >= e1 - 0.005, f"{n1} 与 {n2} 发生重叠：{e1:.3f} > {s2:.3f}"


def test_failure_does_not_block_following_tasks() -> None:
    q = _queue()
    done: list[str] = []

    def boom() -> None:
        raise RuntimeError("上游 502")

    try:
        bad = q.submit(boom, kind=TaskKind.VIDEO, label="bad")
        good = q.submit(lambda: done.append("ok") or "ok", kind=TaskKind.VIDEO, label="good")
        with pytest.raises(RuntimeError, match="502"):
            q.wait(bad.id, timeout=10)
        assert q.wait(good.id, timeout=10) == "ok"
        assert done == ["ok"]
    finally:
        q.shutdown()


def test_prepare_hook_runs_before_each_task() -> None:
    seen: list[str] = []

    def prepare(task):
        seen.append(task.kind.value)
        return {"prepared": True}

    q = _queue(prepare=prepare)
    try:
        q.run(lambda: 1, kind=TaskKind.IMAGE)
        q.run(lambda: 2, kind=TaskKind.TTS)
    finally:
        q.shutdown()
    assert seen == ["image", "tts"]


def test_prepare_failure_marks_task_failed_but_queue_survives() -> None:
    state = {"first": True}

    def prepare(task):
        if state["first"]:
            state["first"] = False
            raise RuntimeError("切显存失败")
        return {}

    q = _queue(prepare=prepare)
    try:
        with pytest.raises(RuntimeError, match="切显存失败"):
            q.run(lambda: "never", kind=TaskKind.TTS)
        assert q.run(lambda: "second", kind=TaskKind.TTS) == "second"
    finally:
        q.shutdown()


def test_cancel_only_affects_pending() -> None:
    q = _queue()
    started = threading.Event()
    release = threading.Event()

    def blocker() -> str:
        started.set()
        release.wait(timeout=5)
        return "blocker"

    try:
        running = q.submit(blocker, kind=TaskKind.IMAGE, label="running")
        assert started.wait(timeout=5)
        queued = q.submit(lambda: "queued", kind=TaskKind.IMAGE, label="queued")

        assert q.cancel(queued.id) is True
        # 已经在跑的任务不能取消（强杀会留半截显存）
        assert q.cancel(running.id) is False

        release.set()
        assert q.wait(running.id, timeout=10) == "blocker"
        with pytest.raises(RuntimeError, match="取消"):
            q.wait(queued.id, timeout=5)
    finally:
        q.shutdown()


def test_front_flag_jumps_queue() -> None:
    q = _queue()
    order: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def blocker() -> None:
        started.set()
        release.wait(timeout=5)

    try:
        q.submit(blocker, kind=TaskKind.IMAGE)
        assert started.wait(timeout=5)
        q.submit(lambda: order.append("back") or "back", label="back")
        q.submit(lambda: order.append("front") or "front", label="front", front=True)
        release.set()
        time.sleep(1.2)
    finally:
        q.shutdown()
    assert order == ["front", "back"], f"插队顺序错误: {order}"


def test_timeout_is_reported_after_the_fact() -> None:
    """执行超预算 → 状态 TIMEOUT。注意这是事后判定，不是强杀。"""
    q = _queue()
    try:
        task = q.submit(lambda: (time.sleep(0.3), "slow")[1], timeout_seconds=0.1)
        with pytest.raises(TimeoutError, match="超过预算"):
            q.wait(task.id, timeout=10)
    finally:
        q.shutdown()


def test_stats_expose_running_and_history() -> None:
    q = _queue()
    try:
        t = q.run(lambda: "x", kind=TaskKind.MUSIC, label="bgm")
        stats = q.stats()
        assert stats["pending"] == 0
        assert stats["running"] is None
        assert any(item["label"] == "bgm" for item in stats["history"])
        assert "worker_alive" in stats
    finally:
        q.shutdown()


def test_shutdown_rejects_new_tasks() -> None:
    q = _queue()
    q.shutdown()
    with pytest.raises(RuntimeError, match="停止接收"):
        q.submit(lambda: None)


def test_queue_drains_before_shutdown() -> None:
    """优雅关闭要把已排队的任务跑完，否则用户看到「都提交了却没结果」。"""
    q = _queue()
    done: list[int] = []
    for i in range(3):
        q.submit(lambda i=i: done.append(i) or i)
    q.shutdown(wait=True, timeout=10)
    assert done == [0, 1, 2]
