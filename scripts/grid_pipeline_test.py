"""宫格 + 自动质检 完整链路验证。

验证 boss 提的两个思路：
  1. 能否并发 / 批量提交  →  已实测：并发 2 提速 2 倍、并发 4 提速 3 倍
  2. 能否用多宫格 + 裁剪省时间  →  本脚本验证并量化

同时验证 **全自动质检**（替代人工校对）。

运行：
  ./.venv/Scripts/python.exe scripts/grid_pipeline_test.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autodrama.core.config import Settings  # noqa: E402
from autodrama.providers.image.dreamina import DreaminaImageProvider  # noqa: E402
from autodrama.services.grid_split import split_grid  # noqa: E402
from autodrama.services.image_qc import ImageQC, qc_with_retry  # noqa: E402
from autodrama.services.style_library import load_library  # noqa: E402

OUT = Path("C:/idx-grid")
STYLE_KEY = "cel-shading"
CHARACTER = (
    "女性，20岁左右，黑色齐肩直发带齐刘海，右眼是淡青色机械义眼，"
    "左眉一道浅疤，身穿深灰色工装外套内搭白衬衫"
)
SHOTS = [
    "蹲在铁皮箱前整理散落的胶片",
    "抬手触碰垂下的竹帘，微微回眸",
    "低头检视手中举起的胶片卷",
    "侧身站在门口，望向走廊深处",
]


def _title(t: str) -> None:
    print(f"\n{'='*74}\n{t}\n{'='*74}", flush=True)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    s = Settings()
    if not s.llm_api_key:
        print("❌ 缺少 LLM_API_KEY")
        return 1
    key = s.llm_api_key.get_secret_value()

    lib = load_library()
    style_text = lib.get(STYLE_KEY).prompt("zh")[0]
    img = DreaminaImageProvider(resolution_type="2k")
    img4k = DreaminaImageProvider(resolution_type="4k")
    qc = ImageQC(s.llm_base_url, key)

    print(f"provider {img.name}  余额={img.credit()}")
    print(f"画风 {lib.get(STYLE_KEY).label}   质检模型 {qc.model}")

    report: dict = {"character": {}, "grid": {}, "compare": {}}
    t_all = time.time()

    # ------------------------------------------------------------------ 1. 基准图 + 自动质检
    _title("1. 角色基准图 + 自动质检（替代人工校对）")

    def gen_base():
        return img.generate(
            f"{style_text}，{CHARACTER}。半身正面像，中性柔和打光，"
            "浅灰纯色背景，构图完整，无文字水印。",
            OUT / "character", tag="char_base", poll_seconds=420,
        )

    t0 = time.time()
    base_res, base_verdict, base_log = qc_with_retry(
        gen_base, qc, kind="character", spec=CHARACTER, max_attempts=3
    )
    base_elapsed = time.time() - t0
    print(f"  生成+质检耗时 {base_elapsed:.1f}s   尝试 {len(base_log)} 次")
    for e in base_log:
        print(f"    attempt{e['attempt']}: passed={e.get('passed')} {str(e.get('reason'))[:60]}")
    print(f"  判定字段: {json.dumps({k: v for k, v in base_verdict.checks.items() if k != 'reason'}, ensure_ascii=False)[:220]}")
    report["character"] = {
        "elapsed": round(base_elapsed, 1), "attempts": len(base_log),
        "passed": base_verdict.passed, "checks": base_verdict.checks,
        "log": base_log,
    }
    base_image = (base_res.images or [None])[0] if base_res and base_res.ok else None
    if not base_image:
        print("  ❌ 基准图未产出，中止")
        return 2
    print(f"  基准图: {base_image}")

    # ------------------------------------------------------------------ 2. 4K 宫格
    _title("2. 4K 2×2 宫格出图（4 个镜头一次搞定）")
    t0 = time.time()
    grid_res = img4k.generate_grid(
        SHOTS, OUT / "grid", style_text=style_text,
        character_desc=CHARACTER, tag="grid4k", poll_seconds=900,
    )
    grid_elapsed = time.time() - t0
    print(f"  {'✅' if grid_res.ok else '❌'} 耗时 {grid_elapsed:.1f}s  "
          f"{grid_res.resolutions}  delta={grid_res.credit_delta}")
    if not grid_res.ok:
        print(f"  错误: {grid_res.error}")
        return 3
    grid_img = grid_res.images[0]

    # ---- 宫格质检
    v_grid = qc.check_grid(grid_img, expected_cells=4)
    print(f"  宫格质检: {'✅ 通过' if v_grid.passed else '⚠️ 不通过'}  {v_grid.reason[:70]}")
    print(f"    checks: {json.dumps({k: v for k, v in v_grid.checks.items() if k != 'reason'}, ensure_ascii=False)[:240]}")

    # ------------------------------------------------------------------ 3. 裁切
    _title("3. 裁切为 4 张独立分镜（目标 1920×1080）")
    t0 = time.time()
    sp = split_grid(
        grid_img, OUT / "cells", grid="2x2", inset_px=12,
        tag="shot", width=1920, height=1080,
    )
    split_elapsed = time.time() - t0
    print(f"  {'✅' if sp.ok else '❌'} 耗时 {split_elapsed:.1f}s  "
          f"源图 {sp.source_size[0]}×{sp.source_size[1]}")
    if not sp.ok:
        print(f"  错误: {sp.error}")
        return 4
    for c in sp.cells:
        print(f"    cell{c.index}  ({c.row},{c.col})  {c.width}×{c.height}  {c.path.name}")

    # ---- 逐格质检
    print("\n  逐格质检：")
    cell_verdicts = []
    for c in sp.cells:
        v = qc.check_character(c.path, CHARACTER)
        cell_verdicts.append({"cell": c.index, **v.to_dict()})
        print(f"    cell{c.index}: {'✅' if v.passed else '⚠️'}  {v.reason[:56]}")
    report["grid"] = {
        "elapsed": round(grid_elapsed, 1), "split_elapsed": round(split_elapsed, 1),
        "grid_passed": v_grid.passed, "grid_checks": v_grid.checks,
        "cells": [c.path.name for c in sp.cells],
        "cell_verdicts": cell_verdicts,
    }

    # ------------------------------------------------------------------ 4. 效率对比
    _title("4. 效率对比（4 个镜头）")
    total_qc = base_verdict.tokens + v_grid.tokens + sum(x["tokens"] for x in cell_verdicts)
    report["compare"] = {
        "grid_total_seconds": round(grid_elapsed + split_elapsed, 1),
        "baseline_serial_i2i_4shots": 160.0,
        "baseline_concurrent4_i2i": 39.4,
        "qc_tokens": total_qc,
        "wall_total_seconds": round(time.time() - t_all, 1),
    }
    print(f"  宫格方案（出图+裁切）      : {grid_elapsed + split_elapsed:6.1f}s  → 4 个镜头")
    print(f"  对照：串行 4 次 i2i         : ~160.0s")
    print(f"  对照：并发 4 次 i2i         :  ~39.4s")
    print(f"  全自动质检 token 消耗       : {total_qc}")
    print(f"  本次全流程墙钟              : {time.time() - t_all:.1f}s")
    print(f"\n  质检汇总: {json.dumps(qc.summary(), ensure_ascii=False)}")

    (OUT / "grid_pipeline_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n  报告: {OUT / 'grid_pipeline_report.json'}")
    print(f"  产物: {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
