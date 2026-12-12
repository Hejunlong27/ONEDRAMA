"""IndexTTS-2.5 权重部署脚本。

用法：
    ./.venv/Scripts/python.exe scripts/deploy_indextts.py            # 检查环境 + 下载
    ./.venv/Scripts/python.exe scripts/deploy_indextts.py --check    # 只检查，不下载

设计要点：
1. **断点续传** —— 通过 curl `-C -` 实现，5.5GB 下载中断后不必从头开始
2. **逐文件校验** —— 落盘大小与 ModelScope 元数据比对，避免半截文件被当成成功
3. **不臆造额外步骤** —— 官方仓库/依赖的安装指令在此**不自动执行**，
   由人工确认后再跑（避免脚本擅自装包污染环境）
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

MODEL_ID = "IndexTeam/IndexTTS-2.5"
REVISION = "master"
TARGET = Path("D:/整合包/INDEXTTS-2.5")
API = f"https://www.modelscope.cn/api/v1/models/{MODEL_ID}/repo/files"
FILE_API = f"https://www.modelscope.cn/api/v1/models/{MODEL_ID}/repo"

#: 预计总大小（来自 ModelScope 元数据，用于磁盘空间检查）
EXPECTED_BYTES = 5_490_000_000


def fetch_file_list() -> list[dict]:
    url = f"{API}?Revision={REVISION}&Recursive=true"
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    files = (data.get("Data") or {}).get("Files") or []
    return [f for f in files if (f.get("Size") or 0) > 0]


def check_environment(target: Path) -> dict:
    report: dict = {"target": str(target), "ok": True, "issues": [], "info": {}}

    usage = shutil.disk_usage(target.parent if target.parent.exists() else Path("D:/"))
    report["info"]["disk_free_gb"] = round(usage.free / 1e9, 2)
    report["info"]["disk_required_gb"] = round(EXPECTED_BYTES / 1e9, 2)
    if usage.free < EXPECTED_BYTES * 1.2:
        report["ok"] = False
        report["issues"].append(
            f"磁盘空间不足：需要约 {EXPECTED_BYTES/1e9:.1f} GB（含余量），"
            f"当前可用 {usage.free/1e9:.1f} GB"
        )

    if shutil.which("curl") is None:
        report["ok"] = False
        report["issues"].append("curl 不可用 —— 断点续传依赖它")

    # GPU 检测
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            report["info"]["gpu"] = proc.stdout.strip()
            mem = 0
            for part in proc.stdout.split(","):
                if "MiB" in part:
                    try:
                        mem = int(part.strip().split()[0])
                    except ValueError:
                        pass
            if mem and mem < 6000:
                report["issues"].append(
                    f"显存 {mem} MiB 低于社区验证的 6GB 下限，长句可能 OOM"
                )
        else:
            report["issues"].append("nvidia-smi 无输出，无法确认 GPU")
    except FileNotFoundError:
        report["ok"] = False
        report["issues"].append("nvidia-smi 不可用 —— 无法确认 GPU 环境")
    except subprocess.TimeoutExpired:
        report["issues"].append("nvidia-smi 超时")

    if not target.exists():
        report["info"]["target_state"] = "不存在（将创建）"
    else:
        existing = list(target.rglob("*"))
        report["info"]["target_state"] = f"已存在，{len(existing)} 个条目"
    return report


def download(target: Path, *, dry_run: bool = False) -> dict:
    files = fetch_file_list()
    target.mkdir(parents=True, exist_ok=True)

    total = sum(f["Size"] for f in files)
    print(f"  共 {len(files)} 个文件，{total/1e9:.2f} GB")

    result = {"files": [], "downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
    for i, f in enumerate(files, start=1):
        rel = f["Path"]
        size = f["Size"]
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)

        if dest.exists() and dest.stat().st_size == size:
            result["skipped"] += 1
            result["bytes"] += size
            print(f"  [{i}/{len(files)}] 已完整，跳过  {rel}")
            continue

        url = f"{FILE_API}?Revision={REVISION}&FilePath={rel}"
        print(f"  [{i}/{len(files)}] {size/1e6:8.1f} MB  {rel}")
        if dry_run:
            continue

        cmd = ["curl", "-L", "--fail", "--retry", "5", "--retry-delay", "3",
               "-C", "-", "-o", str(dest), url]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            result["failed"] += 1
            result["files"].append({"path": rel, "ok": False, "error": proc.stderr[-200:]})
            print(f"      ❌ 失败: {proc.stderr.strip()[:160]}")
            continue

        actual = dest.stat().st_size if dest.exists() else 0
        if actual != size:
            result["failed"] += 1
            result["files"].append(
                {"path": rel, "ok": False, "error": f"size mismatch {actual} != {size}"}
            )
            print(f"      ❌ 大小不符: {actual} != {size}")
            continue

        result["downloaded"] += 1
        result["bytes"] += actual
        result["files"].append({"path": rel, "ok": True, "size": actual})

    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查环境，不下载")
    ap.add_argument("--target", default=str(TARGET))
    args = ap.parse_args()

    target = Path(args.target)

    print("=" * 70)
    print("IndexTTS-2.5 部署")
    print("=" * 70)

    print("\n[1/2] 环境检查")
    env = check_environment(target)
    print(json.dumps(env, ensure_ascii=False, indent=2))
    if not env["ok"]:
        print("\n❌ 环境检查未通过，请先解决上述问题")
        return 1

    if args.check:
        print("\n仅检查模式，未下载。")
        return 0

    print("\n[2/2] 下载权重（支持断点续传，可重复执行）")
    res = download(target)
    print(
        f"\n  下载 {res['downloaded']} · 跳过 {res['skipped']} · 失败 {res['failed']}"
        f" · 累计 {res['bytes']/1e9:.2f} GB"
    )
    if res["failed"]:
        print("\n⚠️ 存在失败文件 —— 重新执行本脚本会自动续传")
        return 2

    print(f"\n✅ 权重就绪: {target}")
    print("\n后续步骤（需人工确认后执行）：")
    print("  1. 拉取官方推理代码：git clone https://github.com/index-tts/index-tts")
    print("  2. 安装依赖（注意 CUDA 12.8+，官方 README 为准）")
    print("  3. 启动推理服务，然后用 autodrama 的 IndexTTS25Provider 指向它")
    print("\n⚠️ 许可提醒：bilibili 模型使用许可。月活>1亿 或 年营收>10亿元")
    print("   的主体需另行书面授权；禁止医疗、自动驾驶等高风险场景。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
