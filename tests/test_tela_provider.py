"""tela Provider 的单元测试。

只测纯逻辑（帧对齐 / 日志解析 / 参数映射 / 错误归因 / 后端选择），
**不跑真实渲染** —— 一次 294 帧要 238 秒，放进单测会让整套测试失去意义。

真实渲染的验证放在 `scripts/verify_tela.py`（手工执行、结果写进 docs）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from autodrama.providers.video.tela import (
    TelaError,
    TelaNotReady,
    TelaProvider,
    parse_perf,
    round_up_frames,
)

#: 取自 294 帧真实渲染的日志，用于验证解析器而不是验证想象力。
PERF_LOG_SAMPLE = """
[terse]
[tela:perf] event=weight_spill reason=tight_host_ram impact=nvme_stream
stages prompt_ms=45.3 sheet_ms=0.0 keyframe_ms=263.5 guide_ms=0.0 sound_ms=0.0 pack_ms=79.9 restore_ms=30.3 sample_ms=209134.6 decode_ms=24915.8
render · render · 12.2 s at 0.40 MP · 237.9 s (DiT 209.0 · encode 2.7 · decode 24.9 · other 1.3) · 19.4 s per output second
[tela:perf] qkv_chunk=ON quant_norm=ON swiglu_quant=ON cuda_graph=OFF(disabled) enc=2.67s dit=209.03s vae=24.92s total=237.90s peak_mib=6995
"""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (5, 5),
        (1, 5),
        (22, 22),
        (72, 73),  # 向下不合法，必须向上到 73
        (73, 73),
        (100, 107),  # 17*5+5=90 不够，下一个是 107
        (123, 124),
        (294, 294),  # 17*17+5
        (295, 311),
    ],
)
def test_round_up_frames_aligns_to_17k_plus_5(raw: int, expected: int) -> None:
    """帧数必须是 17k+5，否则 tela 内部取整会让日志 duration 与预期对不上。"""
    assert round_up_frames(raw) == expected


def test_round_up_frames_is_monotonic() -> None:
    """对齐后的值不得小于请求值 —— 否则会「少渲染」。"""
    for n in range(1, 400):
        assert round_up_frames(n) >= min(n, 5)


def test_parse_perf_extracts_real_numbers() -> None:
    perf = parse_perf(PERF_LOG_SAMPLE)
    assert perf["total_seconds"] == pytest.approx(237.90)
    assert perf["out_seconds"] == pytest.approx(12.2)
    assert perf["seconds_per_output_second"] == pytest.approx(19.4)
    assert perf["megapixels"] == pytest.approx(0.40)
    # 逐 token 的 k=v 也要能取到，供排障时对齐显存峰值
    assert perf["peak_mib"] == "6995"
    # enc/dit/vae 在同一行里以空格分隔，也要能解析出来
    assert {"enc", "dit", "vae"} <= set(perf)


def test_parse_perf_returns_empty_on_garbage() -> None:
    """解析失败返回空字典而不是抛异常：性能留档缺失不该把成功判成失败。"""
    assert parse_perf("完全不是 tela 的输出") == {}


def test_parse_perf_skips_box_drawing_lines() -> None:
    """HUD 的制表符行里也有 `=`，但那是装饰，不该污染指标。"""
    text = "   : = +####   gpu        RTX 4060 Laptop GPU (sm_89, 8.6 GB) | int8.base\n"
    assert "gpu" not in parse_perf(text)


def _provider(tmp_path: Path) -> TelaProvider:
    return TelaProvider(home=tmp_path, models=tmp_path / "models", cache=tmp_path / "cache")


def test_assert_ready_reports_missing_binary(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    with pytest.raises(TelaNotReady, match="找不到 tela 可执行文件"):
        provider.assert_ready()


def test_assert_ready_reports_missing_preset(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir(parents=True)
    (tmp_path / "bin" / "tela.exe").write_bytes(b"stub")
    (tmp_path / "models").mkdir()
    provider = _provider(tmp_path)
    with pytest.raises(TelaNotReady, match="找不到 preset"):
        provider.assert_ready()


def test_assert_ready_passes_when_all_present(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir(parents=True)
    (tmp_path / "bin" / "tela.exe").write_bytes(b"stub")
    (tmp_path / "models").mkdir()
    (tmp_path / "presets").mkdir()
    (tmp_path / "presets" / "onedrama.txt").write_text("spark=on\n", encoding="utf-8")
    _provider(tmp_path).assert_ready()


def test_build_argv_maps_all_semantic_fields(tmp_path: Path) -> None:
    from autodrama.providers.video.comfy_video import VideoRequest

    provider = _provider(tmp_path)
    request = VideoRequest(
        shot_id="shot_001",
        prompt="走廊灯灭",
        output_path=tmp_path / "out.mp4",
        first_frame=tmp_path / "frame.png",
        seed=7,
        duration_seconds=3.0,
        width=480,
        height=864,
        fps=24,
        extra={
            "quant": {"dit": "int8", "text": "w4a8", "vae-video-dec": "int8"},
            "audio": "generate",
        },
    )
    argv = provider.build_argv(request)

    assert argv[1] == "render"
    assert "--preset" in argv and provider.preset in argv
    # 分辨率走显式 WxH，而不是让 tela 用默认 0.92mp
    assert "--size" in argv and "480x864" in argv
    # 3.0s × 24fps = 72 → 必须被对齐到 73
    assert argv[argv.index("--frames") + 1] == "73"
    assert argv[argv.index("--seed") + 1] == "7"
    assert argv[argv.index("--quant") + 1] == "dit=int8"
    # 首帧必须传绝对路径：tela 的 cwd 是 self.home，相对路径会解析到错地方
    assert Path(argv[argv.index("--first-frame") + 1]).is_absolute()
    assert argv[-2] == "-o" and Path(argv[-1]).is_absolute()


def test_build_argv_rejects_empty_prompt(tmp_path: Path) -> None:
    from autodrama.providers.video.comfy_video import VideoRequest

    provider = _provider(tmp_path)
    with pytest.raises(TelaError, match="prompt 为空"):
        provider.build_argv(
            VideoRequest(shot_id="s", prompt="   ", output_path=tmp_path / "o.mp4")
        )


def test_size_prefers_explicit_width_height(tmp_path: Path) -> None:
    from autodrama.providers.video.comfy_video import VideoRequest

    provider = _provider(tmp_path)
    request = VideoRequest(
        shot_id="s",
        prompt="p",
        output_path=tmp_path / "o.mp4",
        width=736,
        height=1312,
        extra={"size": "480x864"},
    )
    assert provider._size_of(request) == "736x1312"


def test_classify_maps_known_failures(tmp_path: Path) -> None:
    """错误归因必须来自实测见过的报错文本，不能是猜的关键词。"""
    from autodrama.providers.video.tela import TelaRun

    provider = _provider(tmp_path)

    cases = [
        (TelaRun([], -9, 1.0, "l", {}, ""), "timeout"),
        (
            TelaRun([], 2, 1.0, "l", {}, "tela: unknown option 'metadata'"),
            "bad_arguments",
        ),
        (TelaRun([], 1, 1.0, "l", {}, "CUDA out of memory"), "gpu_oom"),
        (TelaRun([], 1, 1.0, "l", {}, "no space left on device"), "disk_full"),
        (TelaRun([], 1, 1.0, "l", {}, "something else"), "render_failed"),
    ]
    for run, expected in cases:
        code, message = provider._classify(run, tmp_path / "o.mp4")
        assert code == expected
        assert message


def test_backend_auto_falls_back_to_comfy_when_tela_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tela 只是更快，不是唯一路径：缺件时必须退回 comfy 而不是让流水线停摆。

    这里必须 mock 掉 `assert_ready` —— 否则测试结果会依赖「本机装没装 tela」，
    在 CI 上是绿的、开发机上是红的（或者反过来），这种测试比没有更糟。
    """
    from autodrama.providers.video import tela as tela_mod
    from autodrama.services import production

    def _raise(self: object) -> None:
        raise tela_mod.TelaNotReady("模拟：本机未安装 tela")

    monkeypatch.setattr(tela_mod.TelaProvider, "assert_ready", _raise)

    class _Ctx:
        options: dict = {}

    assert production._video_backend_name(_Ctx()) == "comfy"


def test_backend_auto_prefers_tela_when_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """就绪时 auto 必须选 tela —— 它是快 1.75 倍的那条路径。"""
    from autodrama.providers.video import tela as tela_mod
    from autodrama.services import production

    monkeypatch.setattr(tela_mod.TelaProvider, "assert_ready", lambda self: None)

    class _Ctx:
        options: dict = {}

    assert production._video_backend_name(_Ctx()) == "tela"


def test_backend_explicit_values() -> None:
    from autodrama.services import production

    class _Ctx:
        def __init__(self, value: str) -> None:
            self.options = {"video_backend": value}

    assert production._video_backend_name(_Ctx("comfy")) == "comfy"
    assert production._video_backend_name(_Ctx("comfyui")) == "comfy"
    assert production._video_backend_name(_Ctx("tela")) == "tela"
    with pytest.raises(production.StageError):
        production._video_backend_name(_Ctx("nonsense"))
