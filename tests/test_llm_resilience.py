"""LLM 客户端的容错行为测试。

重点验证**读超时可重试**：`urllib` 的读超时抛的是 `TimeoutError`，
它不是 `URLError` 的子类。分卷实测里第 2 卷就是这么整卷丢掉的 ——
一次网络抖动等于一整卷（约 12000 字原文、40 多个镜头）作废。
"""

from __future__ import annotations

import json
import socket
import urllib.error

import pytest

from autodrama.providers.llm.client import LLMClient, LLMError


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _ok_payload(text: str = "ok") -> dict:
    return {"choices": [{"message": {"content": text}}], "usage": {"total_tokens": 10}}


def _client(**kw: object) -> LLMClient:
    return LLMClient(
        base_url="https://example.invalid/v1",
        api_key="k-test",
        model="m",
        max_retries=int(kw.get("max_retries", 3)),
        timeout_seconds=int(kw.get("timeout_seconds", 5)),
    )


def test_read_timeout_is_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """第一次读超时 → 重试 → 第二次成功。必须返回结果而不是抛错。"""
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("The read operation timed out")
        return _FakeResponse(_ok_payload("成功了"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda *_: None)

    client = _client(max_retries=3)
    resp = client.chat([{"role": "user", "content": "hi"}])
    assert resp.text == "成功了"
    assert calls["n"] == 2


def test_socket_timeout_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """某些平台抛 socket.timeout 而不是内置 TimeoutError，两者都要接住。"""
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            raise socket.timeout("timed out")
        return _FakeResponse(_ok_payload())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda *_: None)

    assert _client(max_retries=2).chat([{"role": "user", "content": "x"}]).text == "ok"
    assert calls["n"] == 2


def test_timeout_exhausts_retries_and_reports_clearly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, timeout=None: (_ for _ in ()).throw(TimeoutError("t"))
    )
    monkeypatch.setattr("time.sleep", lambda *_: None)

    with pytest.raises(LLMError) as info:
        _client(max_retries=2).chat([{"role": "user", "content": "x"}])
    assert "timeout" in str(info.value).lower()


def test_non_retryable_http_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """400/401 这类参数错，重试只会把同一个错误再犯一次。"""
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):  # noqa: ANN001
        calls["n"] += 1
        raise urllib.error.HTTPError("u", 400, "bad", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    with pytest.raises(LLMError):
        _client(max_retries=3).chat([{"role": "user", "content": "x"}])
    assert calls["n"] == 1


def test_json_repair_retries_then_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    """第一次回的是废话（无 JSON），第二次才给合法 JSON —— 修复机制要能兜住。"""
    replies = [_ok_payload("抱歉，我需要更多信息。"), _ok_payload('{"a": 1}')]
    state = {"i": 0}

    def fake_urlopen(req, timeout=None):  # noqa: ANN001
        idx = min(state["i"], len(replies) - 1)
        state["i"] += 1
        return _FakeResponse(replies[idx])

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda *_: None)

    data, _resp = _client().chat_json([{"role": "user", "content": "x"}])
    assert data == {"a": 1}
    assert state["i"] == 2
