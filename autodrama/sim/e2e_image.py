"""本地 ComfyUI + Qwen-Image-2.1 出图测试。

跑通这条链路后，故事引擎产出的镜头提示词就能直接变成分镜图，
不再需要占位图。

链路：
    读 API 格式工作流 → 覆盖提示词/种子 → POST /prompt
      → 轮询 /history → 取回图片 → 校验尺寸

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.e2e_image
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from autodrama.core import paths
from autodrama.providers.image.comfyui import (
    ComfyUIClient,
    ComfyUINotRunning,
    override_inputs,
)
from autodrama.services.media_probe import ProbeError, probe

SEP = "=" * 76
WORKFLOW = Path("C:/Users/15274/Desktop/Qwen image2.1，1分钟出图！！！.json")
OUT = paths.OUTPUT_ROOT / "experiments" / "images"
STORY = Path("D:/编程/ONEDRAMA/storage/story_demo/story_package.json")

#: 从工作流里实测读出的节点 id 与字段名（见脚本输出，不是猜的）
NODE_PROMPT = "6"    # PrimitiveStringMultiline.value
NODE_SEED = "10"     # Seed (rgthree).seed


def _title(t: str) -> None:
    print(f"\n{SEP}\n{t}\n{SEP}")


def run_one(client: ComfyUIClient, workflow: dict, prompt: str | None, seed: int,
            tag: str) -> dict:
    overrides: dict = {NODE_SEED: {"seed": seed}}
    if prompt:
        overrides[NODE_PROMPT] = {"value": prompt}

    wf = override_inputs(workflow, overrides)
    t0 = time.time()
    pid = client.queue_prompt(wf)
    print(f"  提交成功 prompt_id={pid}")

    entry = client.wait_for(pid, timeout=900, poll=2.0)
    elapsed = time.time() - t0

    errors = ComfyUIClient.extract_errors(entry)
    images = ComfyUIClient.extract_images(entry)
    if errors:
        print(f"  ❌ ComfyUI 报错: {errors}")
    if not images:
        print(f"  ❌ 没有产出图片（{elapsed:.1f}s）")
        return {"tag": tag, "ok": False, "elapsed": elapsed, "errors": errors}

    saved: list[str] = []
    for i, img in enumerate(images):
        dest = OUT / tag / f"{tag}_{i:02d}.png"
        client.download_image(img, dest)
        try:
            info = probe(dest)
            print(f"  ✅ {dest.name}  {info.resolution}  {info.size_bytes/1024:.0f} KB")
        except ProbeError as exc:
            print(f"  ⚠️ {dest.name} 无法解析: {exc}")
        saved.append(str(dest))

    print(f"  出图耗时 {elapsed:.1f}s")
    return {"tag": tag, "ok": True, "elapsed": round(elapsed, 1),
            "images": saved, "count": len(images)}


def main() -> int:
    _title("0. 前置检查")
    client = ComfyUIClient("http://127.0.0.1:8188")
    try:
        h = client.health()
    except ComfyUINotRunning as exc:
        print(f"  ❌ {exc}")
        return 1
    print(f"  ComfyUI: {'✅' if h.get('running') else '❌'}  {json.dumps(h, ensure_ascii=False)}")
    if not h.get("running"):
        return 1
    if not WORKFLOW.exists():
        print(f"  ❌ 找不到工作流 {WORKFLOW}")
        return 1

    raw = json.loads(WORKFLOW.read_text(encoding="utf-8"))
    print(f"  工作流: {WORKFLOW.name}  节点数 {len(raw)}")

    # ------------------------------------------------------------------ 1. 链路验证
    _title("1. 链路验证（用工作流自带提示词，只换种子）")
    r1 = run_one(client, raw, None, 12345, "link_test")
    if not r1["ok"]:
        print("\n  ❌ 基础链路未通，先解决这个")
        return 2

    # ------------------------------------------------------------------ 2. 真实分镜
    _title("2. 用故事引擎的真实分镜提示词出图")
    results = [r1]
    if STORY.exists():
        pkg = json.loads(STORY.read_text(encoding="utf-8"))
        shots: list[dict] = []
        for ch in pkg.get("chapters", []):
            for sc in ch.get("scenes", []):
                for s in sc.get("shots", []):
                    shots.append(s)
        # 只取前 3 个有分镜提示词的镜头，控制耗时
        picked = [s for s in shots if s.get("image_prompt")][:3]
        print(f"  从故事包取 {len(picked)} 个镜头（共 {len(shots)} 个）\n")
        for i, s in enumerate(picked):
            print(f"  --- {s['shot_id']}  [{s.get('strategy')}]")
            print(f"      提示词: {s['image_prompt'][:70]}...")
            r = run_one(client, raw, s["image_prompt"], 20000 + i, s["shot_id"])
            results.append(r)
            if not r["ok"]:
                print("      ⚠️ 该镜头失败，继续下一个")
    else:
        print(f"  ⚠️ 故事包不存在（{STORY}），跳过。先跑 autodrama.sim.e2e_story")

    # ------------------------------------------------------------------ 3. 汇总
    _title("3. 汇总")
    ok = [r for r in results if r["ok"]]
    print(f"  成功 {len(ok)} / {len(results)}")
    if ok:
        times = [r["elapsed"] for r in ok]
        print(f"  出图耗时: 平均 {sum(times)/len(times):.1f}s  "
              f"最快 {min(times):.1f}s  最慢 {max(times):.1f}s")
    for r in results:
        mark = "✅" if r["ok"] else "❌"
        print(f"    {mark} {r['tag']:28} {r.get('elapsed', '?')}s  {r.get('count', 0)} 张")

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "image_report.json").write_text(
        json.dumps({"results": results}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n  报告: {OUT / 'image_report.json'}")
    print(f"  图片: {OUT}")
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
