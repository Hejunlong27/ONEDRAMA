"""LLM 适配器（OpenAI 兼容协议）。

用标准库 `urllib` 实现，不引入额外依赖 —— 基础项目的教训是
「装不上依赖就跑不了测试」，这里不给项目增加风险面。

纪律：
1. **密钥不进日志、不进异常消息、不落盘**（规范 §18 第 1–2 条）
2. 重试遵守规范 §7.4：网络/429/5xx 可退避重试，参数类 4xx **禁止原样重试**
3. 每次调用记录 token 用量与延迟，供成本账本使用
"""

from __future__ import annotations

import json
import socket
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any

#: 可重试的 HTTP 状态码
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


class LLMError(RuntimeError):
    """LLM 调用失败。消息中已剔除密钥。"""


class LLMNotConfigured(LLMError):
    pass


class JSONExtractionError(LLMError):
    """从回复中提取不到合法 JSON。"""


@dataclass(slots=True)
class LLMResponse:
    text: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    attempts: int = 1
    finish_reason: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def _redact(text: str, api_key: str | None) -> str:
    """兜底剔除密钥 —— 任何返回给上层的错误字符串都要过这一道。"""
    if not api_key:
        return text
    out = text.replace(api_key, "***REDACTED***")
    # 也处理被截断展示的情况
    if len(api_key) > 12:
        out = out.replace(api_key[:12], "***REDACTED***")
    return out


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Any:
    """从模型回复里抽出 JSON。

    模型经常把 JSON 包在 ```json 代码块里，或前后带解释文字。
    这里按「代码块 → 整体 → 首个平衡括号对象」三级回退提取。
    """
    if not text or not text.strip():
        raise JSONExtractionError("empty response")

    candidates: list[str] = []
    for m in _FENCE_RE.finditer(text):
        candidates.append(m.group(1).strip())
    candidates.append(text.strip())

    # 最后一个回退：扫描出第一个平衡的 { } 或 [ ]
    stripped = text.strip()
    start = min(
        (i for i in (stripped.find("{"), stripped.find("[")) if i >= 0),
        default=-1,
    )
    if start >= 0:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(stripped)):
            ch = stripped[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    candidates.append(stripped[start : i + 1])
                    break

    for cand in candidates:
        if not cand:
            continue
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            continue

    raise JSONExtractionError(f"no parsable JSON found in response ({len(text)} chars)")


class LLMClient:
    """OpenAI 兼容的聊天补全客户端。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        timeout_seconds: int = 300,
        max_retries: int = 3,
        extra_headers: dict[str, str] | None = None,
        backoff_seconds: tuple[int, ...] = (2, 5, 12),
    ) -> None:
        if not base_url or not api_key:
            raise LLMNotConfigured("LLM base_url / api_key 未配置")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.extra_headers = dict(extra_headers or {})
        self.backoff_seconds = backoff_seconds
        self.calls: list[LLMResponse] = []

    # ------------------------------------------------------------------ 核心调用

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        url = f"{self.base_url}/chat/completions"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        last_error = ""

        for attempt in range(1, self.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._api_key}",
                    # ★ 必须带 UA：裸 urllib 的 User-Agent 会被 Cloudflare 判成
                    # 机器人直接 403（error code 1010），连 Key 都不会被验证。
                    "User-Agent": "onedrama/1.0 (+https://github.com/Hejunlong27/ONEDRAMA)",
                    # 部分网关要求会话头以便路由与命中 prompt 缓存
                    "x-opencode-session": uuid.uuid4().hex,
                    **self.extra_headers,
                },
                method="POST",
            )
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                latency = int((time.time() - t0) * 1000)
                parsed = self._parse(raw, latency, attempt)
                self.calls.append(parsed)
                return parsed

            except urllib.error.HTTPError as exc:
                detail = _redact(exc.read()[:400].decode("utf-8", "replace"), self._api_key)
                # ★ 参数类错误禁止原样重试（规范 §7.4）
                if exc.code not in RETRYABLE_STATUS:
                    raise LLMError(f"LLM HTTP {exc.code}: {detail}") from exc
                last_error = f"HTTP {exc.code}: {detail}"
            except (TimeoutError, socket.timeout) as exc:
                # ★ 关键：读超时抛的是 TimeoutError，**不是** URLError 的子类。
                #   不单独接住的话，它就是「不可重试的致命错」——分卷实测里
                #   第 2 卷正是这样整卷丢掉的。读超时天然可重试：请求可能已生成，
                #   重发只是多花一次 token，比丢一整卷便宜得多。
                last_error = f"timeout after {self.timeout_seconds}s: {exc}"
            except urllib.error.URLError as exc:
                last_error = f"network: {_redact(str(exc.reason), self._api_key)}"
            except (json.JSONDecodeError, KeyError, IndexError) as exc:
                last_error = f"malformed response: {type(exc).__name__}"

            if attempt < self.max_retries:
                delay = self.backoff_seconds[min(attempt - 1, len(self.backoff_seconds) - 1)]
                time.sleep(delay)

        raise LLMError(f"LLM failed after {self.max_retries} attempts: {last_error}")

    def chat_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.3,
        max_tokens: int | None = None,
        repair_attempts: int = 2,
    ) -> tuple[Any, LLMResponse]:
        """要求模型返回 JSON 并解析。

        解析失败时带上错误原因再问一次（`repair_attempts`）——
        这是规范 §4.2 第 10 条「失败时仅重做当前阶段」的最小实现。
        """
        resp = self.chat(
            messages, json_mode=True, temperature=temperature, max_tokens=max_tokens
        )
        try:
            return extract_json(resp.text), resp
        except JSONExtractionError as exc:
            if repair_attempts <= 0:
                raise
            repair = messages + [
                {"role": "assistant", "content": resp.text[:2000]},
                {
                    "role": "user",
                    "content": (
                        f"上面的回复无法解析为 JSON（{exc}）。"
                        "请只输出一个合法 JSON 对象，不要任何解释文字、不要代码块标记。"
                    ),
                },
            ]
            return self.chat_json(
                repair, temperature=0, max_tokens=max_tokens, repair_attempts=repair_attempts - 1
            )

    # ------------------------------------------------------------------ 解析与统计

    @staticmethod
    def _parse(raw: dict, latency_ms: int, attempt: int) -> LLMResponse:
        choices = raw.get("choices") or []
        if not choices:
            raise LLMError(f"response has no choices: {sorted(raw)[:6]}")
        choice = choices[0]
        message = choice.get("message") or {}
        usage = raw.get("usage") or {}
        return LLMResponse(
            text=message.get("content") or "",
            model=raw.get("model") or "",
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=latency_ms,
            attempts=attempt,
            finish_reason=choice.get("finish_reason"),
            raw={"id": raw.get("id"), "created": raw.get("created")},
        )

    def usage_summary(self) -> dict:
        return {
            "calls": len(self.calls),
            "prompt_tokens": sum(c.prompt_tokens for c in self.calls),
            "completion_tokens": sum(c.completion_tokens for c in self.calls),
            "total_tokens": sum(c.total_tokens for c in self.calls),
            "total_latency_ms": sum(c.latency_ms for c in self.calls),
            "retries": sum(c.attempts - 1 for c in self.calls),
        }

    def reset_usage(self) -> None:
        self.calls.clear()
