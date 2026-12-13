"""单卡串行任务队列 —— 所有 GPU 任务排一条队，一次只跑一个。

## 为什么必须是串行

本机 8GB 显存，实际的显存需求是：

    Qwen-Image 出图      ~6 GB（含 text encoder）
    MiniMax H3 视频      ~7 GB
    YuE2 BGM（int8）      ~4 GB
    IndexTTS 配音        ~3.8 GB
    Qwen3-TTS 音色设计   ~4.2 GB

任意两个相加都超过 8GB。并行不会更快，只会互相换出、变慢，最后 CUDA error。
实测过两次：Qwen3-TTS 与 IndexTTS 同驻直接崩，ComfyUI 与 Studio 同跑会把
单条 BGM 从 18 秒拖到 2 分钟。

所以这一层不做「并行调度」，只做三件事：

1. **串行**：单 worker 线程，FIFO，任意时刻只有一个任务在 GPU 上
2. **让位**：任务开始前把另一套模型的显存要回来（ComfyUI `/free`）
3. **可观测 + 有界**：每个任务有超时、有状态、有历史；卡死不影响后续

## 为什么不做优先级抢占

优先级会带来饥饿：低优先级任务可能永远排不上。而本项目的任务规模是
「几分钟到几十分钟」的量级，FIFO 的等待成本可以接受，可预测性更重要。

需要插队时用 `submit(..., front=True)` —— 显式插队，语义清楚，
不会出现「排了半天突然被一串高优先级任务饿死」。

## 与 InstanceRegistry 的关系

`InstanceRegistry` 管的是**多台机器之间的选择**（哪台闲、谁熔断了）；
本队列管的是**同一块卡上的先后**。两者叠加：队列决定「什么时候跑」，
registry 决定「在哪台跑」。
"""

from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable


class TaskKind(str, Enum):
    """任务类型。决定执行前需要让哪套模型让位。"""

    IMAGE = "image"
    VIDEO = "video"
    MUSIC = "music"
    TTS = "tts"
    VOICE_DESIGN = "voice_design"
    CUSTOM = "custom"

    @property
    def needs_comfyui(self) -> bool:
        return self in (TaskKind.IMAGE, TaskKind.VIDEO, TaskKind.MUSIC)

    @property
    def needs_local_tts(self) -> bool:
        return self in (TaskKind.TTS, TaskKind.VOICE_DESIGN)


class TaskState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class Task:
    id: str
    kind: TaskKind
    label: str
    fn: Callable[[], Any]
    timeout_seconds: float = 1800.0
    priority: int = 0
    state: TaskState = TaskState.QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result: Any = None
    error: str | None = None
    #: 任务开始前实际执行的显存让位动作，排障时能看出是哪一步拖慢的
    prep: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at or time.time()
        return round(end - self.started_at, 2)

    def to_dict(self, *, include_result: bool = False) -> dict[str, Any]:
        data = {
            "id": self.id,
            "kind": self.kind.value,
            "label": self.label,
            "state": self.state.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration": self.duration,
            "error": self.error,
            "prep": self.prep,
        }
        if include_result:
            data["result"] = self.result
        return data


class SerialGpuQueue:
    """单 worker 串行队列。线程安全。

    Args:
        prepare: 可选钩子，`prepare(task) -> dict`，在任务执行前调用，
            用来切换显存占用方。抛异常视为该任务失败，队列继续。
        history_size: 保留多少条已完成任务
        idle_wait: worker 空转时的等待间隔（秒）。轮询而非条件变量，
            是为了让 shutdown 与 cancel 不必依赖唤醒时序。
    """

    def __init__(
        self,
        *,
        prepare: Callable[[Task], dict[str, Any]] | None = None,
        history_size: int = 200,
        idle_wait: float = 0.4,
    ) -> None:
        self._pending: deque[Task] = deque()
        self._running: Task | None = None
        self._history: deque[Task] = deque(maxlen=history_size)
        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)
        self._seq = itertools.count(1)
        self._prepare = prepare
        self._idle_wait = idle_wait
        self._stopping = False
        self._worker: threading.Thread | None = None
        self._cancelled: set[str] = set()
        #: 上一次执行过 prepare 的任务类型。连续同类任务不必重复切换显存 ——
        #: 41 句配音会触发 41 次 `/free`，而显存状态只在**类型变化**时才需要动。
        self._last_prepared: TaskKind | None = None

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._stopping = False
            self._worker = threading.Thread(
                target=self._run_loop, name="gpu-serial-worker", daemon=True
            )
            self._worker.start()

    def shutdown(self, *, wait: bool = True, timeout: float = 30.0) -> None:
        """停止接收新任务。`wait=True` 会把队列排空再退出。"""
        with self._lock:
            self._stopping = True
            self._idle.notify_all()
        if wait and self._worker and self._worker.is_alive():
            self._worker.join(timeout=timeout)

    # ------------------------------------------------------------------ 提交

    def submit(
        self,
        fn: Callable[[], Any],
        *,
        kind: TaskKind | str = TaskKind.CUSTOM,
        label: str = "",
        timeout_seconds: float = 1800.0,
        front: bool = False,
    ) -> Task:
        """入队并立即返回 Task（不阻塞）。"""
        task = Task(
            id=f"t{next(self._seq):05d}",
            kind=TaskKind(kind) if not isinstance(kind, TaskKind) else kind,
            label=label or getattr(fn, "__name__", "task"),
            fn=fn,
            timeout_seconds=timeout_seconds,
        )
        with self._lock:
            if self._stopping:
                raise RuntimeError("队列已停止接收任务")
            if front:
                self._pending.appendleft(task)
            else:
                self._pending.append(task)
            self._idle.notify_all()
        return task

    def run(
        self,
        fn: Callable[[], Any],
        *,
        kind: TaskKind | str = TaskKind.CUSTOM,
        label: str = "",
        timeout_seconds: float = 1800.0,
        front: bool = False,
    ) -> Any:
        """入队并阻塞到结束。异常原样抛给调用方。"""
        task = self.submit(
            fn, kind=kind, label=label, timeout_seconds=timeout_seconds, front=front
        )
        return self.wait(task.id)

    def wait(self, task_id: str, *, timeout: float | None = None) -> Any:
        deadline = time.time() + timeout if timeout else None
        while True:
            with self._lock:
                task = self._find(task_id)
            if task is None:
                raise KeyError(f"任务不存在: {task_id}")
            if task.state is TaskState.DONE:
                return task.result
            if task.state is TaskState.FAILED:
                raise RuntimeError(task.error or "任务失败")
            if task.state is TaskState.TIMEOUT:
                raise TimeoutError(task.error or "任务超时")
            if task.state is TaskState.CANCELLED:
                raise RuntimeError("任务已取消")
            if deadline and time.time() > deadline:
                raise TimeoutError(f"等待任务 {task_id} 超时")
            time.sleep(0.2)

    def cancel(self, task_id: str) -> bool:
        """只对**排队中**的任务有效。已在跑的任务无法安全中断（会在下一个
        检查点被忽略），这是刻意的：强杀 GPU 任务会留下半截显存。"""
        with self._lock:
            for task in list(self._pending):
                if task.id == task_id:
                    self._pending.remove(task)
                    task.state = TaskState.CANCELLED
                    task.finished_at = time.time()
                    self._history.append(task)
                    self._cancelled.add(task_id)
                    return True
        return False

    # ------------------------------------------------------------------ 观测

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "pending": len(self._pending),
                "pending_labels": [t.label for t in list(self._pending)[:10]],
                "running": self._running.to_dict() if self._running else None,
                "history": [t.to_dict() for t in list(self._history)[-20:]],
                "worker_alive": bool(self._worker and self._worker.is_alive()),
                "last_prepared_kind": self._last_prepared.value if self._last_prepared else None,
                "stopping": self._stopping,
            }

    def _find(self, task_id: str) -> Task | None:
        if self._running and self._running.id == task_id:
            return self._running
        for task in self._pending:
            if task.id == task_id:
                return task
        for task in self._history:
            if task.id == task_id:
                return task
        return None

    # ------------------------------------------------------------------ worker

    def _run_loop(self) -> None:
        while True:
            with self._lock:
                if self._stopping and not self._pending:
                    return
                if not self._pending:
                    self._idle.wait(timeout=self._idle_wait)
                    continue
                task = self._pending.popleft()
                self._running = task
                task.state = TaskState.RUNNING
                task.started_at = time.time()

            self._execute(task)

    def _execute(self, task: Task) -> None:
        try:
            if self._prepare is not None and task.kind is not self._last_prepared:
                task.prep = self._prepare(task) or {}
                self._last_prepared = task.kind
            elif self._prepare is not None:
                task.prep = {"skipped": f"与上一个任务同类型（{task.kind.value}），无需切换"}
            task.result = task.fn()

            # ★ 超时只能「事后判定」，不能强杀：Python 线程无法安全中断一个
            #   正卡在 socket 读的任务，硬杀会留下半截显存或半截文件。
            #   真正的执行超时由 fn 内部的 HTTP timeout 保证（comfy provider 的
            #   wait() 就带 timeout_seconds）。这里只负责如实标记，
            #   让上层知道「这条虽然出了结果但已经超预算」。
            elapsed = (task.finished_at or time.time()) - (task.started_at or time.time())
            if task.timeout_seconds and elapsed > task.timeout_seconds:
                task.state = TaskState.TIMEOUT
                task.error = f"执行耗时 {elapsed:.0f}s 超过预算 {task.timeout_seconds:.0f}s"
            else:
                task.state = TaskState.DONE
        except Exception as exc:  # noqa: BLE001 - 单个任务失败不能打断队列
            task.state = TaskState.FAILED
            task.error = f"{type(exc).__name__}: {exc}"
        finally:
            task.finished_at = time.time()
            with self._lock:
                self._running = None
                self._history.append(task)
                self._cancelled.discard(task.id)


# --------------------------------------------------------------------- 全局单例


_QUEUE: SerialGpuQueue | None = None
_QUEUE_LOCK = threading.Lock()


def default_prepare(task: Task) -> dict[str, Any]:
    """默认的显存让位：跑本地 TTS 前把 ComfyUI 的模型卸掉。

    ComfyUI 的 `/free` 是官方接口，`unload_models` 释放模型、`free_memory`
    清缓存。不调它的后果是：TTS 明明只需要 3.8GB，却和 ComfyUI 常驻的
    6GB 抢同一块卡，表现为莫名其妙的 OOM。

    ComfyUI 侧任务不需要处理 —— 它自己会按需加载/卸载。
    """
    from autodrama.core.instances import InstanceRegistry

    info: dict[str, Any] = {"kind": task.kind.value}
    if not task.kind.needs_local_tts:
        return info

    try:
        registry = InstanceRegistry()
        instance = registry.list()[0] if registry.list() else None
    except Exception as exc:  # noqa: BLE001 - 没配置实例不该拦住 TTS
        info["comfy"] = f"跳过（{type(exc).__name__}）"
        return info

    if instance is None:
        info["comfy"] = "无实例"
        return info

    import json
    import urllib.error
    import urllib.request

    url = instance.endpoint.rstrip("/") + "/free"
    body = json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        info["comfy"] = f"已释放显存 {round(time.time() - started, 2)}s"
    except urllib.error.URLError as exc:
        info["comfy"] = f"释放失败: {exc.reason}"
    return info


def gpu_queue() -> SerialGpuQueue:
    """进程内单例。所有 GPU 任务都应从这里派发。"""
    global _QUEUE
    with _QUEUE_LOCK:
        if _QUEUE is None:
            _QUEUE = SerialGpuQueue(prepare=default_prepare)
            _QUEUE.start()
        return _QUEUE
