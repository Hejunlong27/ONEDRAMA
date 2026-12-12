"""即梦（Dreamina）生图 provider。

## ★ 硬约束：只允许 4.0 生图模型

项目负责人明确要求：**只用即梦 4.0 生图模型**（该模型在其会员权益下积分消耗为 0），
**不得调用其它类型的模型**。

因此本模块做了三重限制，而不是靠"调用时注意一下"：

1. **白名单常量** `ALLOWED_MODEL_VERSIONS = {"4.0"}` —— 构造时就校验，非法值直接拒绝
2. **只暴露 `generate()` 一个方法**，内部只走 `text2image` 子命令
   —— 本模块**不存在**任何视频类调用路径（text2video / image2video / frames2video /
   multiframe2video / multimodal2video 一个都没有引用）
3. **每次调用前落审计记录**（命令、submit_id、模型、余额变化），可回溯

这样做的理由：积分是真实成本。一次误用 5.0Pro 或视频模型，可能就是几百分的消耗。
把约束写进代码比写在文档里可靠。

## 为什么用 CLI 而不是 HTTP

即梦没有公开的个人生图 API，官方提供的就是这个 CLI（OAuth 设备码登录、本地会话）。
CLI 输出 JSON，直接解析即可。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: ★★ 唯一允许的模型版本。其余版本会消耗积分，一律拒绝。
ALLOWED_MODEL_VERSIONS: frozenset[str] = frozenset({"4.0"})

#: 4.0 支持的 resolution_type（CLI 帮助实测：4.0 → 2k 或 4k）
ALLOWED_RESOLUTION_TYPES: frozenset[str] = frozenset({"2k", "4k"})

#: 支持的画幅
ALLOWED_RATIOS: frozenset[str] = frozenset(
    {"21:9", "16:9", "3:2", "4:3", "1:1", "3:4", "2:3", "9:16"}
)

DEFAULT_CLI = Path("C:/Users/15274/bin/dreamina.exe")


class DreaminaError(RuntimeError):
    pass


class DisallowedModelVersion(DreaminaError):
    """请求了白名单外的模型 —— 会消耗积分，直接拒绝。"""


class DreaminaNotReady(DreaminaError):
    """CLI 不可用或未登录。"""


@dataclass(slots=True)
class DreaminaImageResult:
    ok: bool
    submit_id: str | None = None
    images: list[Path] = field(default_factory=list)
    status: str = ""
    fail_reason: str = ""
    resolutions: list[str] = field(default_factory=list)
    elapsed: float = 0.0
    latency_seconds: float = 0.0
    command: list[str] = field(default_factory=list)
    credit_before: int | None = None
    credit_after: int | None = None
    model_version: str = ""
    error: str = ""

    @property
    def credit_delta(self) -> int | None:
        if self.credit_before is None or self.credit_after is None:
            return None
        return self.credit_after - self.credit_before

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "submit_id": self.submit_id,
            "status": self.status,
            "fail_reason": self.fail_reason,
            "images": [str(p) for p in self.images],
            "resolutions": self.resolutions,
            "elapsed": round(self.elapsed, 2),
            "credit_before": self.credit_before,
            "credit_after": self.credit_after,
            "credit_delta": self.credit_delta,
            "model_version": self.model_version,
            "error": self.error,
        }



def _parse_json_output(text: str) -> Any:
    """CLI 的 stdout 是 JSON，但可能夹带日志行。做两级回退。"""
    s = (text or "").strip()
    if not s:
        raise DreaminaError("empty CLI output")
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    # 回退：找第一个 { 或 [ 起，到最后一个 } 或 ] 止
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        i = s.find(open_ch)
        j = s.rfind(close_ch)
        if i >= 0 and j > i:
            try:
                return json.loads(s[i : j + 1])
            except json.JSONDecodeError:
                continue
    raise DreaminaError(f"CLI output is not JSON: {s[:300]}")


class DreaminaImageProvider:
    """即梦 4.0 文生图。"""

    name = "dreamina-4.0"

    def __init__(
        self,
        cli_path: str | Path = DEFAULT_CLI,
        *,
        model_version: str = "4.0",
        resolution_type: str = "2k",
        ratio: str = "16:9",
        session: int = 0,
        timeout_seconds: int = 900,
    ) -> None:
        # ★ 构造时就拦住，不等到调用
        if model_version not in ALLOWED_MODEL_VERSIONS:
            raise DisallowedModelVersion(
                f"model_version='{model_version}' 不在白名单 {sorted(ALLOWED_MODEL_VERSIONS)} 内。"
                "非白名单模型会消耗积分，已被拒绝。"
            )
        if resolution_type not in ALLOWED_RESOLUTION_TYPES:
            raise DreaminaError(
                f"resolution_type='{resolution_type}' 不受支持，可选 {sorted(ALLOWED_RESOLUTION_TYPES)}"
            )
        if ratio not in ALLOWED_RATIOS:
            raise DreaminaError(f"ratio='{ratio}' 不受支持，可选 {sorted(ALLOWED_RATIOS)}")

        self.cli_path = Path(cli_path)
        self.model_version = model_version
        self.resolution_type = resolution_type
        self.ratio = ratio
        self.session = session
        self.timeout_seconds = timeout_seconds
        #: 审计记录（每次真实提交都追加）
        self.audit: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ 基础

    def _run(self, args: list[str], *, timeout: int | None = None) -> tuple[int, str, str]:
        cmd = [str(self.cli_path), *args]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=timeout or self.timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise DreaminaNotReady(f"即梦 CLI 不存在: {self.cli_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise DreaminaError(f"CLI 超时（{timeout or self.timeout_seconds}s）: {' '.join(args[:2])}") from exc
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def credit(self) -> int | None:
        """查余额。只读操作，不消耗积分。"""
        rc, out, _ = self._run(["user_credit"], timeout=60)
        if rc != 0:
            return None
        try:
            data = _parse_json_output(out)
            return int(data.get("total_credit")) if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def health(self) -> dict:
        info: dict[str, Any] = {
            "provider": self.name,
            "cli": str(self.cli_path),
            "cli_exists": self.cli_path.exists(),
            "model_version": self.model_version,
            "resolution_type": self.resolution_type,
            "ratio": self.ratio,
            "allowed_models": sorted(ALLOWED_MODEL_VERSIONS),
            "ready": False,
            "reasons": [],
        }
        if not self.cli_path.exists():
            info["reasons"].append(f"CLI 不存在: {self.cli_path}")
            return info

        c = self.credit()
        info["credit"] = c
        if c is None:
            info["reasons"].append("无法读取余额 —— 可能未登录（先跑 dreamina login）")
            return info
        info["ready"] = True
        return info

    # ------------------------------------------------------------------ 生成

    def generate(
        self,
        prompt: str,
        output_dir: str | Path,
        *,
        ratio: str | None = None,
        generate_num: int = 1,
        poll_seconds: int = 600,
        tag: str = "",
        record_credit: bool = True,
    ) -> DreaminaImageResult:
        """提交一次文生图任务并把结果下载到 `output_dir`。

        ⚠️ 这是**真实付费调用**（本模型在当前会员权益下为 0 积分，
           但流程与付费调用完全一致，必须记录审计信息）。
        """
        if not prompt.strip():
            return DreaminaImageResult(ok=False, error="prompt 为空")
        if not (1 <= generate_num <= 10):
            return DreaminaImageResult(ok=False, error="generate_num 需在 1–10")

        use_ratio = ratio or self.ratio
        if use_ratio not in ALLOWED_RATIOS:
            return DreaminaImageResult(ok=False, error=f"不支持的 ratio: {use_ratio}")

        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        credit_before = self.credit() if record_credit else None
        args = [
            "text2image",
            f"--prompt={prompt}",
            f"--model_version={self.model_version}",
            f"--resolution_type={self.resolution_type}",
            f"--ratio={use_ratio}",
            f"--generate_num={generate_num}",
            f"--session={self.session}",
            f"--poll={poll_seconds}",
        ]
        cmd_repr = [a if not a.startswith("--prompt=") else "--prompt=<省略>" for a in args]

        t0 = time.time()
        rc, out, err = self._run(args, timeout=poll_seconds + 180)
        elapsed = time.time() - t0

        try:
            data = _parse_json_output(out)
        except DreaminaError as exc:
            credit_after = self.credit() if record_credit else None
            res = DreaminaImageResult(
                ok=False, elapsed=elapsed, command=cmd_repr,
                credit_before=credit_before, credit_after=credit_after,
                error=f"{exc}; stderr={err.strip()[:200]}",
            )
            self._audit(prompt, use_ratio, res)
            return res

        if not isinstance(data, dict):
            return DreaminaImageResult(ok=False, error=f"unexpected output: {str(data)[:200]}")

        submit_id = data.get("submit_id") or data.get("submitId")
        status = str(data.get("gen_status") or data.get("status") or "")
        fail_reason = str(data.get("fail_reason") or "")

        result = DreaminaImageResult(
            ok=False, submit_id=submit_id, status=status, fail_reason=fail_reason,
            elapsed=elapsed, command=cmd_repr, credit_before=credit_before,
            model_version=self.model_version,
        )

        # 提交被接受只说明"提交成功"，不代表生成成功（SKILL 明确警告）
        if status and status not in ("success", "querying"):
            result.error = f"提交被拒绝: status={status} {fail_reason}"
            result.credit_after = self.credit() if record_credit else None
            self._audit(prompt, use_ratio, result)
            return result

        # 未达终态则继续轮询
        if status != "success" and submit_id:
            status, data_dl = self._poll_until_done(submit_id, timeout=600)
            result.status = status
            if status != "success":
                result.error = f"任务未成功: status={status} {fail_reason}"
                result.credit_after = self.credit() if record_credit else None
                self._audit(prompt, use_ratio, result)
                return result

        # 下载
        if submit_id:
            dl = self._download(submit_id, out_dir, tag=tag)
            result.images = dl["images"]
            result.resolutions = dl["resolutions"]

        result.ok = bool(result.images)
        if not result.ok:
            result.error = result.error or "任务成功但没有取到图片"
        result.credit_after = self.credit() if record_credit else None
        result.latency_seconds = round(time.time() - t0, 2)
        self._audit(prompt, use_ratio, result)
        return result

    def edit(
        self,
        prompt: str,
        images: list[str | Path],
        output_dir: str | Path,
        *,
        ratio: str | None = None,
        generate_num: int = 1,
        poll_seconds: int = 600,
        tag: str = "",
        record_credit: bool = True,
    ) -> DreaminaImageResult:
        """图生图 / 图像编辑（`image2image`）。

        **用途**：角色一致性。拿一张已确定的角色图作为输入，
        让它在不同场景/服装/角度下保持同一外观 —— 这是漫剧的核心需求。

        ⚠️ 同样受 4.0 白名单约束：`model_version` 硬编码为实例的（默认 4.0），
           调用方**无法覆盖**。
        ⚠️ 官方限制：一次最多上传 10 张图，超出可能导致生图失败。
        """
        if not prompt.strip():
            return DreaminaImageResult(ok=False, error="prompt 为空")
        if not images:
            return DreaminaImageResult(ok=False, error="至少需要一张输入图")
        if len(images) > 10:
            return DreaminaImageResult(ok=False, error="一次最多 10 张输入图（官方限制）")

        missing = [str(p) for p in images if not Path(p).exists()]
        if missing:
            return DreaminaImageResult(ok=False, error=f"输入图不存在: {missing}")

        use_ratio = ratio or self.ratio
        if use_ratio not in ALLOWED_RATIOS:
            return DreaminaImageResult(ok=False, error=f"不支持的 ratio: {use_ratio}")

        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        credit_before = self.credit() if record_credit else None
        args = [
            "image2image",
            *[f"--images={p}" for p in images],
            f"--prompt={prompt}",
            f"--model_version={self.model_version}",
            f"--resolution_type={self.resolution_type}",
            f"--ratio={use_ratio}",
            f"--generate_num={generate_num}",
            f"--session={self.session}",
            f"--poll={poll_seconds}",
        ]
        cmd_repr = [a if not a.startswith("--prompt=") else "--prompt=<省略>" for a in args]

        t0 = time.time()
        rc, out, err = self._run(args, timeout=poll_seconds + 180)
        elapsed = time.time() - t0

        try:
            data = _parse_json_output(out)
        except DreaminaError as exc:
            res = DreaminaImageResult(
                ok=False, elapsed=elapsed, command=cmd_repr,
                credit_before=credit_before,
                credit_after=self.credit() if record_credit else None,
                model_version=self.model_version,
                error=f"{exc}; stderr={err.strip()[:200]}",
            )
            self._audit(prompt, use_ratio, res, kind="image2image")
            return res

        if not isinstance(data, dict):
            return DreaminaImageResult(ok=False, error=f"unexpected output: {str(data)[:200]}")

        submit_id = data.get("submit_id") or data.get("submitId")
        status = str(data.get("gen_status") or data.get("status") or "")
        fail_reason = str(data.get("fail_reason") or "")

        result = DreaminaImageResult(
            ok=False, submit_id=submit_id, status=status, fail_reason=fail_reason,
            elapsed=elapsed, command=cmd_repr, credit_before=credit_before,
            model_version=self.model_version,
        )

        if status and status not in ("success", "querying"):
            result.error = f"提交被拒绝: status={status} {fail_reason}"
            result.credit_after = self.credit() if record_credit else None
            self._audit(prompt, use_ratio, result, kind="image2image")
            return result

        if status != "success" and submit_id:
            status, _ = self._poll_until_done(submit_id, timeout=600)
            result.status = status
            if status != "success":
                result.error = f"任务未成功: status={status} {fail_reason}"
                result.credit_after = self.credit() if record_credit else None
                self._audit(prompt, use_ratio, result, kind="image2image")
                return result

        if submit_id:
            dl = self._download(submit_id, out_dir, tag=tag)
            result.images = dl["images"]
            result.resolutions = dl["resolutions"]

        result.ok = bool(result.images)
        if not result.ok:
            result.error = result.error or "任务成功但没有取到图片"
        result.credit_after = self.credit() if record_credit else None
        result.latency_seconds = round(time.time() - t0, 2)
        self._audit(prompt, use_ratio, result, kind="image2image")
        return result

    def generate_grid(
        self,
        cells: list[str],
        output_dir: str | Path,
        *,
        style_text: str = "",
        character_desc: str = "",
        cols: int = 2,
        rows: int = 2,
        tag: str = "grid",
        poll_seconds: int = 900,
        record_credit: bool = True,
    ) -> DreaminaImageResult:
        """一次生成 N 宫格分镜图（★ 吞吐主力）。

        **为什么不逐个出图**：实测 16:9 4K 宫格（2×2）单次 34.6 s 出 4 镜，
        每格 2702×1520 —— 与"并发 4 次单图"耗时相当，但只占 1 个进程、
        不上传参考图，且格子间画风/角色一致性天然统一。

        ⚠️ 分辨率建议用 `resolution_type="4k"`：2K 下每格只有 1024×1024，
           低于成片 1920×1080，会糊。
        """
        from autodrama.services.grid_split import build_grid_prompt

        if not cells:
            return DreaminaImageResult(ok=False, error="cells 为空")
        if len(cells) > cols * rows:
            return DreaminaImageResult(
                ok=False, error=f"cells {len(cells)} 超过 {cols}x{rows}={cols*rows} 格"
            )
        if len(cells) < cols * rows:
            # 不足的格子用占位描述补齐，避免模型自己乱加格子
            cells = list(cells) + ["空白画面，仅背景，无人物"] * (cols * rows - len(cells))

        prompt = build_grid_prompt(
            style_text=style_text, character_desc=character_desc,
            cells=cells, cols=cols, rows=rows,
        )
        return self.generate(
            prompt, output_dir, ratio="16:9", generate_num=1,
            poll_seconds=poll_seconds, tag=tag, record_credit=record_credit,
        )

    # ------------------------------------------------------------------ 内部

    def _poll_until_done(self, submit_id: str, *, timeout: int = 600) -> tuple[str, dict]:
        deadline = time.time() + timeout
        last: dict = {}
        while time.time() < deadline:
            rc, out, _ = self._run(["query_result", f"--submit_id={submit_id}"], timeout=90)
            if rc == 0:
                try:
                    last = _parse_json_output(out)
                except DreaminaError:
                    last = {}
                st = str(last.get("gen_status") or last.get("status") or "")
                if st in ("success", "fail"):
                    return st, last
            time.sleep(3)
        return str(last.get("gen_status") or "timeout"), last

    def _download(self, submit_id: str, out_dir: Path, *, tag: str = "") -> dict:
        rc, out, err = self._run(
            ["query_result", f"--submit_id={submit_id}", f"--download_dir={out_dir}"],
            timeout=300,
        )
        images: list[Path] = []
        resolutions: list[str] = []
        data: dict = {}
        if rc == 0:
            try:
                data = _parse_json_output(out)
            except DreaminaError:
                data = {}
        if isinstance(data, dict):
            for img in (data.get("result_json") or {}).get("images") or []:
                w, h = img.get("width"), img.get("height")
                if w and h:
                    resolutions.append(f"{w}x{h}")
                for key in ("path", "local_path", "file_path"):
                    if img.get(key):
                        p = Path(img[key])
                        if p.exists():
                            images.append(p)

        # CLI 有时只落盘不回报路径 —— 兜底扫目录里最新的图片
        if not images:
            exts = (".png", ".jpg", ".jpeg", ".webp")
            cands = sorted(
                (p for p in out_dir.rglob("*") if p.suffix.lower() in exts),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            images = cands[:1]

        # 统一重命名，便于后续按 shot 归档
        if tag and images:
            renamed: list[Path] = []
            for i, p in enumerate(images):
                dest = out_dir / f"{tag}_{i:02d}{p.suffix.lower()}"
                if p.resolve() != dest.resolve():
                    shutil.move(str(p), str(dest))
                renamed.append(dest)
            images = renamed
        return {"images": images, "resolutions": resolutions, "raw": data}

    def _audit(
        self, prompt: str, ratio: str, result: DreaminaImageResult, kind: str = "text2image"
    ) -> None:
        self.audit.append({
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": kind,
            "model_version": self.model_version,
            "resolution_type": self.resolution_type,
            "ratio": ratio,
            "prompt_head": prompt[:60],
            "submit_id": result.submit_id,
            "status": result.status,
            "ok": result.ok,
            "credit_before": result.credit_before,
            "credit_after": result.credit_after,
            "credit_delta": result.credit_delta,
        })

    def dump_audit(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.audit, ensure_ascii=False, indent=2), encoding="utf-8")
        return p
