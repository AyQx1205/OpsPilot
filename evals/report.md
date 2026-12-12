# OpsPilot 评测报告

- 场景数：27，整场景通过：27
- 整场景准确率：100.0%
- 生成时间：2026-12-12T10:43:06.577332+00:00
- 口径：`LLM_MODE=rule`（确定性规则实现），策略证据由场景给定，时间冻结

## 指标

| 指标 | 准确率 | 说明 |
|---|---|---|
| intent | 100.0% | 意图识别（5 分类） |
| project | 100.0% | 项目编码解析 |
| draft_types | 100.0% | 申请类型集合 |
| payload | 100.0% | 关键槽位抽取（cpu/memory/版本/权限码等） |
| missing_fields | 100.0% | 缺失参数判定（决定是否追问） |
| decision | 100.0% | 策略决策（allow/need_approval/deny/clarify） |
| risk_level | 100.0% | 风险等级 |
| blocking_code | 100.0% | 首个阻断码 |

## 未通过场景

无。
