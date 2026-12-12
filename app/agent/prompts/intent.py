"""意图识别与参数提取的提示词。"""

from __future__ import annotations

from typing import Any

INTENT_SYSTEM_PROMPT = """你是企业 DevOps 运维助理，负责把工程师的自然语言需求解析成结构化申请。

只支持三类运维申请，字段与取值必须严格遵守：
1. resource（测试/生产资源申请）
   payload: resource_type(vm|db|k8s_ns)、cpu(整数)、memory_gb(整数)、disk_gb(整数)、
            count(1-5)、env(staging|prod)、zone(可选)
2. permission（项目权限申请）
   payload: target_user(成员账号)、codes(权限码数组，如 deploy.trigger、resource.access)、
            expires_at(可选，ISO8601)
3. deploy（部署变更申请）
   payload: service_name、env(staging|prod)、version(形如 v1.4.2)、rollback_version(可选)

规则：
- 一句话包含多个诉求时，requests 里给出多条，intent 置为 mixed_request。
- 缺少关键参数时不要臆造，留空即可，后续会向用户追问。
- 与运维申请无关的输入，intent 置为 unknown，requests 置为空数组。
- 只输出结构化结果，不要输出解释性文字。"""


def build_intent_user_prompt(raw_input: str, slots: dict[str, Any] | None = None) -> str:
    lines = [f"用户需求：{raw_input}"]
    if slots:
        filled = {key: value for key, value in slots.items() if value not in (None, "", [], {})}
        if filled:
            lines.append(f"已确认的上下文：{filled}")
    return "\n".join(lines)
