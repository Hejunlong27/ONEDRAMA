"""出图自动质检（用视觉大模型替代人工校对）。

## 为什么需要它

boss 明确要求：**不要人工校对环节**。

原方案是"角色基准图生成后人工确认再批量出图"——这确实是必要的把关点
（实测基准图曾把女性角色画成男性，会错一整部片），但人工确认无法规模化。

**替代方案：用视觉模型自动审图。**

实测 `qwen3-vl-plus` 能准确读出：格数、每格人数、发色、是否有机械义眼、
是否动漫风格、有无文字 —— 全部来自真实调用，不是设想：

```json
{"grid_count": 4, "character_count": [1,1,1,1], "has_text": false,
 "hair_color": "black", "has_eye_patch": true, "style_ok": true,
 "pass": true, "reason": "四格分镜，均为同一黑发女性角色；右眼为发光青色机械义眼…"}
```

所以流程改成：

    生成 → **自动质检** → 不合格自动重生成（有限次） → 通过才进入下一步

人工只在"连续 N 次都不合格"时才需要介入 —— 那时说明提示词有问题，
而不是图的随机性。

## 成本

约 2700 tokens/次（图像 2500 + 文本 200）。相比出图时间和重跑成本，可忽略。
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_VL_MODEL = "qwen3-vl-plus"
#: 单张图送检时的最长边（太大浪费 token，太小看不清细节）
MAX_EDGE = 1568


class QCError(RuntimeError):
    pass


@dataclass(slots=True)
class QCVerdict:
    passed: bool
    reason: str = ""
    checks: dict[str, Any] = field(default_factory=dict)
    raw: str = ""
    tokens: int = 0
    error: str = ""

    def failed_keys(self) -> list[str]:
        return [k for k, v in self.checks.items() if v is False]

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "reason": self.reason,
            "checks": self.checks,
            "tokens": self.tokens,
            "error": self.error,
        }


#: 角色质检要求模型回答的字段（键名固定，便于程序判定）
_CHARACTER_SCHEMA = """{
  "person_count": 画面中主要人物数量(int),
  "gender": "female|male|unclear",
  "hair_color": "black|brown|blonde|other",
  "hair_style": "简短描述",
  "has_mechanical_eye": 是否可见机械义眼或异色义眼(bool),
  "clothing": "简短描述",
  "style_is_anime": 是否日式动画/赛璐璐风格(bool),
  "has_text": 画面是否含任何文字数字水印(bool),
  "composition_ok": 构图是否完整、主体是否被切到(bool),
  "pass": 综合判断是否合格(bool),
  "reason": "一句话理由"
}"""

_GRID_SCHEMA = """{
  "grid_count": 识别到的格子数量(int),
  "cells_have_character": [每格是否有人物，bool 数组],
  "same_character_across_cells": 各格是否明显是同一角色(bool),
  "has_text": 是否有文字数字格号(bool),
  "style_is_anime": 是否日式动画风格(bool),
  "style_consistent": 各格画风光线是否统一(bool),
  "pass": 综合判断是否合格(bool),
  "reason": "一句话理由"
}"""


class ImageQC:
    """基于 OpenAI 兼容视觉接口的图像质检。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        model: str = DEFAULT_VL_MODEL,
        timeout_seconds: int = 180,
    ) -> None:
        if not base_url or not api_key:
            raise QCError("质检需要 LLM base_url 与 api_key")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.calls: list[QCVerdict] = []

    # ------------------------------------------------------------------ 基础

    def _downscale(self, src: Path, cache_dir: Path | None = None) -> Path:
        """缩到 MAX_EDGE 以内，降低 token 消耗。"""
        import subprocess

        cache_dir = cache_dir or src.parent / ".qc_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        dst = cache_dir / f"{src.stem}_qc.jpg"
        if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
            return dst

        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(src),
            "-vf", f"scale='if(gt(max(iw,ih),{MAX_EDGE}),if(gt(iw,ih),{MAX_EDGE},-2),iw)'"
                   f":'if(gt(max(iw,ih),{MAX_EDGE}),if(gt(iw,ih),-2,{MAX_EDGE}),ih)'",
            "-frames:v", "1",
            "-threads", "1", "-filter_threads", "1",
            "-q:v", "3", str(dst),
        ]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except Exception as exc:  # noqa: BLE001
            raise QCError(f"downscale failed: {exc}") from exc
        if p.returncode != 0 or not dst.exists():
            # 缩放失败就退回原图，不影响质检
            return src
        return dst

    def _ask(self, image_path: Path, question: str, schema: str) -> QCVerdict:
        img = self._downscale(Path(image_path))
        b64 = base64.b64encode(img.read_bytes()).decode()
        mime = "image/jpeg" if img.suffix.lower() in (".jpg", ".jpeg") else "image/png"

        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    {"type": "text", "text": f"{question}\n\n只输出一个 JSON 对象，结构：\n{schema}"},
                ],
            }],
            "temperature": 0.1,
            "max_tokens": 500,
        }

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            return QCVerdict(passed=False, error=f"HTTP {exc.code}: {detail}")
        except Exception as exc:  # noqa: BLE001
            return QCVerdict(passed=False, error=f"{type(exc).__name__}: {exc}")

        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        tokens = int((data.get("usage") or {}).get("total_tokens") or 0)

        try:
            from autodrama.providers.llm.client import extract_json

            obj = extract_json(text)
            if not isinstance(obj, dict):
                raise ValueError("not an object")
        except Exception as exc:  # noqa: BLE001
            v = QCVerdict(passed=False, raw=text[:400], tokens=tokens,
                          error=f"unparsable verdict: {exc}")
            self.calls.append(v)
            return v

        verdict = QCVerdict(
            passed=bool(obj.get("pass")),
            reason=str(obj.get("reason", "")),
            checks=obj,
            raw=text[:800],
            tokens=tokens,
        )
        self.calls.append(verdict)
        return verdict

    # ------------------------------------------------------------------ 三种质检

    def check_character(self, image_path: str | Path, spec: str) -> QCVerdict:
        """检查角色图是否符合设定。

        Args:
            spec: 角色设定描述，例如「女性，黑色及肩直发，右眼青色机械义眼，灰色工装外套」
        """
        return self._ask(
            Path(image_path),
            f"这是一个角色的设定图。设定要求：{spec}。\n"
            "请逐项核对该图是否符合设定，特别注意性别、发色发型、是否有机械义眼、服装。",
            _CHARACTER_SCHEMA,
        )

    def check_grid(self, image_path: str | Path, expected_cells: int) -> QCVerdict:
        """检查宫格分镜图。"""
        return self._ask(
            Path(image_path),
            f"这是一张宫格分镜图，应当有 {expected_cells} 个等大格子，"
            "每格一个独立画面，全图同一角色、同一画风，且无文字数字。",
            _GRID_SCHEMA,
        )

    def check_generic(self, image_path: str | Path, checklist: list[str]) -> QCVerdict:
        """通用检查：给一组要求，问是否满足。"""
        items = "\n".join(f"- {c}" for c in checklist)
        schema = '{"results": [每条要求对应的 bool], "pass": 是否全部满足(bool), "reason": "一句话理由"}'
        return self._ask(Path(image_path), f"请核对以下要求是否全部满足：\n{items}", schema)

    # ------------------------------------------------------------------ 统计

    def summary(self) -> dict:
        return {
            "calls": len(self.calls),
            "passed": sum(1 for c in self.calls if c.passed),
            "failed": sum(1 for c in self.calls if not c.passed),
            "tokens": sum(c.tokens for c in self.calls),
            "errors": sum(1 for c in self.calls if c.error),
        }


def qc_with_retry(
    generate_fn,
    qc: ImageQC,
    *,
    kind: str,
    spec: Any,
    max_attempts: int = 3,
) -> tuple[Any, QCVerdict, list[dict]]:
    """生成 → 质检 → 不合格则重生成，直到通过或用尽次数。

    Args:
        generate_fn: 无参函数，每次调用生成一张新图并返回结果对象
        kind: "character" | "grid"
        spec: 传给 qc.check_character / check_grid 的期望值

    Returns:
        (最终生成结果, 最后一次质检结论, 每次尝试的记录)

    ⚠️ 用尽次数仍不合格时**不抛异常**，而是返回结果 + 不合格结论，
       由调用方决定是继续（用这张）还是中止。生产链不该因为质检失败而崩。
    """
    log: list[dict] = []
    result = None
    verdict = QCVerdict(passed=False, reason="尚未质检")

    for attempt in range(1, max_attempts + 1):
        result = generate_fn()
        ok = bool(getattr(result, "ok", False))
        if not ok:
            log.append({"attempt": attempt, "generated": False,
                        "error": getattr(result, "error", "")})
            continue

        path = (getattr(result, "images", None) or [None])[0]
        if path is None:
            log.append({"attempt": attempt, "generated": True, "error": "no image"})
            continue

        verdict = (
            qc.check_character(path, spec) if kind == "character"
            else qc.check_grid(path, spec)
        )
        log.append({
            "attempt": attempt, "generated": True,
            "passed": verdict.passed, "reason": verdict.reason,
            "tokens": verdict.tokens,
        })
        if verdict.passed:
            return result, verdict, log

    return result, verdict, log
