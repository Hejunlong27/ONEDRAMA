"""多景别参考图方案验证。

## 问题链条（2026-10-18 实测）

1. i2i 主路径 → **构图照抄参考图**，全片"同一张画、只换背景"
2. 改 t2i 主路径 → 角色保真不够，13 镜的 t2i 全部质检不通过，被迫回退 i2i
   （质检 27 次调用：通过 13、失败 14 —— 13 次失败全是 t2i 那轮）

## 本方案

**参考图决定构图，角色一致性照样由 i2i 保证 —— 只要按景别给对应的参考图。**

    准备 N 张角色参考图：特写 / 近景半身 / 中景半身 / 全景全身 / 侧面
    每个镜头按 shot_size 选最匹配的那张做 i2i
    → 构图跟着参考图变，角色仍由 i2i 锁住

本脚本先验证"能不能造出不同景别且角色一致的参考图"。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/base_variants_test.py
"""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core.config import Settings
from autodrama.providers.image.dreamina import DreaminaImageProvider
from autodrama.services.image_qc import ImageQC
from autodrama.services.style_library import load_library

OUT = Path("C:/idx-basevar")
STYLE = "cel-shading"

APPEARANCE = (
    "苏砚：二十岁出头女性，灰棕色短发及肩，左耳佩戴骨传导助听器，"
    "身穿深灰工装马甲内搭白衬衫，戴灰白防静电手套，右眉尾有一道旧烫痕"
)
LOC = "市井影像遗产中心地下B3胶片暗房，安全灯深红与琥珀双频，背景胶片架"

#: 景别 → 参考图的构图要求
VARIANTS = [
    ("大特写", "脸部大特写，画面只到眉眼与鼻梁，左耳助听器清晰可见，浅灰纯色背景"),
    ("近景", "近景半身像，胸部以上，正面，浅灰纯色背景"),
    ("中景", "中景半身像，腰部以上，微侧身，浅灰纯色背景"),
    ("全景", "全身站姿，从头到脚完整入画，双手自然垂放，浅灰纯色背景"),
]


def main() -> int:
    s = Settings()
    if not s.llm_api_key:
        print("❌ 缺 LLM_API_KEY")
        return 1
    qc = ImageQC(s.llm_base_url, s.llm_api_key.get_secret_value())
    style_text = load_library().get(STYLE).prompt("zh")[0]
    img = DreaminaImageProvider(resolution_type="2k")
    OUT.mkdir(parents=True, exist_ok=True)
    print(f"即梦余额: {img.credit()}")

    print(f"\n=== 生成 {len(VARIANTS)} 张不同景别的角色参考图 ===")
    t0 = time.time()
    made: dict[str, dict] = {}

    def make(item):
        name, framing = item
        prompt = (
            f"{style_text}。角色定妆参考图。{APPEARANCE}。"
            f"{framing}。中性柔和打光，五官清晰可辨，无文字水印。"
        )
        r = img.generate(prompt, OUT / name, tag=f"base_{name}", poll_seconds=600)
        return name, framing, r

    with ThreadPoolExecutor(max_workers=4) as ex:
        for f in as_completed([ex.submit(make, it) for it in VARIANTS]):
            name, framing, r = f.result()
            paths = [str(p) for p in (r.images or [])]
            made[name] = {"framing": framing, "ok": r.ok, "images": paths,
                          "elapsed": r.elapsed, "error": r.error}
            print(f"  {'✅' if r.ok else '❌'} {name:4} {r.elapsed:5.1f}s")
    print(f"  墙钟 {time.time()-t0:.1f}s")

    print("\n=== 质检（外观一致性）===")
    for name, info in made.items():
        if not info["images"]:
            continue
        v = qc.check_character(Path(info["images"][0]), APPEARANCE)
        info["qc_passed"] = v.passed
        info["qc_reason"] = (v.reason or v.error or "")[:110]
        print(f"  {'✅' if v.passed else '⚠️'} {name:4} {info['qc_reason'][:100]}")

    # ---------------------------------------------------------- 用参考图出镜头
    print("\n=== 按景别选参考图做 i2i（看构图是否真的变了）===")
    picks = [
        ("特写", "低角度", "她捏着胶片盒边缘，指尖发抖", "大特写"),
        ("近景", "俯视", "她仰头望向天花板", "近景"),
        ("中景", "过肩", "陈守业站在她身后，背光", "中景"),
        ("全景", "平视", "两人分立暗房两端", "全景"),
    ]
    shots_dir = OUT / "shots"
    t1 = time.time()

    def shoot(item):
        size, cam, visual, ref_key = item
        ref = made.get(ref_key, {}).get("images") or []
        if not ref:
            return size, None
        prompt = (
            f"{LOC}。角色：{APPEARANCE}（严格保持外观特征不变）。"
            f"画面内容：{visual}。景别为{size}，{cam}视角。"
            "必须按指定景别重新构图，不要沿用参考图的取景范围；"
            "只保持角色的脸型、发型、发色、五官、服装与标志性特征不变。"
            "构图完整，画面干净，无文字水印。"
        )
        r = img.edit(prompt, [Path(ref[0])], shots_dir,
                     tag=f"sh_{size}", poll_seconds=600)
        return size, r

    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for f in as_completed([ex.submit(shoot, p) for p in picks]):
            size, r = f.result()
            if r is None:
                print(f"  ❌ {size} 无参考图")
                continue
            v = qc.check_character(Path(r.images[0]), APPEARANCE) if r.images else None
            results[size] = {
                "ok": r.ok, "elapsed": r.elapsed,
                "images": [str(p) for p in (r.images or [])],
                "qc_passed": bool(v and v.passed),
                "qc_reason": (v.reason or v.error or "")[:110] if v else "",
            }
            print(f"  {'✅' if r.ok else '❌'} {size:4} {r.elapsed:5.1f}s  "
                  f"质检{'✓' if (v and v.passed) else '✗'}  {results[size]['qc_reason'][:70]}")
    print(f"  墙钟 {time.time()-t1:.1f}s")

    (OUT / "report.json").write_text(
        json.dumps({"variants": made, "shots": results},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告: {OUT / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
