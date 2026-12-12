"""OpsPilot：基于 LangGraph 与 MCP 的智能 DevOps 自动化运维 Agent 平台。"""

from app.core.compat import configure_event_loop_policy

__version__ = "0.1.0"

# 在任何入口（uvicorn / Celery / 脚本 / 测试）import app 包时即完成事件循环适配，
# 保证 psycopg 异步（LangGraph checkpointer）在 Windows 上可用。
configure_event_loop_policy()
