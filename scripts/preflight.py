#!/usr/bin/env python3
"""部署前自检：把「跑起来才发现缺东西」的问题提前到开工前。

设计原则：**只读、不改环境**。这个脚本在任何机器上跑都不应该产生副作用
（不装包、不建目录、不改配置），它只回答「能不能开跑」。

退出码：
    0  全部通过（可能有 warns）
    1  有阻断项（blocker）
    2  脚本自身出错

用法：
    python scripts/preflight.py                    # 人类可读
    python scripts/preflight.py --json             # 机器可读（给部署脚本用）
    python scripts/preflight.py --work /data/onedrama --models /data/models
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: 一次渲染必需的 tela 权重。缺任何一个都会在加载阶段失败，所以前置拦。
#:
#: 数值是**大小下限**（GB），不是精确值：用来挡住「传了一半」「0 字节」这类
#: 静默损坏，而不是校验版本。
#:
#: 当前镜像用的是非 pruned 的 fl2va int8 底模 + int8 编码器（24 GB 显存 / 56 GB 内存）。
#: 换回 pruned(20.97 GB) 或 w4a8 编码器(14.73 GB) 时，改这里的大小门槛即可。
TELA_REQUIRED = {
    "diffusion_models/minimax_h3_fl2va_int8_convrot.safetensors": 32.0,
    "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors": 26.0,
    "vae/minimax_h3_video_vae_int8_convrot.safetensors": 2.5,
    "vae/minimax_h3_audio_vae_fp32.safetensors": 0.5,
}

#: LoRA 允许两种命名（文档写的带 768p、仓库实际不带）
LORA_NAMES = (
    "loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
    "loras/minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors",
)

#: 含汉字的字体族。缺了这些，成片字幕会是一排方框（libass 回退到拉丁字体）。
CJK_FONTS = (
    "Noto Sans CJK SC",
    "Noto Sans CJK",
    "Source Han Sans",
    "WenQuanYi",
    "Droid Sans Fallback",
)

LEVEL_ORDER = {"ok": 0, "info": 1, "warn": 2, "blocker": 3}


@dataclass
class Check:
    name: str
    level: str
    detail: str
    fix: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    platform: dict = field(default_factory=dict)

    def add(self, name: str, level: str, detail: str, fix: str = "") -> None:
        self.checks.append(Check(name=name, level=level, detail=detail, fix=fix))

    @property
    def worst(self) -> str:
        return max((c.level for c in self.checks), key=lambda x: LEVEL_ORDER[x], default="ok")

    @property
    def blockers(self) -> list[Check]:
        return [c for c in self.checks if c.level == "blocker"]


# ---------------------------------------------------------------------- 工具


def _run(cmd: list[str], timeout: float = 8.0) -> tuple[int, str]:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, errors="ignore"
        )
        return out.returncode, (out.stdout or "") + (out.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def _gb(path: Path) -> float:
    try:
        return round(shutil.disk_usage(str(path)).free / 1e9, 1)
    except OSError:
        return -1.0


def _find_existing(root: Path, relatives: tuple[str, ...]) -> Path | None:
    for rel in relatives:
        candidate = root / rel
        if candidate.exists():
            return candidate
    return None


# ---------------------------------------------------------------------- 各项检查


def check_python(rep: Report) -> None:
    version = sys.version_info
    if version >= (3, 11):
        rep.add("Python", "ok", f"{version.major}.{version.minor}.{version.micro}")
    else:
        rep.add(
            "Python",
            "blocker",
            f"{version.major}.{version.minor} 过低",
            "安装 3.11+：apt install python3.11 python3.11-venv",
        )


def check_ffmpeg(rep: Report) -> None:
    for exe in ("ffmpeg", "ffprobe"):
        path = shutil.which(exe)
        if not path:
            rep.add(
                exe,
                "blocker",
                "未找到",
                "apt install -y ffmpeg（渲染、混音、探测全长依赖它）",
            )
            continue
        code, out = _run([exe, "-version"])
        first = out.splitlines()[0] if out else ""
        rep.add(exe, "ok" if code == 0 else "blocker", first or "无法执行")


def check_fonts(rep: Report) -> None:
    """中文字体是 Linux 部署最容易漏的一项，且后果是整片方框。"""
    fc = shutil.which("fc-list")
    if not fc:
        rep.add(
            "中文字体",
            "warn",
            "没有 fc-list，无法确认字体",
            "apt install -y fontconfig fonts-noto-cjk",
        )
        return
    code, out = _run([fc, ":", "family"])
    if code != 0:
        rep.add("中文字体", "warn", "fc-list 执行失败", "apt install -y fontconfig")
        return
    families = "\n".join(out.splitlines())
    hit = next((name for name in CJK_FONTS if name in families), None)
    if hit:
        rep.add("中文字体", "ok", f"已装：{hit}")
    else:
        rep.add(
            "中文字体",
            "blocker",
            "没有含汉字的字体族，成片字幕会变成方框",
            "apt install -y fonts-noto-cjk  &&  fc-cache -fv",
        )


def check_gpu(rep: Report, min_gb: float = 8.0) -> None:
    smi = shutil.which("nvidia-smi")
    if not smi:
        rep.add("GPU", "blocker", "nvidia-smi 未找到", "确认驱动已装且容器已挂 GPU")
        return
    code, out = _run([smi, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"])
    if code != 0 or not out.strip():
        rep.add("GPU", "blocker", "nvidia-smi 无法读取设备", "检查 --gpus all / 驱动版本")
        return
    line = out.strip().splitlines()[0]
    parts = [p.strip() for p in line.split(",")]
    name = parts[0] if parts else "?"
    total_mb = 0
    try:
        total_mb = int(float(parts[1].replace("MiB", "").strip()))
    except (IndexError, ValueError):
        pass
    total_gb = round(total_mb / 1024, 1)
    level = "ok" if total_gb >= min_gb else "blocker"
    rep.add(
        "GPU",
        level,
        f"{name} · {total_gb} GB · 驱动 {parts[2] if len(parts) > 2 else '?'}",
        "" if level == "ok" else f"显存至少 {min_gb} GB；小于这个值跑不了 1088p",
    )
    rep.platform["gpu_name"] = name
    rep.platform["vram_gb"] = total_gb


def check_memory(rep: Report, min_gb: float = 24.0) -> None:
    """主机内存：tela 的权重驻留靠它。8 GB 机器上会退化到 NVMe 流式。"""
    mem_gb = 0.0
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text().splitlines():
                if line.startswith("MemTotal:"):
                    mem_gb = round(int(line.split()[1]) / 1024 / 1024, 1)
                    break
    except OSError:
        pass
    if mem_gb == 0.0:
        rep.add("主机内存", "warn", "读不到 /proc/meminfo（非 Linux？）", "手工确认内存 ≥ 32 GB")
        return
    # 19.4 GB 权重 + 系统占用。低于 24 GB 会开始流式读盘，每镜多几十秒。
    level = "ok" if mem_gb >= 32 else ("warn" if mem_gb >= 24 else "blocker")
    rep.add(
        "主机内存",
        level,
        f"{mem_gb} GB",
        "" if level == "ok" else "权重 19.4 GB 需常驻；低于 24 GB 每镜会多几十秒流式开销",
    )
    rep.platform["ram_gb"] = mem_gb


def check_tela(rep: Report) -> None:
    home = Path(os.environ.get("TELA_HOME") or ("D:/tools/tela" if os.name == "nt" else "/opt/tela"))
    exe_name = "tela.exe" if os.name == "nt" else "tela"
    exe = Path(os.environ.get("TELA_EXE") or (home / "bin" / exe_name))
    if not exe.exists():
        rep.add(
            "tela 二进制",
            "blocker",
            f"找不到 {exe}",
            "从 sfumato-ai/tela Releases 下载 linux-x86_64-cu128 包解压到 /opt/tela",
        )
    else:
        code, out = _run([str(exe), "--version"])
        rep.add(
            "tela 二进制",
            "ok" if code == 0 else "warn",
            out.strip().splitlines()[0] if out.strip() else str(exe),
            "" if code == 0 else "二进制存在但 --version 失败，检查依赖库与执行权限",
        )

    preset_name = os.environ.get("TELA_PRESET") or "onedrama"
    preset_file = home / "presets" / f"{preset_name}.txt"
    if preset_file.exists():
        body = preset_file.read_text(encoding="utf-8", errors="ignore")
        missing = [k for k in ("checkpoint", "lora", "knots", "spark") if k not in body]
        if missing:
            rep.add(
                "tela preset",
                "warn",
                f"{preset_file.name} 缺关键项：{', '.join(missing)}",
                "至少写 checkpoint / lora / knots / spark=on 四行（spark 无 CLI 开关）",
            )
        else:
            rep.add("tela preset", "ok", preset_file.name)
    else:
        rep.add(
            "tela preset",
            "blocker",
            f"缺少 {preset_file}",
            "新建 preset 文件：checkpoint/lora/knots 之外必须有 spark=on",
        )


def check_tela_models(rep: Report) -> None:
    root = Path(
        os.environ.get("TELA_MODELS")
        or ("D:/tools/tela/models" if os.name == "nt" else "/data/tela/models")
    )
    if not root.exists():
        rep.add("tela 权重目录", "blocker", f"{root} 不存在", "挂载模型盘或改 TELA_MODELS")
        return

    missing: list[str] = []
    for rel, min_gb in TELA_REQUIRED.items():
        path = root / rel
        if not path.exists():
            missing.append(rel)
            continue
        size_gb = path.stat().st_size / 1e9
        if size_gb < min_gb:
            rep.add(
                rel,
                "blocker",
                f"文件只有 {size_gb:.2f} GB（预期 ≥ {min_gb} GB），可能下载不完整",
                "重新下载该权重并核对大小",
            )
    if not _find_existing(root, LORA_NAMES):
        missing.append("loras/minimax_h3_fl2v_turbo_8step_*.safetensors")

    if missing:
        rep.add(
            "tela 权重",
            "blocker",
            f"缺 {len(missing)} 个：{', '.join(missing)}",
            "见 docs/DEPLOY_XGPU_LINUX.md 的权重清单",
        )
    else:
        rep.add("tela 权重", "ok", f"{len(TELA_REQUIRED)} 个必需件齐全")


def check_disk(rep: Report, work_root: Path, need_gb: float = 50.0) -> None:
    free = _gb(work_root if work_root.exists() else work_root.parent)
    if free < 0:
        rep.add("磁盘", "warn", f"无法读取 {work_root} 的容量", "确认目录已挂载")
        return
    level = "ok" if free >= need_gb else ("warn" if free >= need_gb / 2 else "blocker")
    rep.add(
        "磁盘",
        level,
        f"{work_root} 可用 {free} GB（建议 ≥ {need_gb} GB）",
        "" if level == "ok" else "120 分钟长篇的中间产物约 24 GB，另需留余量",
    )
    rep.platform["disk_free_gb"] = free


def check_writable(rep: Report, work_root: Path) -> None:
    probe = work_root if work_root.exists() else work_root.parent
    if not probe.exists():
        rep.add("工作区", "blocker", f"{probe} 不存在", "mkdir -p 后重跑")
        return
    try:
        probe.resolve().iterdir()
    except OSError as exc:
        rep.add("工作区", "blocker", f"无法访问 {probe}: {exc}", "检查挂载与权限")
        return
    if os.access(str(probe), os.W_OK):
        rep.add("工作区", "ok", f"{probe} 可写")
    else:
        rep.add("工作区", "blocker", f"{probe} 不可写", "chown/chmod 给运行用户")


def check_llm_key(rep: Report) -> None:
    key = os.environ.get("LLM_API_KEY", "").strip()
    if key:
        rep.add("LLM 凭据", "ok", f"已配置（{len(key)} 字符）")
    else:
        rep.add(
            "LLM 凭据",
            "warn",
            "未设置 LLM_API_KEY，analyze / 对白归属 会失败",
            "export LLM_API_KEY=... ；仅跑已有项目时可忽略",
        )


def check_ports(rep: Report) -> None:
    import socket

    for port, why in ((8765, "工作台"), (9880, "IndexTTS")):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.4)
            in_use = sock.connect_ex(("127.0.0.1", port)) == 0
        rep.add(
            f"端口 {port}",
            "info" if in_use else "ok",
            "已被占用" if in_use else "空闲",
            "" if not in_use else f"{why} 已在运行，或换个端口启动",
        )


def check_code(rep: Report, project_root: Path) -> None:
    """代码自身完整性：能不能 import、web 页面在不在。"""
    if not (project_root / "autodrama").exists():
        rep.add("代码", "blocker", f"{project_root} 不像项目根（缺 autodrama/）", "检查解压位置")
        return
    sys.path.insert(0, str(project_root))
    try:
        import autodrama.services.production as production  # noqa: F401
        import autodrama.api.app  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - 自检要报出原因，不是抛栈
        rep.add(
            "代码",
            "blocker",
            f"import 失败：{type(exc).__name__}: {exc}",
            "pip install -r requirements.txt 后重试",
        )
        return
    web = project_root / "web" / "studio.html"
    rep.add(
        "代码",
        "ok" if web.exists() else "warn",
        "import 通过" + ("，操作端页面存在" if web.exists() else "，但缺 web/studio.html"),
        "" if web.exists() else "前端页面缺失，只能走 API",
    )


# ---------------------------------------------------------------------- 主流程


def main() -> int:
    parser = argparse.ArgumentParser(description="ONEDRAMA 部署前自检（只读）")
    default_work = os.environ.get("ONEDRAMA_WORK") or (
        "D:/编程/ONEDRAMA/work" if os.name == "nt" else "/data/onedrama/work"
    )
    parser.add_argument("--work", default=default_work)
    parser.add_argument("--models", default=os.environ.get("ONEDRAMA_MODELS") or "")
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--min-disk", type=float, default=50.0, help="工作区最低可用磁盘（GB）")
    args = parser.parse_args()

    rep = Report()
    work_root = Path(args.work)
    rep.platform = {
        "os": os.name,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
    }

    check_python(rep)
    check_code(rep, Path(args.project_root))
    check_ffmpeg(rep)
    check_fonts(rep)
    check_gpu(rep)
    check_memory(rep)
    check_tela(rep)
    check_tela_models(rep)
    check_writable(rep, work_root)
    check_disk(rep, work_root, args.min_disk)
    check_llm_key(rep)
    check_ports(rep)

    if args.json:
        print(
            json.dumps(
                {
                    "worst": rep.worst,
                    "ok": not rep.blockers,
                    "platform": rep.platform,
                    "checks": [asdict(c) for c in rep.checks],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        icon = {"ok": "✅", "info": "ℹ️ ", "warn": "⚠️ ", "blocker": "⛔"}
        width = max((len(c.name) for c in rep.checks), default=8)
        print(f"ONEDRAMA 部署自检 · {rep.platform.get('gpu_name', '?')} "
              f"· {rep.platform.get('vram_gb', '?')} GB 显存 · {rep.platform.get('ram_gb', '?')} GB 内存\n")
        for check in rep.checks:
            print(f"{icon[check.level]} {check.name:<{width}}  {check.detail}")
            if check.fix and check.level in ("warn", "blocker"):
                print(f"   {' ' * width}  → {check.fix}")
        print()
        if rep.blockers:
            print(f"⛔ {len(rep.blockers)} 项阻断，先修完再开跑。")
        else:
            print("✅ 没有阻断项，可以开跑。")
            warns = [c for c in rep.checks if c.level == "warn"]
            if warns:
                print(f"   有 {len(warns)} 项提醒，不阻断但会影响体验/性能。")

    return 1 if rep.blockers else 0


if __name__ == "__main__":
    sys.exit(main())
