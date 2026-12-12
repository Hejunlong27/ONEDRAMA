"""t2i vs i2i：构图可控性实验。

## 为什么做这个实验

2026-10-18 实测：把景别/机位写进提示词后，**i2i 依然照抄参考图的构图** ——
6 帧预览里 5 帧是"半身正面、手在胸前"的同一构图，景别词（特写/近景/中景）
和显式的"必须重新构图，不要沿用参考图构图"指令都没起作用。

即梦 CLI 的 `image2image` **没有任何参考权重参数**（只有 prompt/images/ratio/
resolution_type/generate_num），所以无法调低参考图影响。

本实验验证：**t2i + 精简外观描述** 是否能同时拿到
  ① 构图随景别变化  ② 角色可识别

结论决定主路径选谁。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/t2i_framing_test.py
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

OUT = Path("C:/idx-t2i")
STYLE = "cel-shading"

#: ★ 只保留**外观**，去掉 locked_traits（那是行为特征，写进图像提示词是噪音）
APPEARANCE = (
    "苏砚：二十岁出头女性，灰棕色短发及肩，左耳佩戴骨传导助听器，"
    "身穿深灰工装马甲内搭白衬衫，戴灰白防静电手套，右眉尾有一道旧烫痕。"
    "陈守业：五十多岁男性，寸头两鬓剃青，黑色高领针织衫，"
    "胸前别三枚黄铜齿轮胸针，左手小指缺失。"
)

LOC = "市立影像遗产中心地下B3胶片暗房，仅靠安全灯（深红+琥珀双频），胶片架投下锯齿状阴影，主色调暗酒红、铅灰、褪墨蓝"

#: 四个镜头：景别各自不同，看构图是否真的跟着变
SHOTS = [
    ("大特写", "低角度", "她捏着发烫的胶片盒边缘，指尖微微发抖，只见手部与盒子局部"),
    ("近景", "俯视", "她仰头望向天花板，脸上映着红安全灯的光"),
    ("中景", "过肩", "陈守业站在她身后侧，背光只留轮廓，她在前景虚化"),
    ("全景", "平视", "暗房全貌，两人分立两端，中间是巨大的胶片架与显影台"),
]

_FRAMING = {
    "大特写": "大特写，只拍局部（手、或关键道具）",
    "特写": "特写，聚焦面部表情",
    "近景": "近景，人物胸部以上",
    "中景": "中景，人物半身入画",
    "全景": "全景，人物全身入画",
    "远景": "远景，人物很小，强调环境",
}
_CAMERA = {
    "平视": "平视视角", "俯视": "俯拍视角，镜头从上往下压",
    "仰视": "仰拍视角，镜头从下往上", "过肩": "过肩镜头，前景带人物肩部虚化",
    "侧脸": "侧面视角", "背面": "背面视角", "低角度": "低机位仰角，画面有压迫感",
}


def main() -> int:
    s = Settings()
    if not s.llm_api_key:
        print("❌ 缺 LLM_API_KEY（质检需要）")
        return 1
    qc = ImageQC(s.llm_base_url, s.llm_api_key.get_secret_value())
    style_text = load_library().get(STYLE).prompt("zh")[0]
    img = DreaminaImageProvider(resolution_type="2k")
    OUT.mkdir(parents=True, exist_ok=True)
    print(f"即梦余额: {img.credit()}")

    print(f"\n=== t2i 出 {len(SHOTS)} 镜（不同景别）===")
    t0 = time.time()
    results: dict[str, dict] = {}

    def work(item):
        size, cam, visual = item
        prompt = (
            f"{style_text}。{LOC}。角色：{APPEARANCE}"
            f"（严格保持上述外观特征）。画面内容：{visual}。"
            f"{_FRAMING[size]}，{_CAMERA[cam]}。构图完整，画面干净，无文字水印。"
        )
        r = img.generate(prompt, OUT / size, tag=f"t2i_{size}", poll_seconds=600)
        return size, r, prompt

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(work, it) for it in SHOTS]
        for f in as_completed(futs):
            size, r, prompt = f.result()
            tag = "✅" if r.ok else "❌"
            print(f"  {tag} {size:4} {r.elapsed:5.1f}s  {r.resolutions}")
            results[size] = {"ok": r.ok, "elapsed": r.elapsed,
                             "images": [str(p) for p in r.images],
                             "prompt": prompt, "error": r.error}
    print(f"  墙钟 {time.time()-t0:.1f}s")

    # ---------------------------------------------------------- 质检
    print("\n=== 自动质检（外观一致性）===")
    spec = APPEARANCE
    for size, info in results.items():
        if not info["images"]:
            continue
        v = qc.check_character(Path(info["images"][0]), spec)
        info["qc_passed"] = v.passed
        info["qc_reason"] = v.reason or v.error
        print(f"  {'✅' if v.passed else '⚠️'} {size:4} {str(info['qc_reason'])[:96]}")

    (OUT / "t2i_report.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告: {OUT / 't2i_report.json'}")
    print("对比基线: C:/idx-shot3/shot_variety.jpg（i2i 版六镜，构图高度雷同）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
