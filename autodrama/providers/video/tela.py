"""tela（sfumato-ai/tela）首帧生视频 Provider。

## 为什么走 CLI 子进程，而不是 `tela serve` + HTTP

本机是 8 GB 显存的 RTX 4060 Laptop。实测 tela 加载 int8 DiT 后显存峰值
约 6.9 GB（`peak_mib=6918`），而 ComfyUI 与 tela 的模型不能同时驻留。
CLI 子进程的显存生命周期与进程严格一致：进程退出 → 显存立即归还，
不需要额外的 `/free` 调用，也不会出现「上一个任务的模型没释放导致 OOM」
（这个坑在 ComfyUI 那条路上已经踩过一次）。

代价是每次渲染都要重新加载 19.4 GB 权重。实测本机加载到 ready 需要
28~30 秒；这部分开销是固定的，与帧数无关（见 `SCHEMA_NOTES`）。

所以：**单条渲染用 CLI；批量出片用 `--shots`（一次进程渲染多个镜头）**，
后者尚未在本 Provider 中实现，属下一步工作。

## 为什么 spark 必须写进 preset 文件

v0.5.20 的 `render` 子命令**没有** `--spark` flag —— `tela render` 的用法
里不存在该选项，只有 `--spark-reblock-reuse`。`spark=on` 只能写在 preset
文件的 key=value 里。直接给 `--checkpoint` 而不给 preset 会退回 dense
注意力，日志里显示 `attention dense`，长序列明显变慢。

实测对照（480×864 / 0.4 MP / 8 步）：
- 无 preset（dense）：73 帧耗时 65.6 s
- 带 preset（Spark top-k 20%）：73 帧耗时 66.4 s，但 5 帧 → 73 帧的 DiT
  时间几乎不变（50.2 s vs 49.9 s），说明瓶颈是权重流式而非注意力。

## 本机实测基线（写死在注释里，供后续对比回归）

| 规格 | 耗时 | 换算 |
|---|---|---|
| 5 帧 / 0.2 s | 64.1 s | —— |
| 73 帧 / 3.0 s | 66.4 s | **21.6 s / 秒视频** |
| 294 帧 / 12.25 s | 见 `_tela_294f` 实测 | —— |

同规格 ComfyUI（6 步 + speed slider / 294 帧）为 417 s，即 34 s/秒视频。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from autodrama.providers.base import ProviderResult, ProviderStatus
from autodrama.providers.video.comfy_video import VideoRequest

__all__ = [
    "TELA_DEFAULTS",
    "TelaError",
    "TelaNotReady",
    "TelaProvider",
    "parse_perf",
    "round_up_frames",
]


#: 本机实测得到的默认值。换机器或换模型时**改环境变量**，不要在调用点硬编。
#:
#: 平台差异：Windows 上 tela 是 `bin/tela.exe`，Linux 是 `bin/tela`。
#: 默认值按平台给，env 优先 —— 部署到别的机器只改 env。
_IS_WINDOWS = os.name == "nt"


def _tela_path(env: str, *, win: str, posix: str) -> Path:
    value = os.environ.get(env)
    return Path(value) if value else Path(win if _IS_WINDOWS else posix)


TELA_DEFAULTS: dict[str, Any] = {
    #: tela 解压目录（含 bin/tela[.exe] 与 presets/）
    "home": _tela_path("TELA_HOME", win="D:/tools/tela", posix="/opt/tela"),
    #: $TELA_MODELS：指向 diffusions_models/ text_encoders/ vae/ loras/ 的根
    "models": _tela_path("TELA_MODELS", win="D:/tools/tela/models", posix="/data/tela/models"),
    #: $TELA_CACHE：必须留在空间充足的盘。默认值在 $HOME，会把系统盘吃满。
    "cache": _tela_path("TELA_CACHE", win="D:/tools/tela/cache", posix="/data/tela/cache"),
    #: 自建 preset（含 checkpoint / lora / knots / spark=on）
    "preset": os.environ.get("TELA_PRESET") or "onedrama",
    #: 显存预算。8 GB 卡留约 0.5 GB 给 CUDA context 与桌面合成；
    #: 24 GB 卡（4090D）给 22gb 留同样的余量。
    "vram_budget": os.environ.get("TELA_VRAM_BUDGET")
    or ("7.5gb" if _IS_WINDOWS else "22gb"),
    #: 单条渲染的默认墙钟上限。73 帧实测 66 s，294 帧预计 2~3 min，
    #: 给 20 min 是为了容忍主机内存压力导致的 NVMe 流式抖动。
    "timeout_seconds": 1200.0,
}


class TelaError(RuntimeError):
    """tela 渲染失败。message 里带已归类的错误码，便于上层决定是否重试。"""


class TelaNotReady(TelaError):
    """tela 未就绪（二进制缺失 / 模型缺失 / preset 缺失）。

    规范要求：不允许把「未就绪」伪装成「成功」或「空结果」。
    """


def round_up_frames(frames: int) -> int:
    """把任意帧数向上对齐到 tela 的 `17k+5` 合法值。

    tela 的 H3 geometry 要求帧数是 `17k+5`（5 / 22 / 73 / 124 / 294…），
    其它值它会在内部向上取整，但那样日志里的 duration 与预期对不上，
    排障时很容易误判成「少渲染了帧」。这里自己算清楚再传。
    """
    if frames <= 5:
        return 5
    k = (frames - 5 + 16) // 17
    return 17 * k + 5


#: 从 tela 的 stdout 里抓性能摘要。两个来源：
#:   `[tela:perf] ... total=66.37 ... peak_mib=6918 ...`
#:   `render · render · 3.0 s at 0.40 MP · 65.6 s (DiT 50.2 · ...) · 21.6 s per output second`
_PERF_RE = re.compile(r"^\[tela:perf\]\s+(?P<body>.+)$", re.MULTILINE)
_DUR_RE = re.compile(
    r"(?P<out_seconds>[\d.]+)\s*s at\s+(?P<mp>[\d.]+)\s*MP\s*·\s*(?P<total>[\d.]+)\s*s"
    r".*?·\s*(?P<per_second>[\d.]+)\s*s per output second"
)


def parse_perf(text: str) -> dict[str, Any]:
    """解析 tela 的性能输出，用于可观测（耗时 / 显存峰值 / 流式块数）。

    解析失败返回空字典而不是抛异常 —— 性能指标缺失不该让一次成功的渲染
    被判定为失败。上层看到空字典即可知道「这条没有性能留档」。
    """
    out: dict[str, Any] = {}

    for match in _PERF_RE.finditer(text):
        body = match.group("body").strip()
        if "├" in body or "│" in body:
            continue
        for token in body.split():
            if "=" not in token:
                continue
            key, _, value = token.partition("=")
            out[key.strip()] = value.strip()

    dur = _DUR_RE.search(text)
    if dur:
        out["out_seconds"] = float(dur.group("out_seconds"))
        out["megapixels"] = float(dur.group("mp"))
        out["total_seconds"] = float(dur.group("total"))
        out["seconds_per_output_second"] = float(dur.group("per_second"))

    return out


@dataclass(slots=True)
class TelaRun:
    """一次 CLI 调用的原始结果，便于排障与留档。"""

    argv: list[str]
    returncode: int
    seconds: float
    log_path: str
    perf: dict[str, Any]
    stderr_tail: str


class TelaProvider:
    """把 tela 的 `render` CLI 包装成项目统一的视频 Provider。

    与 `ComfyVideoProvider` 的区别：
    - 不经过 InstanceRegistry（tela 是本机单实例，没有多机调度需求）
    - 不进 HTTP 队列，直接用子进程；显存随进程退出释放
    - 仍然**必须**由 `SerialGpuQueue` 串行调度，否则会和 ComfyUI 抢显存
    """

    name = "tela"

    def __init__(
        self,
        *,
        home: Path | str | None = None,
        models: Path | str | None = None,
        cache: Path | str | None = None,
        preset: str | None = None,
        vram_budget: str | None = None,
        timeout_seconds: float | None = None,
        log_dir: Path | str | None = None,
    ) -> None:
        self.home = Path(home or TELA_DEFAULTS["home"]).resolve()
        self.models = Path(models or TELA_DEFAULTS["models"]).resolve()
        self.cache = Path(cache or TELA_DEFAULTS["cache"]).resolve()
        self.preset = preset or str(TELA_DEFAULTS["preset"])
        self.vram_budget = vram_budget or str(TELA_DEFAULTS["vram_budget"])
        self.timeout_seconds = float(timeout_seconds or TELA_DEFAULTS["timeout_seconds"])
        self.log_dir = Path(log_dir) if log_dir else self.home / "logs"

    # ------------------------------------------------------------------ 就绪检查

    @property
    def exe(self) -> Path:
        """可执行文件名按平台取。

        Windows 是 `tela.exe`，Linux 是 `tela`。写死 `.exe` 会让部署到 Linux 时
        在就绪检查就失败 —— 好在检查里给了修复提示，不会跑到加载权重才炸。
        也允许 `TELA_EXE` 显式指定（自编译或换分支时用）。
        """
        override = os.environ.get("TELA_EXE")
        if override:
            return Path(override)
        name = "tela.exe" if _IS_WINDOWS else "tela"
        return self.home / "bin" / name

    def assert_ready(self) -> None:
        """前置检查：缺件时给出**可直接执行**的修复动作，而不是让它在加载
        19 GB 权重之后才报一个看不懂的错。"""
        if not self.exe.exists():
            pkg = "tela-windows-x86_64-cu128.zip" if _IS_WINDOWS else "tela-linux-x86_64-cu128.tar.gz"
            raise TelaNotReady(
                f"找不到 tela 可执行文件：{self.exe}\n"
                f"修复：从 https://github.com/sfumato-ai/tela/releases 下载 {pkg} "
                f"解压到 {self.home}（需含 bin/ 与 presets/）"
            )
        preset_file = self.home / "presets" / f"{self.preset}.txt"
        if not preset_file.exists():
            raise TelaNotReady(
                f"找不到 preset：{preset_file}\n"
                f"修复：在 {self.home / 'presets'} 下创建 {self.preset}.txt，"
                f"至少包含 checkpoint / lora / knots / spark=on 四行"
            )
        if not self.models.exists():
            raise TelaNotReady(
                f"找不到模型根目录：{self.models}\n"
                f"修复：把 $TELA_MODELS 指向含 diffusion_models/ text_encoders/ "
                f"vae/ loras/ 的目录（本机是 junction 到 ComfyUI models）"
            )

    def _env(self) -> dict[str, str]:
        """子进程环境。

        `COMFYUI_MODELS=off` 是刻意的：不关掉回落，tela 会同时扫描 ComfyUI
        的模型目录并在日志里给出多个来源，排障时分不清究竟加载了哪个文件。
        """
        env = dict(os.environ)
        env["TELA_MODELS"] = str(self.models)
        env["TELA_CACHE"] = str(self.cache)
        env["COMFYUI_MODELS"] = "off"
        return env

    # ------------------------------------------------------------------ 参数构造

    def build_argv(self, request: VideoRequest) -> list[str]:
        """把 VideoRequest 映射成 tela 命令行。

        只做参数翻译，不做业务判断；缺参数时用 tela 的默认值而不是自己编一个。
        """
        if not request.prompt.strip():
            raise TelaError("prompt 为空：tela render 要求 --prompt 非空")

        argv: list[str] = [
            str(self.exe),
            "render",
            "--preset",
            self.preset,
        ]

        # 量化方案：dit / vae 用 int8（对应 int8 量化过的 checkpoint）。
        quant = request.extra.get("quant") or {}
        if isinstance(quant, dict):
            for key in ("dit", "text", "vae-video-dec"):
                if key in quant:
                    argv += ["--quant", f"{key}={quant[key]}"]

        argv += [
            "--sampler",
            str(request.extra.get("sampler") or "euler"),
            "--cfg",
            str(request.extra.get("cfg") or "1.0"),
            "--shift",
            str(request.extra.get("shift") or "6/3"),
        ]

        size = self._size_of(request)
        argv += ["--size", size]

        fps = int(request.fps or 24)
        target_frames = request.extra.get("frames")
        if target_frames is None:
            seconds = float(request.duration_seconds or 3.0)
            target_frames = round(seconds * fps)
        frames = round_up_frames(int(target_frames))
        argv += ["--frames", str(frames)]

        argv += ["--audio", str(request.extra.get("audio") or "generate")]
        argv += ["--seed", str(int(request.seed if request.seed is not None else 42))]

        if request.first_frame:
            argv += ["--first-frame", str(Path(request.first_frame).resolve())]
        if request.last_frame:
            argv += ["--last-frame", str(Path(request.last_frame).resolve())]

        argv += ["--vram-budget", self.vram_budget]
        argv += ["--preview", "off"]
        argv += ["--prompt", request.prompt]
        argv += ["-o", str(Path(request.output_path).resolve())]
        return argv

    @staticmethod
    def _size_of(request: VideoRequest) -> str:
        """分辨率：显式 width/height 优先，其次 extra['size']。

        tela 的 `--size` 接受 `WxH` 或 `0.92mp` 这类像素预算写法；
        这里只做透传，不做换算 —— 换算规则在 tela 内部（`multiple of 32`），
        自己算会和它对不齐。
        """
        if request.width and request.height:
            return f"{int(request.width)}x{int(request.height)}"
        return str(request.extra.get("size") or "0.92mp")

    # ------------------------------------------------------------------ 执行

    def generate(self, request: VideoRequest) -> ProviderResult:
        """渲染一条视频。失败返回 FAILED（不抛），抛出的是参数/配置类硬错误。"""
        self.assert_ready()
        argv = self.build_argv(request)
        out_path = Path(request.output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        started = datetime.now(timezone.utc)
        run = self._run(argv, label=request.shot_id)
        finished = datetime.now(timezone.utc)

        result = ProviderResult(
            provider=self.name,
            started_at=started,
            completed_at=finished,
        )
        result.raw = {
            "argv": run.argv,
            "returncode": run.returncode,
            "seconds": round(run.seconds, 2),
            "log": run.log_path,
            "perf": run.perf,
            "stderr_tail": run.stderr_tail,
        }

        if run.returncode != 0:
            code, message = self._classify(run, out_path)
            result.status = ProviderStatus.FAILED
            result.error_code = code
            result.error_message = message
            return result

        # tela 偶尔会以 0 退出但产物是 0 字节（磁盘满、被杀在落盘瞬间）。
        # 不校验就会把空文件当成成功交给下游，渲染阶段才炸，定位成本高得多。
        if not out_path.exists() or out_path.stat().st_size < 4096:
            result.status = ProviderStatus.FAILED
            result.error_code = "empty_output"
            result.error_message = (
                f"tela 返回 0 但产物缺失或过小：{out_path}"
                f"（{out_path.stat().st_size if out_path.exists() else '不存在'}）"
            )
            return result

        result.status = ProviderStatus.SUCCEEDED
        result.provider_task_id = f"{request.shot_id}:{int(run.seconds)}s"
        result.result_assets = [str(out_path)]
        # 本地推理的边际成本是电费与机时，不按条计费 → cost_type=unknown 是诚实值，
        # 填 0 会污染成本账本（把真实电费抹成零）。
        result.raw["frames"] = run.perf.get("out_seconds")
        return result

    # ------------------------------------------------------------------ 子进程

    def _run(self, argv: list[str], *, label: str) -> TelaRun:
        """跑一次 CLI，带墙钟上限与进程树清理。

        为什么用 Popen + 文件重定向而不是 `subprocess.run(capture_output=True)`：
        tela 的 HUD 与 perf 输出在 20 min 的长任务里可能超过管道缓冲区，
        管道写满会让子进程阻塞在 write 上，表现为「卡死且没有日志」。
        直接重定向到文件，日志还能在运行中 tail。
        """
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe_label = re.sub(r"[^\w.-]+", "_", label)[:40] or "shot"
        log_path = self.log_dir / f"{stamp}_{safe_label}.log"

        started = time.monotonic()
        with open(log_path, "wb") as log_file:
            proc = subprocess.Popen(
                argv,
                cwd=str(self.home),
                env=self._env(),
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            try:
                proc.wait(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired:
                self._kill_tree(proc.pid)
                proc.wait(timeout=30)
                seconds = time.monotonic() - started
                text = self._read_log(log_path)
                return TelaRun(
                    argv=argv,
                    returncode=-9,
                    seconds=seconds,
                    log_path=str(log_path),
                    perf=parse_perf(text),
                    stderr_tail=text[-2000:],
                )

        seconds = time.monotonic() - started
        text = self._read_log(log_path)
        return TelaRun(
            argv=argv,
            returncode=proc.returncode if proc.returncode is not None else -1,
            seconds=seconds,
            log_path=str(log_path),
            perf=parse_perf(text),
            stderr_tail=text[-2000:],
        )

    @staticmethod
    def _read_log(path: Path) -> str:
        try:
            # tela 在 Windows 控制台输出会带 ANSI 转义；解码用 replace 防止
            # 半个多字节字符把解析整体搞崩。
            return path.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return ""

    @staticmethod
    def _kill_tree(pid: int) -> None:
        """杀整个进程树。

        tela.exe 会拉起 tela.dll 里的 CUDA 工作线程，只 kill 父进程可能
        留下占着显存的孤儿。Windows 上必须用 `taskkill /T`。
        """
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    # ------------------------------------------------------------------ 错误分类

    def _classify(self, run: TelaRun, out_path: Path) -> tuple[str, str]:
        """把 tela 的失败归到「可重试 / 需人工 / 终止」三类。

        分类依据是实测见过的真实报错文本，不是猜的关键词。
        """
        tail = run.stderr_tail
        lowered = tail.lower()

        if run.returncode == -9:
            return (
                "timeout",
                f"超过 {self.timeout_seconds:.0f}s 墙钟上限，已杀进程树。"
                f"日志：{run.log_path}",
            )
        if "unknown option" in lowered or "usage: tela" in lowered:
            return (
                "bad_arguments",
                f"命令行参数不被接受（多半是版本差异）。日志：{run.log_path}",
            )
        if "out of memory" in lowered or "cuda error" in lowered or "oom" in lowered:
            return (
                "gpu_oom",
                f"显存不足。处置：降低 --size 或加 --window-frames 分窗。"
                f"日志：{run.log_path}",
            )
        if "not found" in lowered and "model" in lowered:
            return (
                "missing_model",
                f"模型文件未找到。检查 $TELA_MODELS 目录结构与 preset 里的文件名。"
                f"日志：{run.log_path}",
            )
        if "no space left" in lowered or "disk full" in lowered:
            return (
                "disk_full",
                f"磁盘写满。检查 $TELA_CACHE 所在盘余量。日志：{run.log_path}",
            )
        return (
            "render_failed",
            f"tela 退出码 {run.returncode}。日志尾部：{tail[-600:].strip()}",
        )


def load_request_from_shot(
    shot: dict[str, Any],
    *,
    first_frame: Path,
    output_path: Path,
    **overrides: Any,
) -> VideoRequest:
    """从项目里的分镜字典构造 VideoRequest。

    单独抽成函数是为了让 `production.py` 不必知道 tela 的参数细节；
    分镜字段改名时只改这一处。
    """
    extra: dict[str, Any] = {
        # text 不写死：tela 的 `text=auto` 会挑目录里实际存在的那一档。
        # 写死 w4a8 在「只放 int8 编码器」的镜像里会直接报 missing model。
        "quant": {"dit": "int8", "vae-video-dec": "int8"},
        "audio": "generate",
    }
    extra.update(overrides.pop("extra", {}) or {})

    return VideoRequest(
        shot_id=str(shot.get("shot_id") or "shot"),
        prompt=str(shot.get("video_prompt") or shot.get("image_prompt") or ""),
        output_path=output_path,
        workflow_name="tela",
        first_frame=first_frame,
        seed=shot.get("seed"),
        duration_seconds=shot.get("duration_target_seconds"),
        width=overrides.pop("width", None),
        height=overrides.pop("height", None),
        extra=extra,
        **overrides,
    )
