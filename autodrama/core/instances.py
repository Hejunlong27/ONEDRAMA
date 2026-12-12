"""多镜像（多台 ComfyUI / 多块 GPU）注册与调度。

## 这个模块解决什么

一台机器一块 GPU，出图 50s/张、出视频更慢。一部解说漫 60~120 镜，
单机串行要一小时以上。真正能提速的不是把单张做快，而是**多台设备并行**：
本机 4060 跑图像，租的 4090D 跑视频，另一台跑配音质检。

参考 SoloDrama 的 ComfyHub 设计，但做了三处针对本项目的裁剪：

1. **不引入加密与远程命令启动** —— 那是给多人协作平台的。单人工作台里，
   实例就是「几个 URL + 一个 token」，配置文件明文即可（token 从环境变量读）。
2. **能力标签驱动** —— 每个实例声明自己能干什么（image / video / probe），
   调度按能力过滤，而不是假设「所有实例都一样」。
3. **打分包含队列深度** —— 只看优先级会把任务全压到第一台；实际应该把新任务
   给「队列最短」的那台，优先级只在队列长度接近时用来打破平局。

## 熔断

某台实例连续失败 `breaker_threshold` 次后进入冷却期（默认 120s），
期间不再被选中 —— 否则一个挂掉的 URL 会把整部片子拖成 N 次超时。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MACHINES_PATH = PROJECT_ROOT / "config" / "machines.yaml"


class InstanceError(RuntimeError):
    """实例不可用 / 调度失败。"""


class NoInstanceAvailable(InstanceError):
    """当前没有满足能力与健康要求的实例 —— 明确失败，不降级到假成功。"""


# --------------------------------------------------------------------- 数据模型


@dataclass(slots=True)
class ComfyInstance:
    """一台可提交 ComfyUI 任务的设备。"""

    id: str
    name: str
    endpoint: str
    #: 能承担的能力：image / video / tts / probe
    capabilities: list[str] = field(default_factory=lambda: ["image"])
    #: 该实例同时允许几个任务在跑（由 GPU 显存决定，不是拍的）
    max_concurrent: int = 1
    #: 数值越大越优先；仅在队列深度接近时用于打破平局
    priority: int = 0
    enabled: bool = True
    group: str = ""
    note: str = ""
    #: 鉴权：空 = 不鉴权。token 只从环境变量注入，不写进 yaml
    auth_mode: str = "none"  # none | bearer | header
    auth_header_name: str = "Authorization"
    token_env: str = ""
    timeout_seconds: int = 1800

    #: 运行时字段（不持久化）
    health: dict[str, Any] = field(default_factory=dict)

    def headers(self) -> dict[str, str]:
        import os

        out = {"Content-Type": "application/json", "Accept": "application/json"}
        token = os.environ.get(self.token_env, "") if self.token_env else ""
        if self.auth_mode == "bearer" and token:
            out["Authorization"] = f"Bearer {token}"
        elif self.auth_mode == "header" and token:
            out[self.auth_header_name] = token
        return out

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def to_public_dict(self) -> dict[str, Any]:
        """对外展示：不含 token 相关敏感值。"""
        data = asdict(self)
        data.pop("token_env", None)
        data["has_token"] = bool(self.token_env)
        return data


# --------------------------------------------------------------------- HTTP 小工具


def _request(
    instance: ComfyInstance,
    path: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    timeout: int = 30,
) -> tuple[int, bytes]:
    url = instance.endpoint.rstrip("/") + path
    req = urllib.request.Request(url, data=body, method=method, headers=instance.headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _json_or_bytes(payload: bytes) -> Any:
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return payload


# --------------------------------------------------------------------- 注册表


@dataclass(slots=True)
class Breaker:
    """单实例熔断状态。"""

    consecutive_failures: int = 0
    opened_until: float = 0.0

    def is_open(self) -> bool:
        return time.time() < self.opened_until

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_until = 0.0

    def record_failure(self, threshold: int, cooldown_seconds: float) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= threshold:
            self.opened_until = time.time() + cooldown_seconds


class InstanceRegistry:
    """实例注册表 + 健康缓存 + 调度。线程安全。"""

    def __init__(
        self,
        path: Path | None = None,
        *,
        breaker_threshold: int = 3,
        breaker_cooldown_seconds: float = 120.0,
        health_ttl_seconds: float = 20.0,
    ) -> None:
        self.path = path or MACHINES_PATH
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown_seconds = breaker_cooldown_seconds
        self.health_ttl_seconds = health_ttl_seconds

        self._lock = threading.RLock()
        self._instances: dict[str, ComfyInstance] = {}
        self._breakers: dict[str, Breaker] = {}
        self._inflight: dict[str, int] = {}
        self._load()

    # ------------------------------------------------------------------ 持久化

    def _load(self) -> None:
        if not self.path.exists():
            return
        raw = _read_yaml(self.path)
        items = raw.get("instances") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            inst = _instance_from_dict(item)
            self._instances[inst.id] = inst
            self._breakers[inst.id] = Breaker()
            self._inflight[inst.id] = 0

    def save(self) -> None:
        """只写「可持久化」字段 —— 运行时的 health / inflight 不落盘。"""
        with self._lock:
            payload = {
                "version": 1,
                "instances": [
                    {k: v for k, v in asdict(inst).items() if k != "health"}
                    for inst in self._instances.values()
                ],
            }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _write_yaml(self.path, payload)

    # ------------------------------------------------------------------ 增删查

    def list(self) -> list[ComfyInstance]:
        with self._lock:
            return list(self._instances.values())

    def get(self, instance_id: str) -> ComfyInstance:
        with self._lock:
            inst = self._instances.get(instance_id)
        if inst is None:
            raise InstanceError(f"实例不存在: {instance_id}")
        return inst

    def add(self, instance: ComfyInstance) -> ComfyInstance:
        if not instance.id:
            instance.id = uuid.uuid4().hex[:12]
        with self._lock:
            self._instances[instance.id] = instance
            self._breakers.setdefault(instance.id, Breaker())
            self._inflight.setdefault(instance.id, 0)
        self.save()
        return instance

    def update(self, instance_id: str, patch: dict[str, Any]) -> ComfyInstance:
        with self._lock:
            inst = self._instances.get(instance_id)
            if inst is None:
                raise InstanceError(f"实例不存在: {instance_id}")
            for key, value in patch.items():
                if not hasattr(inst, key) or key in ("id", "health"):
                    continue
                setattr(inst, key, value)
        self.save()
        return inst

    def remove(self, instance_id: str) -> None:
        with self._lock:
            self._instances.pop(instance_id, None)
            self._breakers.pop(instance_id, None)
            self._inflight.pop(instance_id, None)
        self.save()

    # ------------------------------------------------------------------ 健康

    def probe(self, instance_id: str) -> dict[str, Any]:
        """探活并缓存。失败不抛错 —— 返回 status=offline 供 UI 展示。"""
        inst = self.get(instance_id)
        started = time.time()
        result: dict[str, Any] = {
            "instance_id": inst.id,
            "name": inst.name,
            "endpoint": inst.endpoint,
            "status": "offline",
            "checked_at": started,
        }
        try:
            status, body = _request(inst, "/system_stats", timeout=8)
            stats = _json_or_bytes(body)
            latency = time.time() - started
            queue: dict[str, Any] = {}
            try:
                _, qbody = _request(inst, "/queue", timeout=8)
                parsed = _json_or_bytes(qbody)
                if isinstance(parsed, dict):
                    queue = parsed
            except Exception:  # noqa: BLE001 - 队列查不到不影响主判定
                queue = {}

            device = ((stats or {}).get("devices") or [{}])[0]
            running = len(queue.get("queue_running") or [])
            pending = len(queue.get("queue_pending") or [])
            result.update(
                {
                    "status": "online" if status < 400 else "degraded",
                    "latency_ms": round(latency * 1000, 1),
                    "device": device.get("name"),
                    "vram_total_gb": round((device.get("vram_total") or 0) / 1e9, 2),
                    "vram_free_gb": round((device.get("vram_free") or 0) / 1e9, 2),
                    "comfyui_version": ((stats or {}).get("system") or {}).get("comfyui_version"),
                    "queue_running": running,
                    "queue_pending": pending,
                    "inflight": self._inflight.get(inst.id, 0),
                    "breaker_open": self._breakers[inst.id].is_open(),
                }
            )
        except urllib.error.URLError as exc:
            result["error"] = f"不可达: {exc.reason}"
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {exc}"

        with self._lock:
            inst.health = {**result, "cached_at": time.time()}
        return result

    def health_all(self, *, force: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for inst in self.list():
            cached = inst.health.get("cached_at", 0)
            if not force and cached and time.time() - cached < self.health_ttl_seconds:
                out.append(inst.health)
            else:
                out.append(self.probe(inst.id))
        return out

    # ------------------------------------------------------------------ 调度核心

    def candidates(
        self,
        capability: str,
        *,
        exclude: Iterable[str] = (),
        require_online: bool = True,
    ) -> list[ComfyInstance]:
        """按「队列最短 + 优先级最高」排序的候选实例。"""
        excluded = set(exclude)
        scored: list[tuple[tuple[float, int], ComfyInstance]] = []
        for inst in self.list():
            if not inst.enabled or inst.id in excluded:
                continue
            if not inst.supports(capability):
                continue
            breaker = self._breakers.get(inst.id) or Breaker()
            if breaker.is_open():
                continue
            health = inst.health or {}
            if require_online and health.get("status") not in ("online", "degraded"):
                # 未探测过就先探一次，避免「刚配好但还没点健康检查」时调不到
                health = self.probe(inst.id)
                if health.get("status") not in ("online", "degraded"):
                    continue
            inflight = self._inflight.get(inst.id, 0)
            if inflight >= max(1, inst.max_concurrent):
                continue
            queue_depth = (health.get("queue_running") or 0) + (health.get("queue_pending") or 0)
            # 第一关键字：负载（在跑 + 排队）；第二：负优先级（大的在前）
            scored.append(((queue_depth + inflight, -inst.priority), inst))

        scored.sort(key=lambda pair: pair[0])
        return [inst for _, inst in scored]

    def pick(self, capability: str) -> ComfyInstance:
        found = self.candidates(capability)
        if not found:
            raise NoInstanceAvailable(
                f"没有可用于 {capability} 的实例。请检查：\n"
                f"  1. config/machines.yaml 是否登记了带 {capability} 能力的实例；\n"
                f"  2. 实例是否 enabled 且服务已启动；\n"
                f"  3. 是否全部处于熔断冷却期（看 /api/instances 的 breaker_open）。"
            )
        return found[0]

    def run_with_failover(
        self,
        capability: str,
        action: Callable[[ComfyInstance], Any],
        *,
        max_attempts: int | None = None,
    ) -> tuple[ComfyInstance, Any]:
        """在一台实例上执行动作，失败自动换下一台。

        `action` 内部负责实际的提交与等待；只要它抛出异常，就视为该实例失败。
        """
        tried: list[str] = []
        errors: list[str] = []
        candidates = self.candidates(capability)
        limit = max_attempts if max_attempts is not None else len(candidates)
        for inst in candidates[:limit]:
            tried.append(inst.id)
            self._inflight[inst.id] = self._inflight.get(inst.id, 0) + 1
            try:
                result = action(inst)
                self._breakers[inst.id].record_success()
                return inst, result
            except Exception as exc:  # noqa: BLE001 - 失败转移需要接住所有异常
                errors.append(f"{inst.name}: {type(exc).__name__}: {exc}")
                self._breakers[inst.id].record_failure(
                    self.breaker_threshold, self.breaker_cooldown_seconds
                )
            finally:
                self._inflight[inst.id] = max(0, self._inflight.get(inst.id, 1) - 1)

        raise NoInstanceAvailable(
            "全部候选实例失败：\n" + "\n".join(f"  - {e}" for e in errors or ["（无候选）"])
            + f"\n已尝试: {tried}"
        )


# --------------------------------------------------------------------- YAML 读写


def _read_yaml(path: Path) -> dict[str, Any]:
    """优先用 PyYAML；缺失时退化为 JSON（yaml 是 json 的超集，反之不成立）。"""
    text = path.read_text(encoding="utf-8")
    try:
        import yaml

        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except ModuleNotFoundError:
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError as exc:
            raise InstanceError(
                f"未安装 PyYAML，且 {path} 不是合法 JSON，无法解析。"
                f"执行 pip install pyyaml 后重试。原始错误: {exc}"
            ) from exc


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    try:
        import yaml

        text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    except ModuleNotFoundError:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    path.write_text(text, encoding="utf-8")


_ALLOWED_FIELDS = {
    "id", "name", "endpoint", "capabilities", "max_concurrent", "priority",
    "enabled", "group", "note", "auth_mode", "auth_header_name", "token_env",
    "timeout_seconds",
}


def _instance_from_dict(item: dict[str, Any]) -> ComfyInstance:
    """只接受白名单字段 —— 配置文件里写错字段名要能发现，而不是静默忽略。"""
    unknown = set(item) - _ALLOWED_FIELDS
    if unknown:
        raise InstanceError(
            f"实例配置含未知字段 {sorted(unknown)}；可用字段: {sorted(_ALLOWED_FIELDS)}"
        )
    kwargs = {k: v for k, v in item.items() if k in _ALLOWED_FIELDS}
    if "capabilities" in kwargs and isinstance(kwargs["capabilities"], str):
        kwargs["capabilities"] = [c.strip() for c in kwargs["capabilities"].split(",") if c.strip()]
    kwargs.setdefault("id", uuid.uuid4().hex[:12])
    if not kwargs.get("endpoint"):
        raise InstanceError(f"实例 {kwargs.get('name')} 缺少 endpoint")
    return ComfyInstance(**kwargs)  # type: ignore[arg-type]
