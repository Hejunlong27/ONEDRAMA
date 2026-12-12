"""即梦 4.0 稳定性验证：跨画风的人物一致性与场景一致性。

## 测什么

漫剧的真正难点不是"能不能出图"，而是**同一个角色在不同画风/不同镜头下还算不算同一个人**。
本脚本用四组实验量化这件事：

  A. 基准角色图      —— 用固定描述锚定一个角色
  B. 画风迁移        —— 同一角色图 × 4 种画风，看人物特征是否还在
  C. 链式漂移        —— 基准图连续 i2i 3 次，看特征是否逐代衰减（漫剧会连续复用上一镜产物）
  D. 场景一致性      —— 同一场景描述 × 2 种画风

## 约束

只跑即梦 4.0（白名单在 provider 里硬编码）。积分实测为 0。

运行：
  ./.venv/Scripts/python.exe scripts/dreamina_style_stability.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autodrama.providers.image.dreamina import DreaminaImageProvider  # noqa: E402

OUT = Path("C:/idx-img/style_test")

#: 角色锚定描述 —— 每次都要一字不差地重复，否则测的就不是一致性了
CHARACTER = (
    "女性角色，20岁左右，黑色及肩直发，右眼是淡青色机械义眼，左眉有一道浅疤，"
    "身穿深灰色工装外套内搭白色衬衫，气质沉静冷峻"
)
LOCK = "严格保持同一角色的脸型、发型、瞳色、疤痕位置、服装样式与配色不变，只改变画风"

#: 画风迁移矩阵
STYLES: list[tuple[str, str]] = [
    ("anime", "改为日系动漫赛璐璐风格，干净的线稿与平涂上色"),
    ("watercolor", "改为水彩插画风格，纸纹质感，柔和晕染"),
    ("cyberpunk", "改为赛博朋克风格，霓虹光效，高对比冷色调"),
    ("inkwash", "改为中国水墨风格，墨色浓淡，留白意境"),
]

SCENE = (
    "老式胶片修复站的天井，铁皮工具箱靠墙，竹帘半垂，"
    "天花板有一块明瓦透光，地面是水泥与旧木料"
)
SCENE_LOCK = "严格保持同一空间结构与道具位置不变，只改变画风"


def _title(t: str) -> None:
    print(f"\n{'='*74}\n{t}\n{'='*74}")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    p = DreaminaImageProvider()
    h = p.health()
    print(f"provider: {h['provider']}  就绪={h['ready']}  余额={h.get('credit')}")

    results: dict[str, list] = {"character_base": [], "style_transfer": [],
                                "chain_drift": [], "scene": []}
    c0 = p.credit()

    # ------------------------------------------------------------------ A. 基准角色
    _title("A. 基准角色图（t2i）")
    base = p.generate(
        f"{CHARACTER}。半身正面像，中性柔和打光，浅灰纯色背景，写实摄影风格，"
        "五官清晰可辨，无文字水印。",
        OUT / "A_base", tag="char_base", poll_seconds=420,
    )
    print(json.dumps(base.to_dict(), ensure_ascii=False, indent=2))
    if not base.ok:
        print("❌ 基准图生成失败，中止")
        return 1
    base_img = base.images[0]
    results["character_base"].append(base.to_dict())

    # ------------------------------------------------------------------ B. 画风迁移
    _title("B. 画风迁移（同一角色图 × 4 种画风）")
    for key, style in STYLES:
        r = p.edit(
            f"{style}。{LOCK}。{CHARACTER}。半身正面像，浅灰纯色背景，无文字水印。",
            [base_img], OUT / f"B_{key}", tag=f"style_{key}", poll_seconds=420,
        )
        print(f"  {'✅' if r.ok else '❌'} {key:12} {r.elapsed:5.1f}s  "
              f"{r.resolutions}  delta={r.credit_delta}")
        results["style_transfer"].append({"style": key, **r.to_dict()})

    # ------------------------------------------------------------------ C. 链式漂移
    _title("C. 链式漂移（基准连续 i2i 3 代）")
    cur = base_img
    for gen in range(1, 4):
        r = p.edit(
            f"保持画面内容与角色外观完全不变，仅做极轻微的清晰度提升与光照统一处理。"
            f"{LOCK}。{CHARACTER}。半身正面像，浅灰纯色背景。",
            [str(cur)], OUT / f"C_gen{gen}", tag=f"chain_gen{gen}", poll_seconds=420,
        )
        print(f"  {'✅' if r.ok else '❌'} 第 {gen} 代  {r.elapsed:5.1f}s  delta={r.credit_delta}")
        results["chain_drift"].append({"generation": gen, **r.to_dict()})
        if r.ok:
            cur = r.images[0]

    # ------------------------------------------------------------------ D. 场景一致性
    _title("D. 场景一致性（同一场景 × 2 种画风）")
    scene_base = p.generate(
        f"{SCENE}。空镜，无人物，自然光，写实摄影风格，无文字水印。",
        OUT / "D_base", tag="scene_base", poll_seconds=420,
    )
    print(f"  场景基准: {'✅' if scene_base.ok else '❌'} {scene_base.elapsed:.1f}s")
    results["scene"].append({"role": "base", **scene_base.to_dict()})

    if scene_base.ok:
        for key, style in STYLES[:2]:
            r = p.edit(
                f"{style}。{SCENE_LOCK}。{SCENE}。空镜，无人物，无文字水印。",
                [str(scene_base.images[0])], OUT / f"D_{key}",
                tag=f"scene_{key}", poll_seconds=420,
            )
            print(f"  {'✅' if r.ok else '❌'} 场景→{key:12} {r.elapsed:5.1f}s  delta={r.credit_delta}")
            results["scene"].append({"style": key, **r.to_dict()})

    # ------------------------------------------------------------------ 汇总
    _title("汇总")
    c1 = p.credit()
    total = 0
    for k, v in results.items():
        n = len(v)
        ok = sum(1 for x in v if x.get("ok"))
        total += n
        print(f"  {k:18} {ok}/{n} 成功")

    print(f"\n  总调用 {total} 次")
    print(f"  积分 {c0} → {c1}  (delta={c1-c0 if c0 is not None and c1 is not None else '?'})")
    p.dump_audit(OUT / "audit.json")
    (OUT / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n  产物: {OUT}")
    print(f"  结果: {OUT / 'results.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
