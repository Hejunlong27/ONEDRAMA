"""部署自检脚本的测试。

重点不是「检查项全通过」，而是：**缺东西时必须报出来，且不崩**。
自检脚本本身崩掉，比没有自检更糟 —— 用户会以为环境没问题。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load_preflight():
    spec = importlib.util.spec_from_file_location("preflight", _ROOT / "scripts" / "preflight.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # 必须先登记进 sys.modules：preflight 用了 `from __future__ import annotations`，
    # dataclass 解析字符串注解时会去 sys.modules 找所属模块，缺了就 None.__dict__ 报错。
    sys.modules["preflight"] = module
    spec.loader.exec_module(module)
    return module


pf = _load_preflight()


def test_report_worst_picks_the_most_severe_level() -> None:
    rep = pf.Report()
    rep.add("a", "ok", "")
    rep.add("b", "warn", "")
    assert rep.worst == "warn"
    rep.add("c", "blocker", "")
    assert rep.worst == "blocker"


def test_report_with_no_checks_is_ok() -> None:
    assert pf.Report().worst == "ok"
    assert pf.Report().blockers == []


def test_disk_free_returns_minus_one_for_missing_path(tmp_path: Path) -> None:
    assert pf._gb(tmp_path / "does-not-exist") == -1.0
    assert pf._gb(tmp_path) > 0


def test_python_check_passes_on_current_interpreter() -> None:
    rep = pf.Report()
    pf.check_python(rep)
    check = rep.checks[0]
    # 本机是 3.11+；若真低于 3.11 这项就应该报阻断，断言随之失效才是对的
    expected = "ok" if sys.version_info >= (3, 11) else "blocker"
    assert check.level == expected


def test_missing_ffmpeg_is_blocker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf.shutil, "which", lambda name: None)
    rep = pf.Report()
    pf.check_ffmpeg(rep)
    assert [c.level for c in rep.checks] == ["blocker", "blocker"]


def test_font_check_warns_when_fc_list_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf.shutil, "which", lambda name: None)
    rep = pf.Report()
    pf.check_fonts(rep)
    assert rep.checks[0].level == "warn"
    assert "fontconfig" in rep.checks[0].fix


def test_font_check_blocks_when_no_cjk_family(monkeypatch: pytest.MonkeyPatch) -> None:
    """有 fontconfig 但没有任何中文字体：这是阻断项，成片会整片方框。"""
    monkeypatch.setattr(pf.shutil, "which", lambda name: "/usr/bin/fc-list")
    monkeypatch.setattr(pf, "_run", lambda cmd, timeout=8.0: (0, "DejaVu Sans\nLiberation Serif\n"))
    rep = pf.Report()
    pf.check_fonts(rep)
    assert rep.checks[0].level == "blocker"
    assert "fonts-noto-cjk" in rep.checks[0].fix


def test_font_check_passes_with_noto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf.shutil, "which", lambda name: "/usr/bin/fc-list")
    monkeypatch.setattr(pf, "_run", lambda cmd, timeout=8.0: (0, "DejaVu Sans\nNoto Sans CJK SC\n"))
    rep = pf.Report()
    pf.check_fonts(rep)
    assert rep.checks[0].level == "ok"


def test_gpu_blocks_when_smi_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf.shutil, "which", lambda name: None)
    rep = pf.Report()
    pf.check_gpu(rep)
    assert rep.checks[0].level == "blocker"


def test_gpu_parses_name_and_vram(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(
        pf, "_run", lambda cmd, timeout=8.0: (0, "NVIDIA GeForce RTX 4090 D, 24564 MiB, 550.54\n")
    )
    rep = pf.Report()
    pf.check_gpu(rep, min_gb=8.0)
    assert rep.checks[0].level == "ok"
    assert rep.platform["vram_gb"] == pytest.approx(24.0, abs=0.1)
    assert "4090" in rep.platform["gpu_name"]


def test_tela_missing_binary_is_blocker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TELA_HOME", str(tmp_path / "tela"))
    rep = pf.Report()
    pf.check_tela(rep)
    assert rep.checks[0].level == "blocker"
    assert "Releases" in rep.checks[0].fix


def test_tela_preset_without_spark_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """preset 少 spark=on 不报阻断（能跑），但会导致 attention dense —— 必须提醒。"""
    home = tmp_path / "tela"
    (home / "bin").mkdir(parents=True)
    (home / "presets").mkdir()
    exe = home / "bin" / ("tela.exe" if sys.platform == "win32" else "tela")
    exe.write_text("", encoding="utf-8")
    (home / "presets" / "onedrama.txt").write_text("checkpoint=a\nlora=b:knots=c\n", encoding="utf-8")

    monkeypatch.setenv("TELA_HOME", str(home))
    monkeypatch.setattr(pf, "_run", lambda cmd, timeout=8.0: (0, "tela 0.5.20"))
    rep = pf.Report()
    pf.check_tela(rep)
    levels = {c.name: c.level for c in rep.checks}
    assert levels["tela 二进制"] == "ok"
    assert levels["tela preset"] == "warn"
    assert any("spark" in c.detail for c in rep.checks)


def test_tela_models_lists_missing_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    monkeypatch.setenv("TELA_MODELS", str(root))
    rep = pf.Report()
    pf.check_tela_models(rep)
    assert rep.checks[0].level == "blocker"
    # 从 TELA_REQUIRED 取而不是写死文件名：换量化档（pruned/int8、int4/int8）时
    # 写死的断言会变成假失败，逼着人去改测试，而测试本身没测出任何东西。
    first = next(iter(pf.TELA_REQUIRED)).split("/")[-1]
    assert first in rep.checks[0].detail


def test_tela_models_rejects_truncated_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """文件在但大小远小于预期 = 下载没完成。只判存在会让它跑到加载才炸。"""
    root = tmp_path / "models"
    target = root / next(iter(pf.TELA_REQUIRED))
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x" * 1024)
    monkeypatch.setenv("TELA_MODELS", str(root))

    rep = pf.Report()
    pf.check_tela_models(rep)
    detail = " ".join(c.detail for c in rep.checks)
    assert "不完整" in detail or "只有" in detail


def test_llm_key_missing_warns_not_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    rep = pf.Report()
    pf.check_llm_key(rep)
    assert rep.checks[0].level == "warn"


def test_code_check_blocks_on_bad_root(tmp_path: Path) -> None:
    rep = pf.Report()
    pf.check_code(rep, tmp_path)
    assert rep.checks[0].level == "blocker"


def test_json_output_is_valid(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """`--json` 输出必须能被部署脚本解析。"""
    import json

    monkeypatch.setattr(sys, "argv", ["preflight.py", "--json", "--work", "."])
    code = pf.main()
    out = capsys.readouterr().out
    data = json.loads(out)
    assert set(data) == {"worst", "ok", "platform", "checks"}
    assert code in (0, 1)
