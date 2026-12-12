"""导出工作流图。

产物：
- docs/graph.mmd：Mermaid 文本（离线可读，随仓库提交）
- docs/graph.png：渲染图（依赖 mermaid.ink，网络不可用时跳过，不影响主流程）

用法：python scripts/export_graph.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.graph import build_graph  # noqa: E402
from app.agent.llm.rule_based import RuleBasedLLM  # noqa: E402

DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"


def main() -> None:
    graph = build_graph(llm=RuleBasedLLM())
    drawable = graph.get_graph()

    mermaid_path = DOCS_DIR / "graph.mmd"
    mermaid_path.write_text(drawable.draw_mermaid(), encoding="utf-8")
    print(f"mermaid written: {mermaid_path}")

    try:
        png = drawable.draw_mermaid_png()
    except Exception as exc:  # 渲染依赖外网，失败不影响交付
        print(f"png skipped: {type(exc).__name__}: {exc}")
        return
    png_path = DOCS_DIR / "graph.png"
    png_path.write_bytes(png)
    print(f"png written: {png_path}")


if __name__ == "__main__":
    main()
