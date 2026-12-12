"""工作流 Manifest：版本化配置 + 校验 + nodeInfoList 生成（规范 §8.3）。

Manifest 存在的意义是把「节点 ID」从业务代码里赶出去，集中到一个
可版本化、可校验、可冒烟的文件里。

三类校验（规范 §8.3「工作流发生变化时重新计算哈希、重新验证输入输出、执行冒烟」）：
  1. **哈希校验** —— 工作流 JSON 变了，Manifest 必须显式更新，不允许静默漂移
  2. **槽位校验** —— 每个声明的槽位必须能在工作流里解析到
  3. **必填校验** —— 每次调用前，声明的必填槽位必须有值
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from autodrama.providers.workflow.graph import (
    NodeNotFound,
    WidgetField,
    WorkflowGraph,
    resolve_slot,
)


class ManifestError(RuntimeError):
    """Manifest 与工作流不一致，或 Manifest 本身不合法。"""


class SlotUnresolved(ManifestError):
    """声明的槽位在工作流中找不到。"""


class MissingSlotValue(ManifestError):
    """必填槽位没有提供值。"""


@dataclass(slots=True)
class SlotSpec:
    """一个语义槽位的声明。"""

    name: str
    class_types: list[str]
    field_name: str | None = None
    occurrence: int = 0
    required: bool = True
    #: 值类型提示：text / image / number / enum
    kind: str = "text"
    description: str = ""

    @classmethod
    def from_dict(cls, name: str, d: dict) -> "SlotSpec":
        return cls(
            name=name,
            class_types=list(d.get("class_types") or []),
            field_name=d.get("field_name"),
            occurrence=int(d.get("occurrence", 0)),
            required=bool(d.get("required", True)),
            kind=str(d.get("kind", "text")),
            description=str(d.get("description", "")),
        )


@dataclass(slots=True)
class WorkflowManifest:
    workflow_key: str
    channel: str = "workflow"  # workflow | ai_app | model_api
    #: ⚠️ 未拿到真实 ID 前保持 None；禁止用占位值投产（规范 §0.1 第 4 条）
    workflow_id: str | None = None
    webapp_id: str | None = None
    base_url: str = "https://www.runninghub.ai"
    workflow_json_sha256: str | None = None
    workflow_version_note: str = ""
    slots: dict[str, SlotSpec] = field(default_factory=dict)
    output_slots: dict[str, SlotSpec] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)
    #: 校验后填入：slot -> 解析出的节点字段
    resolved: dict[str, WidgetField] = field(default_factory=dict, repr=False)

    # ------------------------------------------------------------------ 读写

    @classmethod
    def from_dict(cls, d: dict) -> "WorkflowManifest":
        if "workflow_key" not in d:
            raise ManifestError("manifest must declare workflow_key")
        return cls(
            workflow_key=str(d["workflow_key"]),
            channel=str(d.get("channel", "workflow")),
            workflow_id=d.get("workflow_id"),
            webapp_id=d.get("webapp_id"),
            base_url=str(d.get("base_url", "https://www.runninghub.ai")),
            workflow_json_sha256=d.get("workflow_json_sha256"),
            workflow_version_note=str(d.get("workflow_version_note", "")),
            slots={k: SlotSpec.from_dict(k, v) for k, v in (d.get("slots") or {}).items()},
            output_slots={
                k: SlotSpec.from_dict(k, v) for k, v in (d.get("outputs") or {}).items()
            },
            limits=dict(d.get("limits") or {}),
        )

    @classmethod
    def load(cls, path: str | Path) -> "WorkflowManifest":
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"manifest not found: {p}")
        text = p.read_text(encoding="utf-8")
        if p.suffix.lower() in (".yaml", ".yml"):
            try:
                import yaml  # 可选依赖
            except ImportError as exc:  # pragma: no cover
                raise ManifestError(
                    "PyYAML is required to read .yaml manifests; "
                    "use .json or install pyyaml"
                ) from exc
            data = yaml.safe_load(text)
        else:
            data = json.loads(text)
        return cls.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_key": self.workflow_key,
            "channel": self.channel,
            "workflow_id": self.workflow_id,
            "webapp_id": self.webapp_id,
            "base_url": self.base_url,
            "workflow_json_sha256": self.workflow_json_sha256,
            "workflow_version_note": self.workflow_version_note,
            "slots": {
                k: {
                    "class_types": v.class_types,
                    "field_name": v.field_name,
                    "occurrence": v.occurrence,
                    "required": v.required,
                    "kind": v.kind,
                    "description": v.description,
                }
                for k, v in self.slots.items()
            },
            "outputs": {k: {"class_types": v.class_types} for k, v in self.output_slots.items()},
            "limits": self.limits,
        }

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return p

    # ------------------------------------------------------------------ 校验

    def verify(self, graph: WorkflowGraph, *, strict_hash: bool = True) -> dict[str, Any]:
        """校验 Manifest 与实际工作流是否一致。

        返回校验报告。不一致时抛 ManifestError，**不允许带病继续**。
        """
        report: dict[str, Any] = {
            "workflow_key": self.workflow_key,
            "actual_sha256": graph.sha256(),
            "declared_sha256": self.workflow_json_sha256,
            "slots": {},
            "warnings": [],
        }

        if strict_hash and self.workflow_json_sha256:
            if self.workflow_json_sha256 != graph.sha256():
                raise ManifestError(
                    f"workflow hash mismatch for {self.workflow_key}: "
                    f"declared={self.workflow_json_sha256[:12]}… "
                    f"actual={graph.sha256()[:12]}…\n"
                    "工作流已变更。请重新校验输入输出并更新 Manifest —— 禁止静默覆盖。"
                )
        elif not self.workflow_json_sha256:
            report["warnings"].append("manifest has no workflow_json_sha256 (unverified)")

        self.resolved.clear()
        for name, spec in self.slots.items():
            try:
                wf = resolve_slot(
                    graph,
                    slot=name,
                    class_types=spec.class_types,
                    field_name=spec.field_name,
                    occurrence=spec.occurrence,
                )
            except NodeNotFound as exc:
                report["slots"][name] = {"ok": False, "error": str(exc)}
                raise SlotUnresolved(f"slot '{name}' unresolved: {exc}") from exc
            self.resolved[name] = wf
            report["slots"][name] = {
                "ok": True,
                "node_id": wf.node_id,
                "class_type": wf.class_type,
                "field_name": wf.field_name,
                "current_value": _short(wf.current_value),
            }

        for name, spec in self.output_slots.items():
            try:
                node = graph.find_one(*spec.class_types, occurrence=spec.occurrence)
            except NodeNotFound as exc:
                raise SlotUnresolved(f"output slot '{name}' unresolved: {exc}") from exc
            report.setdefault("outputs", {})[name] = {
                "node_id": node.node_id,
                "class_type": node.class_type,
            }

        if not self.workflow_id and not self.webapp_id and self.channel != "model_api":
            report["warnings"].append(
                "workflow_id / webapp_id 未填写 —— 不可用于生产，仅可做本地校验"
            )
        report["ready_for_production"] = bool(
            self.workflow_id or self.webapp_id or self.channel == "model_api"
        )
        return report

    # ------------------------------------------------------------------ 调用

    def build_node_info_list(self, values: dict[str, Any]) -> list[dict[str, str]]:
        """按 Manifest 把语义值翻译成 RunningHub 的 nodeInfoList。

        ★ 这个函数是整套适配器的收口点：上层只说「我要设 image_1 和 prompt」，
          由它负责翻译成 `{nodeId, fieldName, fieldValue}`。
        """
        if not self.resolved:
            raise ManifestError(
                "manifest not verified yet — call verify(graph) before building requests"
            )

        missing = [
            name
            for name, spec in self.slots.items()
            if spec.required and name not in values
        ]
        if missing:
            raise MissingSlotValue(f"missing required slots: {missing}")

        infos: list[dict[str, str]] = []
        for name, value in values.items():
            wf = self.resolved.get(name)
            if wf is None:
                raise ManifestError(f"unknown slot '{name}' (not declared in manifest)")
            infos.append(wf.as_node_info(value))
        return infos

    def describe(self) -> str:
        lines = [
            f"workflow_key = {self.workflow_key}",
            f"channel      = {self.channel}",
            f"workflow_id  = {self.workflow_id or '<UNSET>'}",
            f"webapp_id    = {self.webapp_id or '<UNSET>'}",
            "",
            "slots:",
        ]
        for name, spec in self.slots.items():
            wf = self.resolved.get(name)
            loc = f"node={wf.node_id} field={wf.field_name}" if wf else "<unresolved>"
            req = "required" if spec.required else "optional"
            lines.append(f"  {name:16s} {spec.kind:7s} {req:8s} {loc}")
        return "\n".join(lines)


def _short(value: Any, limit: int = 40) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


# ---------------------------------------------------------------------- 自动生成

#: 已知工作流的槽位声明模板。
#: 这些声明是从**真实工作流 JSON** 里读出来的（`D:\整合包\qwen image2.1`），
#: 不是猜的。等 RunningHub 上的 workflowId 到位，只需填 ID 即可投产。
KNOWN_SLOT_TEMPLATES: dict[str, dict[str, dict]] = {
    "qwen_image21_i2i": {
        "image_1": {
            "class_types": ["LoadImage"],
            "field_name": "image",
            "occurrence": 0,
            "kind": "image",
            "description": "参考图 1（通常是角色设定图）",
        },
        "image_2": {
            "class_types": ["LoadImage"],
            "field_name": "image",
            "occurrence": 1,
            "kind": "image",
            "required": False,
            "description": "参考图 2（通常是场景参考）",
        },
        "prompt": {
            "class_types": ["TextEncodeQwenImage21"],
            "field_name": "prompt",
            "kind": "text",
            "description": "正向提示词",
        },
        "resolution": {
            "class_types": ["TextEncodeQwenImage21"],
            "field_name": "resolution",
            "kind": "number",
            "required": False,
            "description": "输出边长（实测默认 1024）",
        },
    },
    "qwen_image21_t2i": {
        "prompt": {
            "class_types": ["TextEncodeQwenImage21"],
            "field_name": "prompt",
            "kind": "text",
        },
        "aspect_ratio": {
            "class_types": ["ResolutionSelector"],
            "field_name": "aspect_ratio",
            "kind": "enum",
            "required": False,
        },
    },
}


def generate_manifest(
    graph: WorkflowGraph,
    *,
    workflow_key: str,
    base_url: str = "https://www.runninghub.ai",
    workflow_id: str | None = None,
    webapp_id: str | None = None,
    slot_template: dict[str, dict] | None = None,
    output_class_types: dict[str, list[str]] | None = None,
    limits: dict[str, Any] | None = None,
) -> WorkflowManifest:
    """从真实工作流图生成 Manifest（规范 §8.2「必须实际读取工作流 JSON 后填写」）。"""
    slots_raw = slot_template or KNOWN_SLOT_TEMPLATES.get(workflow_key, {})
    manifest = WorkflowManifest(
        workflow_key=workflow_key,
        workflow_id=workflow_id,
        webapp_id=webapp_id,
        base_url=base_url,
        workflow_json_sha256=graph.sha256(),
        workflow_version_note=f"auto-generated from {graph.source_path or 'in-memory graph'}",
        slots={k: SlotSpec.from_dict(k, v) for k, v in slots_raw.items()},
        output_slots={
            k: SlotSpec(name=k, class_types=v)
            for k, v in (
                output_class_types or {"image": ["SaveImage", "SaveImageAdvanced"]}
            ).items()
        },
        limits=limits or {"timeout_seconds": 900, "max_attempts": 2},
    )
    # 立即校验，避免生成一个解析不了的 Manifest
    manifest.verify(graph, strict_hash=False)
    return manifest
