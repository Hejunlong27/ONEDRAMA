"""ComfyUI 本地客户端。

与 `WorkflowManifest` 那套（RunningHub 用）是同一思路的两个出口：
两者都要求「按 class_type / node_id 定位字段」，但传输方式不同 ——
RunningHub 走 `nodeInfoList`，ComfyUI 走「整份 API 格式工作流」。

**关键差异（必须记住）**：
  - ComfyUI 的 API 格式工作流是 `{"<node_id>": {"class_type": ..., "inputs": {...}}}`
  - 参数注入就是**直接改那份 JSON 的 `inputs`**，然后整份 POST 过去
  - 所以「节点 id 变了」在本地不是问题：我们把 JSON 当数据，不硬编码 id

⚠️ 本模块只做传输，不猜参数语义。字段名从真实工作流里读出来（见
   `scripts/comfy_inspect.py`），不靠假设。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any


class ComfyUIError(RuntimeError):
    pass


class ComfyUINotRunning(ComfyUIError):
    pass


class ComfyUIClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8188", *, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.client_id = uuid.uuid4().hex

    # ------------------------------------------------------------------ 基础设施

    def _request(self, path: str, *, data: bytes | None = None, method: str = "GET",
                 headers: dict | None = None, timeout: int | None = None) -> Any:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:500].decode("utf-8", "replace")
            raise ComfyUIError(f"HTTP {exc.code} {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ComfyUINotRunning(
                f"ComfyUI 不可达 ({self.base_url}): {exc.reason}。"
                "请先启动 ComfyUI（main.py --port 8188）"
            ) from exc

        ctype = ""
        try:
            ctype = resp.headers.get("Content-Type", "")
        except Exception:  # noqa: BLE001
            pass
        if "application/json" in ctype or (body[:1] in (b"{", b"[")):
            try:
                return json.loads(body.decode("utf-8"))
            except json.JSONDecodeError:
                return body
        return body

    # ------------------------------------------------------------------ 健康检查

    def health(self) -> dict:
        try:
            stats = self._request("/system_stats", timeout=8)
            queue = self._request("/queue", timeout=8)
            return {
                "running": True,
                "base_url": self.base_url,
                "device": (stats.get("devices") or [{}])[0].get("name") if isinstance(stats, dict) else None,
                "vram_total_gb": round(
                    ((stats.get("devices") or [{}])[0].get("vram_total") or 0) / 1e9, 2
                ) if isinstance(stats, dict) else None,
                "queue_running": len(queue.get("queue_running", [])) if isinstance(queue, dict) else 0,
                "queue_pending": len(queue.get("queue_pending", [])) if isinstance(queue, dict) else 0,
            }
        except ComfyUINotRunning:
            raise
        except ComfyUIError as exc:
            return {"running": False, "base_url": self.base_url, "error": str(exc)}

    def object_info(self, node_class: str) -> dict:
        return self._request(f"/object_info/{node_class}", timeout=30)

    # ------------------------------------------------------------------ 提交与等待

    def queue_prompt(self, workflow_api: dict, *, extra_data: dict | None = None) -> str:
        """提交 API 格式工作流，返回 prompt_id。

        ComfyUI 会在 `/prompt` 阶段做节点校验 —— 参数名错了会**当场**
        返回 400 与 `node_errors`，不会静默排队。这是它比很多云端服务好的地方。
        """
        payload = {"prompt": workflow_api, "client_id": self.client_id}
        if extra_data:
            payload["extra_data"] = extra_data
        data = json.dumps(payload).encode("utf-8")
        resp = self._request("/prompt", data=data, method="POST", timeout=120)
        if not isinstance(resp, dict):
            raise ComfyUIError(f"unexpected /prompt response: {str(resp)[:200]}")
        if resp.get("node_errors"):
            raise ComfyUIError(f"node validation failed: {json.dumps(resp['node_errors'], ensure_ascii=False)[:600]}")
        pid = resp.get("prompt_id")
        if not pid:
            raise ComfyUIError(f"no prompt_id in response: {str(resp)[:300]}")
        return pid

    def wait_for(self, prompt_id: str, *, timeout: int = 900, poll: float = 2.0) -> dict:
        """轮询 history 直到任务完成。返回该条 history 记录。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            hist = self._request(f"/history/{prompt_id}", timeout=30)
            if isinstance(hist, dict) and prompt_id in hist:
                entry = hist[prompt_id]
                status = (entry.get("status") or {})
                if status.get("completed") or status.get("status_str") in ("success", "error"):
                    return entry
                if status.get("status_str") == "error":
                    return entry
                return entry  # 有记录即视为结束（ComfyUI 行为：完成后才写入）
            time.sleep(poll)
        raise ComfyUIError(f"timeout after {timeout}s waiting for prompt {prompt_id}")

    # ------------------------------------------------------------------ 产出

    @staticmethod
    def extract_images(history_entry: dict) -> list[dict]:
        """从 history 记录里取出全部输出图片。"""
        out: list[dict] = []
        for node_id, node_out in (history_entry.get("outputs") or {}).items():
            for img in node_out.get("images") or []:
                out.append({**img, "node_id": node_id})
        return out

    @staticmethod
    def extract_errors(history_entry: dict) -> list[str]:
        msgs: list[str] = []
        status = history_entry.get("status") or {}
        for m in status.get("messages") or []:
            if isinstance(m, list) and len(m) >= 2 and "error" in str(m[0]).lower():
                msgs.append(str(m[1])[:300])
        return msgs

    def download_image(self, image: dict, out_path: Path) -> Path:
        """按 filename/subfolder/type 取回图片。"""
        from urllib.parse import urlencode

        qs = urlencode({
            "filename": image.get("filename", ""),
            "subfolder": image.get("subfolder", ""),
            "type": image.get("type", "output"),
        })
        url = f"{self.base_url}/view?{qs}"
        try:
            with urllib.request.urlopen(url, timeout=120) as resp:
                body = resp.read()
        except urllib.error.URLError as exc:
            raise ComfyUINotRunning(f"下载图片失败: {exc.reason}") from exc
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(body)
        return out_path

    def upload_image(self, path: Path, *, subfolder: str = "", overwrite: bool = True) -> dict:
        """上传参考图（图生图 / 角色一致性用）。返回 {name, subfolder, type}。"""
        boundary = f"----AutoDrama{uuid.uuid4().hex}"
        parts: list[bytes] = []
        for k, v in (("subfolder", subfolder), ("type", "input"), ("overwrite", str(overwrite).lower())):
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            )
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; '
            f'filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
        )
        parts.append(path.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)

        resp = self._request(
            "/upload/image", data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            timeout=180,
        )
        if not isinstance(resp, dict) or "name" not in resp:
            raise ComfyUIError(f"upload failed: {str(resp)[:200]}")
        return resp


# ---------------------------------------------------------------------- 参数注入


def override_inputs(workflow: dict, overrides: dict[str, dict[str, Any]]) -> dict:
    """按 node_id → {field: value} 改写 API 工作流的 inputs。

    ⚠️ 会做**存在性校验**：字段名写错就直接报错，不静默写入无效字段
    （静默写入会让 ComfyUI 用默认值出图，而你以为参数生效了）。
    """
    wf = json.loads(json.dumps(workflow))  # 深拷贝，不改调用方的对象
    for node_id, fields in overrides.items():
        node = wf.get(str(node_id))
        if node is None:
            raise KeyError(f"node {node_id} not in workflow (available: {sorted(wf)})")
        inputs = node.setdefault("inputs", {})
        for field, value in fields.items():
            if field not in inputs:
                raise KeyError(
                    f"field '{field}' not in node {node_id} ({node.get('class_type')}); "
                    f"available: {sorted(inputs)}"
                )
            inputs[field] = value
    return wf


def find_nodes_by_class(workflow: dict, *class_types: str) -> dict[str, dict]:
    wanted = {c.lower() for c in class_types}
    return {
        nid: node
        for nid, node in workflow.items()
        if str(node.get("class_type", "")).lower() in wanted
    }
