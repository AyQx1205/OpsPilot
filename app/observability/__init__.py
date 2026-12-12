"""可观测性层：Langfuse Trace / 节点 span（阶段八）。"""

from __future__ import annotations

from app.observability.tracing import Observation, build_observation

__all__ = ["Observation", "build_observation"]
