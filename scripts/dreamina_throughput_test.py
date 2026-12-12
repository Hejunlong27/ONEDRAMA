"""吞吐实验：即梦 4.0 并发提交 & 多图批量。

boss 两个假设需要实测验证，不能凭猜：
  A. **能否同时发多个任务** —— 并发能否真的缩短总耗时
  B. **多宫格能否省时间** —— `--generate_num=N` 出一张 N 格图再裁

同时测「并发 + 多图」的组合，找出最快的方案。

⚠️ 只跑 4.0（provider 白名单）。积分实测为 0，但仍逐任务记录审计。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autodrama.providers.image.dreamina import DreaminaImageProvider  # noqa: E402

OUT = Path("C:/idx-img/throughput")
CLI = Path("C:/Users/15274/bin/dreamina.exe")
REF = Path("C:/idx-img/dreamina/dreamina_4_0_00.png")

BASE = (
    "日式赛璐璐动画风格。女性角色，黑色及肩直发，右眼淡青色机械义眼，左眉浅疤，"
    "深灰工装外套内搭白衬衫。半身像，浅灰纯色背景，画面干净，无文字水印。"
)


def _title(t: str) -> None:
    print(f"\n{'='*74}\n{t}\n{'='*74}", flush=True)


def submit_once(idx: int, *, mode: str) -> dict:
    """起一个独立 CLI 进程提交一次任务（真正并发）。"""
    if mode == "t2i":
        args = [
            "text2image",
            f"--prompt={BASE}（变体 {idx}：改变轻微表情与视线方向）",
            "--model_version=4.0", "--resolution_type=2k", "--ratio=16:9",
            "--generate_num=1", "--poll=600",
        ]
    else:  # i2i
        args = [
            "image2image", f"--images={REF}",
            f"--prompt={BASE}（变体 {idx}：改为第 {idx} 号场景，保持角色不变）",
            "--model_version=4.0", "--resolution_type=2k", "--ratio=16:9",
            "--generate_num=1", "--poll=600",
        ]
    t0 = time.time()
    try:
        p = subprocess.run(
            [str(CLI), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=900,
        )
    except subprocess.TimeoutExpired:
        return {"idx": idx, "ok": False, "elapsed": time.time() - t0, "error": "timeout"}
    el = time.time() - t0
    try:
        data = json.loads(p.stdout)
        st = str(data.get("gen_status") or "")
        return {"idx": idx, "ok": st == "success", "status": st,
                "submit_id": data.get("submit_id"), "elapsed": round(el, 2)}
    except Exception as exc:  # noqa: BLE001
        return {"idx": idx, "ok": False, "elapsed": round(el, 2),
                "error": f"{type(exc).__name__}: {p.stdout[:120]} {p.stderr[:120]}"}


def experiment(label: str, n: int, workers: int, mode: str = "t2i") -> dict:
    print(f"\n--- {label}: {n} 个任务 / 并发 {workers} ---", flush=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda i: submit_once(i, mode=mode), range(1, n + 1)))
    wall = time.time() - t0
    ok = sum(1 for r in results if r["ok"])
    per = sum(r.get("elapsed", 0) for r in results) / max(1, len(results))
    print(f"  成功率 {ok}/{n}   墙钟 {wall:.1f}s   单任务均值 {per:.1f}s")
    for r in results:
        mark = "✅" if r["ok"] else "❌"
        print(f"    {mark} #{r['idx']:<2} {r.get('elapsed', 0):6.1f}s  {r.get('status', r.get('error',''))[:50]}")
    return {"label": label, "n": n, "workers": workers, "mode": mode,
            "wall_seconds": round(wall, 1), "ok": ok, "per_task_avg": round(per, 1),
            "results": results}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    p = DreaminaImageProvider()
    print(f"provider {p.name}  就绪={p.health()['ready']}  余额={p.credit()}")

    report: list[dict] = []

    # --- A. 串行基线（2 个任务）
    report.append(experiment("A1 串行基线（2 任务）", 2, 1))

    # --- B. 并发 2
    report.append(experiment("A2 并发 2", 2, 2))

    # --- C. 并发 4
    report.append(experiment("A3 并发 4", 4, 4))

    # --- D. i2i 并发 3（真实使用场景）
    report.append(experiment("A4 i2i 并发 3", 3, 3, mode="i2i"))

    (OUT / "throughput.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    _title("汇总")
    for r in report:
        print(f"  {r['label']:24} n={r['n']} w={r['workers']}  "
              f"墙钟 {r['wall_seconds']:7.1f}s  成功 {r['ok']}/{r['n']}  "
              f"均值 {r['per_task_avg']:5.1f}s")
    print(f"\n  报告: {OUT / 'throughput.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
