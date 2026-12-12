"""角色参考图组：按「景别 × 姿势」准备参考图，解决构图僵化。

## 为什么需要这个

i2i 角色保真强，但会把**参考图的构图一起复制** —— 全片变成
"同一张画、只换背景"。而即梦 CLI 没有参考权重参数，提示词压不过参考图。

改成 t2i 直出？构图自由了，但**有场景有动作时角色保真明显下降**
（实测 13 个镜头的 t2i 质检 0/13 通过，被迫回退 i2i）。

## 解法：让参考图本身就带不同构图

    先用 t2i 出 N 张**干净的角色定妆图**（纯色背景、单人、无场景动作），
    每张对应一组「景别 + 姿势」，比如（近景, 侧脸）、（中景, 蹲姿）。
    每个镜头按 `shot_size` + `pose` 选最匹配的那张做 i2i。

参考图干净且是单人 → 角色特征稳定；
参考图之间的取景与姿态不同 → i2i 输出的构图自然跟着变。

实测（2026-10-18/19）：

| 方案 | 构图会变 | 角色保真 |
|---|---|---|
| i2i + 单张半身参考图 | ❌ 6/6 同构图 | ✅ |
| t2i 直出（含场景动作） | ✅ | ❌ 质检 0/13 |
| i2i + 只分景别（无姿势维度） | ✅ 景别有差异 | ✅ 质检 13/13 |
| **i2i + 景别×姿势矩阵** | ✅ 本轮 | ✅ |

第三轮虽然解决了"景别"，但**姿势仍偏"半身 + 手在胸前"** ——
因为参考图只有取景一个维度，姿态全是站姿正面。本模块补齐姿势维度。
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from autodrama.providers.image.dreamina import DreaminaImageProvider

# ---------------------------------------------------------------------- 变体表

#: 参考图变体：(景别, 姿势) → 构图要求。
#:
#: 刻意保持精简 —— 只覆盖镜头真正会用到的组合。每张都是 t2i 出图（0 积分，
#: 约 20–30 s），但"能一眼看出是不同镜头"比"变体数量多"更重要。
REF_VARIANTS: dict[tuple[str, str], str] = {
    # ---- 大特写：只有正面有意义
    ("大特写", "正面"): (
        "脸部大特写，画面只到眉眼与鼻梁，标志性特征（耳饰、疤痕等）清晰可见"
    ),
    # ---- 近景
    ("近景", "正面"): "近景半身像，胸部以上，面部正对镜头，肩膀平正",
    ("近景", "侧脸"): "近景半身像，胸部以上，四分之三侧面，视线看向画外",
    ("近景", "回头"): "近景半身像，人物回头看向身后，头部扭向肩后，身体仍朝前",
    ("近景", "背对"): "近景半身像，人物背对镜头，只见后脑、耳部与肩背",
    # ---- 中景
    ("中景", "站姿"): "中景半身像，腰部以上，站姿正面，双臂自然垂在身侧",
    ("中景", "蹲姿"): "中景，人物蹲在地上，重心低沉，双手在身前低于腰线",
    ("中景", "伸手"): "中景半身像，一只手向画面侧前方伸出触及物体，另一手在身侧",
    ("中景", "侧身"): "中景半身像，身体四分之三侧向一旁，肩线有明显纵深",
    # ---- 全景 / 远景
    ("全景", "站姿"): "全身站姿，从头到脚完整入画，双手自然垂放，脚下留出地面",
    ("全景", "蹲姿"): "全身，人物蹲在地上，从头到脚完整入画，地面清晰",
    ("全景", "走动"): "全身，人物正在向前迈步走动，从头到脚完整入画",
    ("全景", "背对"): "全身背影，人物背对镜头站立，从头到脚完整入画",
}

#: 镜头景别 → 用哪一档参考图景别
REF_FOR_SHOT_SIZE: dict[str, str] = {
    "大特写": "大特写",
    "特写": "大特写",
    "近景": "近景",
    "中景": "中景",
    "全景": "全景",
    "远景": "全景",
    "大远景": "全景",
}

#: 各景别支持的姿势（用于降级时挑一张存在的）
POSES_BY_SIZE: dict[str, tuple[str, ...]] = {
    "大特写": ("正面",),
    "近景": ("正面", "侧脸", "回头", "背对"),
    "中景": ("站姿", "蹲姿", "伸手", "侧身"),
    "全景": ("站姿", "蹲姿", "走动", "背对"),
}

#: 景别默认姿势
DEFAULT_POSE: dict[str, str] = {
    "大特写": "正面", "近景": "正面", "中景": "站姿", "全景": "站姿",
}


def variant_key(shot_size: str, pose: str) -> str:
    """把 (景别, 姿势) 归一成参考图的 key。"""
    size = REF_FOR_SHOT_SIZE.get(shot_size or "", "中景")
    if pose not in POSES_BY_SIZE.get(size, ()):
        pose = DEFAULT_POSE.get(size, "正面")
    return f"{size}|{pose}"


@dataclass(slots=True)
class RefImageSet:
    """一组角色参考图，按「景别|姿势」索引。"""

    character_name: str = ""
    #: key（"中景|蹲姿"）→ 图片路径
    refs: dict[str, Path] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    wall_seconds: float = 0.0

    # ------------------------------------------------------------------ 查询

    def for_shot(self, shot_size: str, pose: str = "") -> Path | None:
        """按镜头景别与姿势取参考图。

        降级顺序（每一步都保证有图，绝不返回 None 导致整镜失败）：
            ① 精确 (景别 | 姿势)
            ② 该景别的默认姿势
            ③ 该景别下任意一张
            ④ 中景站姿
            ⑤ 任意一张
        """
        size = REF_FOR_SHOT_SIZE.get(shot_size or "", "中景")
        key = variant_key(shot_size, pose)

        if key in self.refs:
            return self.refs[key]

        default = f"{size}|{DEFAULT_POSE.get(size, '正面')}"
        if default in self.refs:
            return self.refs[default]

        for p in POSES_BY_SIZE.get(size, ()):
            cand = f"{size}|{p}"
            if cand in self.refs:
                return self.refs[cand]

        if "中景|站姿" in self.refs:
            return self.refs["中景|站姿"]

        return next(iter(self.refs.values()), None)

    def fallback(self) -> Path | None:
        return self.refs.get("中景|站姿") or next(iter(self.refs.values()), None)

    def to_dict(self) -> dict:
        return {
            "character": self.character_name,
            "refs": {k: str(v) for k, v in self.refs.items()},
            "timings": {k: round(v, 1) for k, v in self.timings.items()},
            "errors": self.errors,
            "wall_seconds": round(self.wall_seconds, 1),
            "count": len(self.refs),
            "expected": len(REF_VARIANTS),
        }

    def dump(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )


def build_character_refs(
    provider: DreaminaImageProvider,
    *,
    character_prompt: str,
    style_text: str = "",
    out_dir: str | Path,
    qc=None,
    character_spec: str = "",
    max_workers: int = 6,
    poll_seconds: int = 600,
    only: set[tuple[str, str]] | None = None,
) -> RefImageSet:
    """并发生成一组角色参考图（t2i，纯色背景定妆照）。

    Args:
        character_prompt: 角色外观描述（只用 appearance，不要塞行为特征）。
        qc: 质检器。通过则不重试；不通过重试一次；始终不通过也照样收下
            （生产链不该因为定妆照不过关就整体停摆）。
        only: 只生成指定变体（测试用）。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    result = RefImageSet(character_name=character_prompt[:24])
    variants = [
        (k, v) for k, v in REF_VARIANTS.items()
        if only is None or k in only
    ]
    t0 = time.time()

    def make(item: tuple[tuple[str, str], str]):
        (size, pose), framing = item
        key = f"{size}|{pose}"
        prompt = (
            f"{style_text}。角色定妆参考图。{character_prompt}。"
            f"{framing}。中性柔和打光，五官清晰可辨，画面干净，无文字水印。"
        )
        st = time.time()
        for attempt in range(2):
            r = provider.generate(
                prompt, out / f"ref_{size}_{pose}", tag=f"ref_{size}_{pose}_{attempt}",
                poll_seconds=poll_seconds, record_credit=False,
            )
            if not r.ok or not r.images:
                continue
            if qc is None or not character_spec:
                return key, r.images[0], time.time() - st, ""
            v = qc.check_character(r.images[0], character_spec)
            if v.passed or attempt == 1:
                reason = "" if v.passed else (v.reason or v.error or "")[:120]
                return key, r.images[0], time.time() - st, reason
        return key, None, time.time() - st, "生成失败"

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = [ex.submit(make, it) for it in variants]
        for f in as_completed(futures):
            key, path, elapsed, reason = f.result()
            result.timings[key] = elapsed
            if path is not None:
                result.refs[key] = Path(path)
            if reason:
                result.errors[key] = reason

    result.wall_seconds = time.time() - t0
    return result
