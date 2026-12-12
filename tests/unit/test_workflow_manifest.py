"""工作流解析与 Manifest 单测（规范 §16.1：工作流 Manifest 验证）。

夹具是**真实的 Qwen-Image-2.1 ComfyUI 工作流**（来自 boss 的本地整合包），
不是手写的玩具 JSON —— 用真数据测才有意义。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autodrama.providers.workflow.graph import (
    NodeNotFound,
    WorkflowFormatError,
    WorkflowGraph,
    resolve_slot,
)
from autodrama.providers.workflow.manifest import (
    ManifestError,
    MissingSlotValue,
    SlotUnresolved,
    WorkflowManifest,
    generate_manifest,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
I2I = FIXTURES / "qwen_image21_i2i.json"
T2I = FIXTURES / "qwen_image21_t2i.json"

requires_fixtures = pytest.mark.skipif(
    not I2I.exists(), reason="qwen workflow fixture missing"
)


# --------------------------------------------------------------------- 图解析


@requires_fixtures
def test_parses_ui_format_workflow():
    g = WorkflowGraph.from_file(I2I)
    assert len(g.nodes) == 20
    assert g.source_path == I2I


@requires_fixtures
def test_finds_nodes_by_class_type_not_node_id():
    """★ 核心设计：按 class_type 定位，nodeId 变了也能找到。"""
    g = WorkflowGraph.from_file(I2I)
    loaders = g.find("LoadImage")
    assert len(loaders) == 2
    assert {n.class_type for n in loaders} == {"LoadImage"}


@requires_fixtures
def test_occurrence_disambiguates_same_class_type():
    g = WorkflowGraph.from_file(I2I)
    first = g.find_one("LoadImage", occurrence=0)
    second = g.find_one("LoadImage", occurrence=1)
    assert first.node_id != second.node_id


@requires_fixtures
def test_missing_node_raises():
    g = WorkflowGraph.from_file(I2I)
    with pytest.raises(NodeNotFound):
        g.find_one("NoSuchNodeType")


@requires_fixtures
def test_hash_is_stable_and_sensitive():
    g1 = WorkflowGraph.from_file(I2I)
    g2 = WorkflowGraph.from_file(I2I)
    assert g1.sha256() == g2.sha256(), "同一文件必须产生同一指纹"

    # 改动任意一个参数，指纹必须变化
    raw = json.loads(I2I.read_text(encoding="utf-8"))
    raw["nodes"][0]["widgets_values"] = ["changed.png", "image"]
    g3 = WorkflowGraph(raw)
    assert g3.sha256() != g1.sha256(), "工作流内容变化必须改变指纹"


def test_rejects_unrecognisable_format():
    with pytest.raises(WorkflowFormatError):
        WorkflowGraph({"totally": "wrong"})


def test_parses_api_format():
    """RunningHub 的 getJsonApiFormat 返回 API 格式，必须同样能解析。"""
    api = {
        "3": {"class_type": "LoadImage", "inputs": {"image": "a.png", "upload": "image"}},
        "6": {"class_type": "TextEncodeQwenImage21", "inputs": {"prompt": "hi", "clip": ["4", 0]}},
    }
    g = WorkflowGraph(api)
    assert len(g.nodes) == 2
    node = g.find_one("TextEncodeQwenImage21")
    # 连线输入（二元列表）不应被当成可写字段
    assert "clip" not in node.widget_names
    assert "prompt" in node.widget_names


# --------------------------------------------------------------------- 槽位


@requires_fixtures
def test_resolve_slot_maps_semantic_name_to_node_field():
    g = WorkflowGraph.from_file(I2I)
    wf = resolve_slot(g, slot="prompt", class_types=["TextEncodeQwenImage21"], field_name="prompt")
    assert wf.field_name == "prompt"
    assert wf.class_type == "TextEncodeQwenImage21"


@requires_fixtures
def test_resolve_slot_unknown_field_is_rejected():
    g = WorkflowGraph.from_file(I2I)
    with pytest.raises(NodeNotFound, match="not found on node"):
        resolve_slot(g, slot="x", class_types=["TextEncodeQwenImage21"], field_name="nonexistent")


@requires_fixtures
def test_node_info_uses_filename_not_url():
    """★ 工作流通道的图片槽位必须传 fileName，不能传 download_url。"""
    g = WorkflowGraph.from_file(I2I)
    wf = resolve_slot(g, slot="image_1", class_types=["LoadImage"], field_name="image")
    info = wf.as_node_info("openapi/abc.jpg")
    assert info["fieldValue"] == "openapi/abc.jpg"
    assert "http" not in info["fieldValue"]
    assert set(info) == {"nodeId", "fieldName", "fieldValue"}


# --------------------------------------------------------------------- Manifest


@requires_fixtures
def test_generate_manifest_from_real_workflow():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i")

    assert m.workflow_json_sha256 == g.sha256()
    assert set(m.slots) == {"image_1", "image_2", "prompt", "resolution"}
    assert set(m.resolved) == {"image_1", "image_2", "prompt", "resolution"}
    # 未拿到真实 ID 时不得声称可投产
    assert m.workflow_id is None


@requires_fixtures
def test_manifest_warns_when_workflow_id_unset():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i")
    report = m.verify(g, strict_hash=False)
    assert report["ready_for_production"] is False
    assert any("workflow_id" in w for w in report["warnings"])


@requires_fixtures
def test_manifest_ready_when_workflow_id_present():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i", workflow_id="1234567890")
    report = m.verify(g, strict_hash=False)
    assert report["ready_for_production"] is True


@requires_fixtures
def test_hash_mismatch_blocks_silent_drift():
    """工作流被改动后，旧 Manifest 必须报错而不是静默继续。"""
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i", workflow_id="wf1")

    raw = json.loads(I2I.read_text(encoding="utf-8"))
    raw["nodes"][0]["widgets_values"] = ["mutated.png", "image"]
    tampered = WorkflowGraph(raw)

    with pytest.raises(ManifestError, match="hash mismatch"):
        m.verify(tampered, strict_hash=True)


@requires_fixtures
def test_build_node_info_list_translates_semantic_slots():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i")

    infos = m.build_node_info_list(
        {
            "image_1": "openapi/char_01.jpg",
            "image_2": "openapi/scene.png",
            "prompt": "雨夜天台",
            "resolution": 1024,
        }
    )
    by_field = {(i["nodeId"], i["fieldName"]): i["fieldValue"] for i in infos}
    assert by_field[("489", "image")] == "openapi/char_01.jpg"
    assert by_field[("490", "image")] == "openapi/scene.png"
    assert by_field[("471", "prompt")] == "雨夜天台"
    assert by_field[("471", "resolution")] == "1024"


@requires_fixtures
def test_build_node_info_list_requires_mandatory_slots():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i")
    with pytest.raises(MissingSlotValue, match="image_1"):
        m.build_node_info_list({"prompt": "只有提示词"})


@requires_fixtures
def test_optional_slots_can_be_omitted():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i")
    infos = m.build_node_info_list({"image_1": "a.jpg", "prompt": "p"})
    assert len(infos) == 2  # image_2 与 resolution 是可选的


@requires_fixtures
def test_unknown_slot_is_rejected():
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i")
    with pytest.raises(ManifestError, match="unknown slot"):
        m.build_node_info_list({"image_1": "a.jpg", "prompt": "p", "bogus": 1})


@requires_fixtures
def test_build_before_verify_is_rejected():
    g = WorkflowGraph.from_file(I2I)
    m = WorkflowManifest.from_dict(
        {
            "workflow_key": "x",
            "slots": {"prompt": {"class_types": ["TextEncodeQwenImage21"], "field_name": "prompt"}},
        }
    )
    with pytest.raises(ManifestError, match="not verified"):
        m.build_node_info_list({"prompt": "p"})


@requires_fixtures
def test_manifest_roundtrip_json(tmp_path: Path):
    g = WorkflowGraph.from_file(I2I)
    m = generate_manifest(g, workflow_key="qwen_image21_i2i", workflow_id="wf-42")
    out = m.save(tmp_path / "qwen_i2i.json")

    reloaded = WorkflowManifest.load(out)
    assert reloaded.workflow_key == m.workflow_key
    assert reloaded.workflow_id == "wf-42"
    assert reloaded.workflow_json_sha256 == g.sha256()

    report = reloaded.verify(g)
    assert report["ready_for_production"] is True


@requires_fixtures
def test_unresolved_slot_reports_clearly():
    g = WorkflowGraph.from_file(I2I)
    m = WorkflowManifest.from_dict(
        {
            "workflow_key": "bad",
            "slots": {"prompt": {"class_types": ["NonexistentNode"], "field_name": "x"}},
        }
    )
    with pytest.raises(SlotUnresolved, match="prompt"):
        m.verify(g, strict_hash=False)


@requires_fixtures
def test_t2i_workflow_resolves_aspect_ratio():
    g = WorkflowGraph.from_file(T2I)
    m = generate_manifest(g, workflow_key="qwen_image21_t2i")
    assert "aspect_ratio" in m.resolved
    assert m.resolved["aspect_ratio"].field_name == "aspect_ratio"
