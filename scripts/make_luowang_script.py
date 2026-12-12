"""为《罗网》生成解说漫口播稿（一次性脚本，产出 script/lines.json）。

约束：
1. 解说漫是**旁白讲述**，不是逐句复述原文 —— 只保留钩子和关键信息。
2. 原文含露骨/暴力描写，口播稿必须**克制处理**：用结果和情绪暗示，
   不写具体性行为细节。过审是硬要求，平台对这类内容零容忍。
3. 每条 18~40 字，短句为主，方便配音节奏与字幕切分。
4. 带 emotion 标注（IndexTTS 走 8 维向量，这里的自然语言会转成向量）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import dotenv_values  # noqa: E402

from autodrama.providers.llm.client import LLMClient  # noqa: E402

PROJECT = ROOT / "work" / "projects" / "luowang"
SOURCE = PROJECT / "source" / "text.md"
OUT = PROJECT / "script" / "lines.json"

SYSTEM = """你是竖屏解说漫的资深口播编剧。把小说原文改写成旁白解说稿。

硬要求：
1. 输出 JSON：{"lines":[{"text":"...","emotion":"..."}]}
2. 每条 text 18~40 个汉字，口语化，短句，有钩子感；用"他/她"第三人称旁白，不要用"你"。
3. 条数 26~34 条，按原文顺序覆盖全章，开头必须抓人，结尾留悬念。
4. emotion 用一句话描述该句的表演方式（例：「压低声音，带点阴冷」「急促，尾音发颤」「疲惫，气声重」）。
5. **内容红线**：原文包含性暴力与肢体暴力。禁止描写任何性行为细节、身体部位、辱骂性词汇。
   一律改为克制的后果与情绪暗示，例如「那扇门关上之后，他在里面待了整整一夜」
   「第二天下午他才醒过来，镜子里的人他几乎不敢认」。暴力也只写结果不写过程。
6. 保留这些关键信息：房卡 1314、玫瑰皇后酒店、两年、拍卖会那幅画、遗产与毕业条件、
   爷爷楚凡桑、墓园初遇、何小煜被打断肋骨、锁被换掉回不了家。
7. 语言风格：短促、冷、带一点命运感。不要书面语长句，不要总结陈词式的说教。"""


def main() -> int:
    env = dotenv_values(ROOT / ".env")
    api_key = (env.get("LLM_API_KEY") or "").strip()
    base_url = (env.get("LLM_BASE_URL") or "").strip()
    model = (env.get("LLM_MODEL") or "qwen-plus").strip()
    if not api_key:
        print("× .env 里没有 LLM_API_KEY", file=sys.stderr)
        return 2

    text = SOURCE.read_text(encoding="utf-8")
    print(f"原文 {len(text)} 字，请求 {model} …", flush=True)

    client = LLMClient(base_url=base_url, api_key=api_key, model=model)
    resp = client.chat(
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"原文如下：\n\n{text}"},
        ],
        json_mode=True,
        temperature=0.75,
        max_tokens=6000,
    )
    data = json.loads(resp.text)
    lines = data.get("lines") or []
    if not lines:
        print("× 模型没返回 lines", file=sys.stderr)
        return 3

    payload = []
    for i, item in enumerate(lines, 1):
        payload.append(
            {
                "shot_id": f"shot_{i:03d}",
                "order_index": i,
                "text": str(item.get("text", "")).strip(),
                "emotion": str(item.get("emotion", "")).strip(),
                "pacing": "hook" if i == 1 else ("fast" if i % 5 == 0 else "normal"),
                "speaker": "narrator",
            }
        )
    payload = [p for p in payload if p["text"]]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"lines": payload}, ensure_ascii=False, indent=2), encoding="utf-8")

    chars = sum(len(p["text"]) for p in payload)
    usage = client.usage_summary()
    print(f"√ {len(payload)} 条 / {chars} 字 → {OUT}")
    print(f"  token: {usage}")
    for p in payload[:6]:
        print(f"  {p['order_index']:02d}. {p['text']}  [{p['emotion']}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
