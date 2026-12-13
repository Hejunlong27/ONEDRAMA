"""把 ComfyUI 的「UI 格式」工作流转成「API 格式」，并自动生成参数映射草稿。

## 为什么需要这个脚本

ComfyUI 只有前端能把 UI 工作流导成 API 格式（菜单「导出 (API)」），
但那个按钮藏在子菜单里，且导出的 JSON 里节点 id 是字符串、参数散落各处 ——
要接到自动化流水线上还得手工找出「哪个 node 的哪个字段是提示词」。

这个脚本做两件事：

    python scripts/ui2api.py "工作流.json" --name minimax_h3
    → workflows/video/minimax_h3.api.json     （可直接 POST /prompt）
    → workflows/video/minimax_h3.mapping.json （参数语义 → node_id.field 草稿）

## 转换规则（与 ComfyUI 前端 graphToPrompt 对齐）

- `node.inputs[i].link` 有值 → 写成 `[源 node_id, 源 slot]`，注意 **源 slot 用 0**
  是错的：要从 `links` 表里查到真正的输出槽位。
- 没有 link 的输入 → 从 `widgets_values` 按名字顺序取值。
- `Reroute` 节点透传；`PrimitiveNode` 的值内联到下游。
- 无法转换的节点会在报告里列出来，**不静默丢弃**。

## mapping 草稿怎么用

脚本只负责「猜」：含 text 类输入且内容最长的节点判为提示词，
`LoadImage` 判为首帧，`RandomNoise`/`Seed` 判为 seed，
输出视频的节点判为产物节点。**猜错的必须人工改 json** —— 所以草稿里
每个绑定都带了 `_reason` 说明依据。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = PROJECT_ROOT / "workflows" / "video"

#: 这些节点的输出槽位需要透传而不是引用
PASSTHROUGH_TYPES = {"Reroute", "PrimitiveNode", "Note", "MarkdownNote"}


def fetch_object_info(base_url: str, timeout: int = 30) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/object_info"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"/object_info 返回异常: {str(data)[:200]}")
    return data


def load_object_info(path: Path | None, base_url: str | None) -> dict[str, Any]:
    if path:
        return json.loads(path.read_text(encoding="utf-8"))
    if base_url:
        return fetch_object_info(base_url)
    raise RuntimeError(
        "需要 ComfyUI 的 /object_info 才能判断输入顺序。两种给法：\n"
        "  1. --base-url http://127.0.0.1:8188   （ComfyUI 正在运行）\n"
        "  2. --object-info oi.json             （之前 curl 保存过的一份）"
    )


def widget_names(node_type: str, object_info: dict[str, Any]) -> list[str]:
    """按 INPUT_TYPES 声明顺序返回全部 widget 型输入名（不含连线型输入）。"""
    info = object_info.get(node_type) or {}
    inputs = info.get("input") or {}
    names: list[str] = []
    for section in ("required", "optional"):
        block = inputs.get(section) or {}
        for name, spec in block.items():
            if not isinstance(spec, (list, tuple)) or not spec:
                continue
            kind = spec[0]
            # 连线型输入在 UI json 里是 inputs[i].link，不占 widgets_values
            if isinstance(kind, str) and kind.upper() in {
                "MODEL", "CLIP", "VAE", "LATENT", "IMAGE", "MASK", "AUDIO",
                "CONDITIONING", "CONTROL_NET", "STYLE_MODEL", "SIGMAS", "SAMPLER",
                "GUIDER", "NOISE", "UPSCALE_MODEL", "CLIP_VISION", "VIDEO",
            }:
                continue
            names.append(name)
            # 种子类输入在 UI 里会多带一个 control_after_generate 值
            options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
            if options.get("control_after_generate"):
                names.append("control_after_generate")
    return names


def build_prompt(ui: dict[str, Any], object_info: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """UI 图 → API prompt。返回 (prompt, 未转换节点说明)。"""
    nodes = {n["id"]: n for n in ui.get("nodes", []) if "id" in n}
    links = {}
    for link in ui.get("links", []):
        # [link_id, from_node, from_slot, to_node, to_slot, type]
        if isinstance(link, list) and len(link) >= 6:
            links[link[0]] = {"from": link[1], "from_slot": link[2]}

    prompt: dict[str, Any] = {}
    problems: list[str] = []

    for node_id, node in nodes.items():
        node_type = node.get("type", "")
        if node_type in ("Note", "MarkdownNote"):
            continue
        if node_type == "Reroute":
            continue

        inputs: dict[str, Any] = {}
        declared = widget_names(node_type, object_info)
        values = list(node.get("widgets_values") or [])
        if isinstance(node.get("widgets_values"), dict):
            # 少数节点用字典存 widget（如 rgthree 的 Seed）
            for key, value in node["widgets_values"].items():
                inputs[key] = value
            values = []

        value_cursor = 0
        for item in node.get("inputs") or []:
            name = item.get("name")
            if not isinstance(name, str):
                continue
            link_id = item.get("link")
            if link_id is not None and link_id in links:
                src = links[link_id]
                inputs[name] = [str(src["from"]), src["from_slot"]]
                continue
            if item.get("widget") or name in declared:
                if value_cursor < len(values):
                    inputs[name] = values[value_cursor]
                    value_cursor += 1

        # 补齐「UI 里没显式列出但影响执行」的 widget（如未连线的 LoadImage 文件名）
        for name in declared[value_cursor:]:
            if name in inputs or value_cursor >= len(values):
                break
            inputs[name] = values[value_cursor]
            value_cursor += 1

        if node_type == "PrimitiveNode":
            # PrimitiveNode 不进入 prompt，它的值会被下游通过 link 引用时内联
            prompt[str(node_id)] = {"class_type": node_type, "inputs": inputs}
            continue

        prompt[str(node_id)] = {
            "class_type": node_type,
            "inputs": inputs,
            "_meta": {"title": node.get("title") or node_type},
        }

        if node_type not in object_info:
            problems.append(f"节点 {node_id} 类型 {node_type} 不在 object_info 里（自定义节点未装？）")

    # Reroute 折叠：Reroute 本身不产生节点，它只是把上游连线转接给下游。
    # 不折叠的后果是下游引用指向一个已被删掉的 id，ComfyUI 提交时报
    # `node 173 not in prompt`——而且要翻半天才发现是 Reroute。
    reroute_src: dict[str, tuple[str, int]] = {}
    for node_id, node in nodes.items():
        if node.get("type") != "Reroute":
            continue
        for item in node.get("inputs") or []:
            link_id = item.get("link")
            if link_id in links:
                src = links[link_id]
                reroute_src[str(node_id)] = (str(src["from"]), src["from_slot"])

    def _resolve(nid: str, slot: int) -> list:
        seen: set[str] = set()
        while nid in reroute_src and nid not in seen:
            seen.add(nid)
            nid, slot = reroute_src[nid]
        return [nid, slot]

    for node in prompt.values():
        for name, value in list((node.get("inputs") or {}).items()):
            if isinstance(value, list) and len(value) == 2 and str(value[0]) in reroute_src:
                node["inputs"][name] = _resolve(str(value[0]), int(value[1]))

    # PrimitiveNode 内联：把引用它的地方替换成常量
    primitives = {
        nid: node["inputs"] for nid, node in prompt.items()
        if prompt[nid]["class_type"] == "PrimitiveNode"
    }
    for nid, node in list(prompt.items()):
        if node["class_type"] == "PrimitiveNode":
            prompt.pop(nid)
            continue
        for name, value in list(node["inputs"].items()):
            if isinstance(value, list) and len(value) == 2 and str(value[0]) in primitives:
                src = primitives[str(value[0])]
                const = src.get("value") or src.get("string") or next(iter(src.values()), None)
                if const is not None:
                    node["inputs"][name] = const

    return prompt, problems


def guess_mapping(prompt: dict[str, Any]) -> dict[str, Any]:
    """按启发式猜语义键。每条都带 _reason，方便人工核对。"""
    mapping: dict[str, Any] = {"output_nodes": [], "required_models": []}
    text_candidates: list[tuple[int, str, str]] = []
    seed_candidates: list[tuple[str, str]] = []

    for node_id, node in prompt.items():
        ctype = node["class_type"]
        inputs = node.get("inputs") or {}

        for field, value in inputs.items():
            if not isinstance(value, str):
                continue
            low = field.lower()
            if ctype == "LoadImage" or low in ("image", "image_path", "filename"):
                if ".png" in value or ".jpg" in value or ".webp" in value or ctype == "LoadImage":
                    mapping.setdefault(
                        "first_frame",
                        {"node_id": node_id, "field": field, "_reason": "LoadImage 类节点，判为首帧"},
                    )
            if any(k in low for k in ("text", "prompt", "description", "string")):
                if len(value) > 20:
                    text_candidates.append((len(value), node_id, field))

        if ctype in ("RandomNoise", "Seed", "Seed (rgthree)") or "seed" in ctype.lower():
            for field in inputs:
                if "seed" in field.lower() or field == "noise_seed":
                    seed_candidates.append((node_id, field))

        if any(k in ctype.lower() for k in ("savevideo", "videocombine", "createvideo", "saveanimated")):
            mapping["output_nodes"].append(node_id)

        for value in inputs.values():
            if isinstance(value, str) and value.endswith((".safetensors", ".pth", ".ckpt", ".gguf")):
                mapping["required_models"].append(value)

    if text_candidates:
        text_candidates.sort(reverse=True)
        _, node_id, field = text_candidates[0]
        mapping["prompt"] = {
            "node_id": node_id,
            "field": field,
            "_reason": f"含文本且最长的输入（{text_candidates[0][0]} 字符），判为提示词",
        }
    if seed_candidates:
        node_id, field = seed_candidates[0]
        mapping["seed"] = {"node_id": node_id, "field": field, "_reason": "随机噪声/种子节点"}

    mapping["required_models"] = sorted(set(mapping["required_models"]))
    return mapping


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ComfyUI UI 工作流 → API 工作流 + 映射草稿")
    parser.add_argument("workflow", type=Path, help="UI 格式工作流 json")
    parser.add_argument("--name", required=True, help="输出名（不含扩展名），如 minimax_h3")
    parser.add_argument("--base-url", default="http://127.0.0.1:8188", help="ComfyUI 地址")
    parser.add_argument("--object-info", type=Path, default=None, help="离线的 object_info json")
    parser.add_argument("--out-dir", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)

    ui = json.loads(args.workflow.read_text(encoding="utf-8"))
    if "nodes" not in ui:
        print(f"× {args.workflow} 不像 UI 格式（缺 nodes 字段）。API 格式无需转换。", file=sys.stderr)
        return 2

    object_info = load_object_info(args.object_info, args.base_url)
    prompt, problems = build_prompt(ui, object_info)
    if not prompt:
        print("× 转换结果为空", file=sys.stderr)
        return 3

    args.out_dir.mkdir(parents=True, exist_ok=True)
    api_path = args.out_dir / f"{args.name}.api.json"
    map_path = args.out_dir / f"{args.name}.mapping.json"
    api_path.write_text(json.dumps(prompt, ensure_ascii=False, indent=2), encoding="utf-8")
    mapping = guess_mapping(prompt)
    map_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"√ API 工作流: {api_path}  ({len(prompt)} 节点)")
    print(f"√ 映射草稿:   {map_path}")
    print("  语义键: " + ", ".join(k for k in mapping if not k.startswith("_")))
    if mapping.get("output_nodes"):
        print(f"  产物节点: {mapping['output_nodes']}")
    if problems:
        print("⚠ 需人工核对：")
        for item in problems:
            print(f"  - {item}")
    print("\n下一步：打开 mapping.json 改掉猜错的绑定（每条都有 _reason 说明依据）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
