"""ComfyUI 工作流图解析。

★ 为什么需要这个模块

规范 §8.3 要求「为每个工作流保存版本化配置，不要把节点 ID 散落在业务代码里」，
同时 §8.2 要求实际读取工作流 JSON 后才能填写 Manifest。

本模块的设计要点：**按 `class_type` 定位节点，而不是硬编码 `nodeId`。**

原因是 nodeId 极不稳定 —— 作者在编辑器里加一个节点、复制一次工作流，
编号就会整体变化。但 `class_type`（`LoadImage` / `TextEncodeQwenImage21` /
`SaveImage`）是节点功能的名字，改图不会改它。按 class_type 定位能大幅降低
「工作流版本漂移」这个规范 §22 列为首位的风险。

支持两种工作流格式：
  - **UI 格式**（编辑器导出）：`{"nodes": [{id, type, widgets_values, inputs}]}`
  - **API 格式**（RunningHub `getJsonApiFormat` 返回）：`{"<nodeId>": {class_type, inputs}}`
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

RESERVED_UI_KEYS = frozenset({"id", "revision", "last_node_id", "last_link_id", "links", "groups", "config", "extra", "version"})


class WorkflowFormatError(ValueError):
    """工作流 JSON 不是可识别的 ComfyUI 格式。"""


class NodeNotFound(LookupError):
    """按 class_type 找不到目标节点。"""


@dataclass(slots=True)
class WidgetField:
    """一个可写入的字段 —— 也就是 RunningHub `nodeInfoList` 里的一条。

    对应关系：`{nodeId: node_id, fieldName: field_name, fieldValue: value}`
    """

    slot: str  # 语义槽位名（由 Manifest 定义），如 "image_1" / "prompt"
    node_id: str
    class_type: str
    field_name: str
    #: 在 UI 格式 `widgets_values` 中的下标；API 格式为 None
    widget_index: int | None = None
    #: 当前值（用于冒烟对比与版本变更检测）
    current_value: Any = None

    def as_node_info(self, value: Any) -> dict[str, str]:
        """转成 RunningHub 的 nodeInfoList 条目。

        ⚠️ 图片类槽位的值必须是**文件名**（`fileName`）而不是 `download_url`，
        否则 `LoadImage` 会失败 —— 历史踩过一次完整返工。
        """
        return {
            "nodeId": self.node_id,
            "fieldName": self.field_name,
            "fieldValue": str(value),
        }


@dataclass(slots=True)
class WorkflowNode:
    node_id: str
    class_type: str
    title: str | None = None
    widget_names: list[str] = field(default_factory=list)
    widget_values: list[Any] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


class WorkflowGraph:
    """解析后的工作流图。不可变语义 —— 只读，不改原工作流。"""

    def __init__(self, raw: dict[str, Any], *, source_path: Path | None = None) -> None:
        self.raw = raw
        self.source_path = source_path
        self.nodes = self._parse_nodes(raw)
        if not self.nodes:
            raise WorkflowFormatError("workflow contains no nodes")

    # ------------------------------------------------------------------ 构造

    @classmethod
    def from_file(cls, path: str | Path) -> "WorkflowGraph":
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"workflow not found: {p}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise WorkflowFormatError(f"{p.name} is not valid JSON: {exc}") from exc
        return cls(raw, source_path=p)

    @staticmethod
    def _is_ui_format(raw: dict) -> bool:
        return isinstance(raw.get("nodes"), list)

    @staticmethod
    def _is_api_format(raw: dict) -> bool:
        if not raw:
            return False
        # API 格式：键是节点 id，值是 {class_type, inputs}
        sample = next(iter(raw.values()))
        return isinstance(sample, dict) and "class_type" in sample

    def _parse_nodes(self, raw: dict) -> list[WorkflowNode]:
        if self._is_ui_format(raw):
            return [self._parse_ui_node(n) for n in raw["nodes"]]
        if self._is_api_format(raw):
            return [self._parse_api_node(str(k), v) for k, v in raw.items()]
        raise WorkflowFormatError(
            "unrecognised workflow format: neither UI (nodes[]) nor API (class_type map)"
        )

    @staticmethod
    def _parse_ui_node(node: dict) -> WorkflowNode:
        inputs = node.get("inputs") or []
        names: list[str] = []
        for item in inputs:
            widget = item.get("widget")
            if isinstance(widget, dict) and widget.get("name"):
                names.append(str(widget["name"]))
            elif item.get("type") == "STRING" and item.get("name"):
                names.append(str(item["name"]))
        return WorkflowNode(
            node_id=str(node.get("id")),
            class_type=str(node.get("type")),
            title=node.get("title"),
            widget_names=names,
            widget_values=list(node.get("widgets_values") or []),
            raw=node,
        )

    @staticmethod
    def _parse_api_node(node_id: str, node: dict) -> WorkflowNode:
        inputs = node.get("inputs") or {}
        # API 格式里，标量输入即字段（连线输入是 [nodeId, slot] 二元列表）
        names = [
            k
            for k, v in inputs.items()
            if not (isinstance(v, list) and len(v) == 2 and isinstance(v[0], (str, int)))
        ]
        return WorkflowNode(
            node_id=node_id,
            class_type=str(node.get("class_type")),
            title=(node.get("_meta") or {}).get("title") if isinstance(node.get("_meta"), dict) else None,
            widget_names=names,
            widget_values=[inputs.get(n) for n in names],
            raw=node,
        )

    # ------------------------------------------------------------------ 查询

    def find(self, *class_types: str) -> list[WorkflowNode]:
        """按 class_type 找节点，保持原顺序（便于用 occurrence 区分同类型节点）。"""
        wanted = {c.lower() for c in class_types}
        return [n for n in self.nodes if n.class_type.lower() in wanted]

    def find_one(self, *class_types: str, occurrence: int = 0) -> WorkflowNode:
        found = self.find(*class_types)
        if len(found) <= occurrence:
            raise NodeNotFound(
                f"no node with class_type in {class_types} at occurrence {occurrence} "
                f"(found {len(found)})"
            )
        return found[occurrence]

    def class_type_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for n in self.nodes:
            counts[n.class_type] = counts.get(n.class_type, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

    # ------------------------------------------------------------------ 指纹

    def sha256(self) -> str:
        """工作流内容指纹 —— 规范 §8.3 要求用哈希锚定版本。

        对规范化 JSON 求哈希：键序变化不改变指纹，但任何一个参数改动都会变。
        """
        canonical = json.dumps(self.raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def structural_summary(self) -> dict[str, Any]:
        """结构摘要，用于生成 Manifest 与版本变更检测。"""
        return {
            "sha256": self.sha256(),
            "node_count": len(self.nodes),
            "class_types": self.class_type_counts(),
            "source": str(self.source_path) if self.source_path else None,
        }


def resolve_slot(
    graph: WorkflowGraph,
    *,
    slot: str,
    class_types: Iterable[str],
    field_name: str | None = None,
    occurrence: int = 0,
) -> WidgetField:
    """把一个语义槽位绑定到具体节点字段。

    Args:
        slot: 语义名，如 `image_1` / `prompt` / `seed`
        class_types: 候选 class_type（按顺序尝试）
        field_name: 优先匹配的字段名；None 表示取第一个可写字段
        occurrence: 同类型节点中的第几个（0 起）
    """
    node = graph.find_one(*class_types, occurrence=occurrence)

    candidates = [w for w in node.widget_names if w not in ("upload", "preview")]
    if not candidates:
        # 有些节点（如 LoadImage）把值只放在 widgets_values 里，
        # inputs 里没有 widget 描述。此时按 ComfyUI 约定用 field_name。
        if field_name is None:
            raise NodeNotFound(
                f"node {node.node_id} ({node.class_type}) exposes no writable field; "
                "specify field_name explicitly"
            )
        candidates = [field_name]

    chosen = field_name or candidates[0]
    if chosen not in candidates:
        raise NodeNotFound(
            f"field '{chosen}' not found on node {node.node_id} ({node.class_type}); "
            f"available: {candidates}"
        )

    index = candidates.index(chosen)
    current = node.widget_values[index] if index < len(node.widget_values) else None
    return WidgetField(
        slot=slot,
        node_id=node.node_id,
        class_type=node.class_type,
        field_name=chosen,
        widget_index=index,
        current_value=current,
    )
