"""模型区与工作区分离（跨机器可移植的根目录解析）。

## 为什么必须分开

模型权重是**几十 GB 的只读资产**，产物是**每天增长的几百 MB 垃圾**。
混在同一个目录里会出现三个必然问题：

1. 换机器时没法只搬代码 + 产物，权重得重下；
2. 多台机器跑同一个项目时，权重重复存储（本机 11GB IndexTTS + 8GB Qwen 就是例子）；
3. 备份产物时把权重一起备份，或者反过来误删权重。

所以本模块把路径收敛成**两个根**：

    MODEL_ZONE  只读，可指向共享盘 / NAS / 移动硬盘 / 另一台机器的网络路径
    WORK_ZONE   可写，本机磁盘，按项目分目录

## 三级解析（优先级从高到低）

1. 环境变量 `ONEDRAMA_MODELS` / `ONEDRAMA_WORK`
2. 配置文件 `config/zones.toml`
3. 项目内默认 `./models` 与 `./work`

零配置也能跑通（默认值），要跨机器只改环境变量或那一份 toml —— 代码不动。

## 一条实测出来的硬约束

`wetext` 底层的 `kaldifst` 是 C++ 实现，**不认非 ASCII 路径**，中文路径下会报
「Error opening input stream」，而 Python 进程本身不受影响。因此模型区里
IndexTTS 相关目录必须落在纯 ASCII 路径上，本模块会对它单独告警。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10 兜底
    tomllib = None  # type: ignore[assignment]

def _resolve_project_root() -> Path:
    """项目根目录。

    PyInstaller 打包后 `__file__` 落在只读的 `_MEIPASS` 临时目录里，
    配置与产物写到那里会在退出时消失。所以打包版必须在启动器里设置
    `ONEDRAMA_HOME` 指向 exe 所在目录。
    """
    override = os.environ.get("ONEDRAMA_HOME")
    if override:
        return Path(override).resolve()
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT = _resolve_project_root()
CONFIG_PATH = PROJECT_ROOT / "config" / "zones.toml"


def resource_path(*parts: str) -> Path:
    """定位**随程序分发的只读资源**（web/、workflows/、config 模板）。

    打包成 exe 后这些资源不在 exe 同级目录，而是在 PyInstaller 的解包目录里：
      - onedir  → `<exe目录>/_internal/<资源>`
      - onefile → `sys._MEIPASS/<资源>`
    源码态则就在项目根下。四种位置按顺序探测，取第一个存在的。
    """
    candidates: list[Path] = [PROJECT_ROOT.joinpath(*parts)]

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass).joinpath(*parts))

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir.joinpath(*parts))
        candidates.append(exe_dir.joinpath("_internal", *parts))

    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


class ZoneError(RuntimeError):
    """模型区/工作区不可用。抛出即明确失败，不静默降级到错误路径。"""


# --------------------------------------------------------------------- 数据结构


@dataclass(slots=True)
class ModelEntry:
    """模型区里的一个模型资产。

    路径一律**相对模型区根**存储 —— 这是跨机器的关键：换机器只换根，
    条目不用改。
    """

    key: str
    relative_path: str
    name: str
    version: str = ""
    license: str = "UNKNOWN"
    min_vram_gb: float | None = None
    #: 部分模型需要纯 ASCII 路径（见模块头部 kaldifst 约束）
    ascii_path_required: bool = False
    note: str = ""

    def resolve(self, root: Path) -> Path:
        """相对路径基于模型区根解析；绝对路径原样使用。

        允许绝对路径不是妥协 —— 现实里权重往往已经躺在别处（整合包、ComfyUI
        实例的 models 目录），逼用户搬 11GB 只为统一目录是本末倒置。
        跨机器时把这几条改成相对路径即可，代码不用动。
        """
        raw = Path(_expand(self.relative_path))
        return raw.resolve() if raw.is_absolute() else (root / raw).resolve()


@dataclass(slots=True)
class ZoneConfig:
    model_root: Path
    work_root: Path
    models: dict[str, ModelEntry] = field(default_factory=dict)
    #: 解析过程留痕，供 /api/health 与启动日志展示，便于跨机器排障
    trace: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ 模型区

    def model_dir(self, key: str) -> Path:
        entry = self.models.get(key)
        if entry is None:
            known = ", ".join(sorted(self.models)) or "（空）"
            raise ZoneError(f"未登记的模型 key={key!r}；已登记: {known}")
        path = entry.resolve(self.model_root)
        if not path.exists():
            raise ZoneError(
                f"模型 {key} 不存在: {path}\n"
                f"  当前模型区根: {self.model_root}\n"
                f"  修复: 把权重放到该目录，或设置环境变量 ONEDRAMA_MODELS 指向已有模型区"
            )
        if entry.ascii_path_required and not _is_ascii(str(path)):
            raise ZoneError(
                f"模型 {key} 的路径含非 ASCII 字符: {path}\n"
                f"  kaldifst（wetext 底层 C++ 库）在中文路径下会报 "
                f"'Error opening input stream'，且 Python 层看不出异常。\n"
                f"  修复: 把该模型移到一个纯英文路径，并把 zones.toml 的 relative_path 改过去"
            )
        return path

    def model_optional(self, key: str) -> Path | None:
        """模型缺失时返回 None 而不是抛错 —— 供健康检查与「可选能力」使用。"""
        try:
            return self.model_dir(key)
        except ZoneError:
            return None

    def models_status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for key, entry in self.models.items():
            path = entry.resolve(self.model_root)
            out[key] = {
                "name": entry.name,
                "version": entry.version,
                "license": entry.license,
                "min_vram_gb": entry.min_vram_gb,
                "path": str(path),
                "exists": path.exists(),
            }
        return out

    # ------------------------------------------------------------ 工作区

    def project_dir(self, slug: str) -> Path:
        safe = _safe_slug(slug)
        path = (self.work_root / "projects" / safe).resolve()
        # 防止 slug 里藏 ../ 逃出工作区
        if self.work_root.resolve() not in path.parents and path != self.work_root.resolve():
            raise ZoneError(f"非法项目 slug: {slug!r}")
        return path

    def ensure_project(self, slug: str) -> Path:
        """建齐一个项目的目录骨架。幂等。"""
        base = self.project_dir(slug)
        for sub in PROJECT_SUBDIRS:
            (base / sub).mkdir(parents=True, exist_ok=True)
        return base

    def summary(self) -> dict[str, Any]:
        return {
            "model_root": str(self.model_root),
            "model_root_exists": self.model_root.exists(),
            "model_root_writable": _is_writable(self.model_root),
            "work_root": str(self.work_root),
            "work_root_exists": self.work_root.exists(),
            "models": self.models_status(),
            "trace": list(self.trace),
        }


#: 单个项目的工作区骨架。顺序即初始化顺序。
PROJECT_SUBDIRS: tuple[str, ...] = (
    "source",   # 小说原文
    "story",    # 故事结构 / 角色 / 章节
    "script",   # 解说稿
    "shots",    # 分镜表 + 提示词
    "images",   # 分镜图
    "videos",   # H3 视频片段
    "audio",    # 逐句配音
    "voices",   # 本项目设计/选用的音色
    "render",   # 临时段 + 成片 + 字幕
    "logs",     # 阶段日志
)


# --------------------------------------------------------------------- 解析


def load_zones(
    *,
    config_path: Path | None = None,
    env: dict[str, str] | None = None,
) -> ZoneConfig:
    """按三级优先级解析两个根，并装配模型清单。

    Args:
        config_path: 覆盖配置文件位置（测试用）
        env: 覆盖环境变量（测试用）
    """
    env = dict(os.environ if env is None else env)
    path = config_path or CONFIG_PATH
    trace: list[str] = []

    cfg = _read_toml(path, trace)
    model_cfg = cfg.get("model", {}) if isinstance(cfg, dict) else {}
    work_cfg = cfg.get("work", {}) if isinstance(cfg, dict) else {}

    model_root = _pick_root(
        env.get("ONEDRAMA_MODELS"),
        model_cfg.get("root"),
        PROJECT_ROOT / "models",
        "模型区",
        trace,
        anchor=path.parent.parent,
    )
    work_root = _pick_root(
        env.get("ONEDRAMA_WORK"),
        work_cfg.get("root"),
        PROJECT_ROOT / "work",
        "工作区",
        trace,
        anchor=path.parent.parent,
    )

    entries = _build_entries(cfg.get("models", {}) if isinstance(cfg, dict) else {})
    return ZoneConfig(model_root=model_root, work_root=work_root, models=entries, trace=trace)


def _pick_root(
    env_value: str | None,
    cfg_value: str | None,
    default: Path,
    label: str,
    trace: list[str],
    *,
    anchor: Path | None = None,
) -> Path:
    """相对路径的锚点 = 配置文件所在目录的父目录（正常布局下就是项目根）。

    这样把 `zones.toml` 放到别处（比如共享盘上给多台机器共用）也成立，
    不必硬绑项目根。
    """
    if env_value:
        resolved = Path(_expand(env_value)).resolve()
        trace.append(f"{label}: 环境变量 → {resolved}")
        return resolved
    if cfg_value:
        raw = Path(_expand(cfg_value))
        resolved = raw.resolve() if raw.is_absolute() else ((anchor or PROJECT_ROOT) / raw).resolve()
        trace.append(f"{label}: config/zones.toml → {resolved}")
        return resolved
    resolved = default.resolve()
    trace.append(f"{label}: 默认值 → {resolved}")
    return resolved


def _expand(value: str) -> str:
    """展开 `~` 与 `${VAR}`，让 toml 里可以写可移植的表达。"""
    text = os.path.expanduser(str(value))
    if "${" in text:
        text = os.path.expandvars(text)
    return text


def _read_toml(path: Path, trace: list[str]) -> dict[str, Any]:
    if not path.exists():
        trace.append(f"配置文件不存在（按默认值走）: {path}")
        return {}
    if tomllib is None:  # pragma: no cover
        trace.append("当前 Python 无 tomllib，跳过配置文件解析")
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        trace.append(f"配置文件已加载: {path}")
        return data
    except Exception as exc:  # noqa: BLE001 - 配置坏掉要能报清楚
        raise ZoneError(f"配置文件解析失败 {path}: {exc}") from exc


def _build_entries(raw: Any) -> dict[str, ModelEntry]:
    """从 `[models.<key>]` 段构建清单。

    `[models]` 下的每个子表就是一个模型；字段缺失时取条目名作为展示名，
    避免为了一行配置写五行。
    """
    entries: dict[str, ModelEntry] = {}
    if not isinstance(raw, dict):
        return entries
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        entries[key] = ModelEntry(
            key=key,
            relative_path=str(value.get("path", key)),
            name=str(value.get("name", key)),
            version=str(value.get("version", "")),
            license=str(value.get("license", "UNKNOWN")),
            min_vram_gb=(
                float(value["min_vram_gb"]) if value.get("min_vram_gb") is not None else None
            ),
            ascii_path_required=bool(value.get("ascii_path_required", False)),
            note=str(value.get("note", "")),
        )
    return entries


# --------------------------------------------------------------------- 工具


def _is_ascii(text: str) -> bool:
    try:
        text.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _is_writable(path: Path) -> bool:
    if not path.exists():
        return False
    probe = path / ".write_probe"
    try:
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _safe_slug(slug: str) -> str:
    """只清除「本来合法」的情况；一旦清理改变了原字符串就报错。

    静默把 `../../etc` 变成 `etc` 是危险的 —— 用户以为指定了路径，
    实际写到了另一个目录，而且没有任何提示。
    """
    raw = slug.strip()
    cleaned = "".join(c for c in raw if c.isalnum() or c in "-_")
    if not cleaned:
        raise ZoneError(f"项目 slug 非法: {slug!r}（只允许字母数字、-、_）")
    if cleaned != raw:
        raise ZoneError(f"项目 slug 含非法字符: {slug!r}（只允许字母数字、-、_）")
    return cleaned


# --------------------------------------------------------------------- 默认实例


_CACHE: ZoneConfig | None = None


def zones(*, refresh: bool = False) -> ZoneConfig:
    """进程内单例。`refresh=True` 用于设置变更后重新解析。"""
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = load_zones()
    return _CACHE


def startup_report() -> str:
    """给启动日志用的一段人类可读摘要。缺失模型不阻断启动，只提示。"""
    z = zones()
    lines = [
        f"模型区: {z.model_root}  ({'可写' if _is_writable(z.model_root) else '只读/不存在'})",
        f"工作区: {z.work_root}",
    ]
    for key, status in z.models_status().items():
        mark = "OK " if status["exists"] else "缺失"
        lines.append(f"  [{mark}] {key:<14} {status['path']}")
    return "\n".join(lines)


if __name__ == "__main__":  # 便于各机器快速自检：python -m autodrama.core.zones
    print(startup_report())
    sys.exit(0)
