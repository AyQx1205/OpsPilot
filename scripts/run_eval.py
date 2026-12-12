"""离线评测：意图/槽位/策略判定三层指标（确定性、无数据库、无网络）。

评测口径与 pytest 一致：`LLM_MODE=rule`（规则实现），证据由场景文件给出，
时间冻结在场景指定的时刻，因此同一个 commit 的评测结果可复现。

用法：
    python scripts/run_eval.py             # 运行并写 evals/report.md
    python scripts/run_eval.py --json      # 额外打印 JSON 汇总
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agent.llm.rule_based import RuleBasedLLM  # noqa: E402
from app.agent.nodes.understanding import compute_missing_fields  # noqa: E402
from app.core import clock  # noqa: E402
from app.core.clock import FrozenClock  # noqa: E402
from app.services.policy_engine import (  # noqa: E402
    Evidence,
    ProjectFacts,
    blocking_codes,
    evaluate,
)

SCENARIOS_PATH = ROOT / "evals" / "scenarios.json"
REPORT_PATH = ROOT / "evals" / "report.md"
DEFAULT_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

METRIC_NAMES = (
    "intent",
    "project",
    "draft_types",
    "payload",
    "missing_fields",
    "decision",
    "risk_level",
    "blocking_code",
)


@dataclass
class ScenarioResult:
    scenario_id: str
    group: str
    checks: dict[str, bool] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(self.checks.values())


def load_scenarios() -> list[dict[str, Any]]:
    return json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))


def build_drafts(extraction: Any) -> list[dict[str, Any]]:
    return [
        {"type": item.type, "payload": dict(item.payload), "depends_on_index": None}
        for item in extraction.requests
    ]


def flatten_payload(drafts: list[dict[str, Any]]) -> dict[str, Any]:
    flattened: dict[str, Any] = {}
    for draft in drafts:
        for key, value in draft["payload"].items():
            flattened[f"{draft['type']}.{key}"] = value
    return flattened


def build_evidence(scenario: dict[str, Any], drafts: list[dict[str, Any]]) -> Evidence:
    raw = scenario.get("evidence") or {}
    quota = raw.get("quota") or {
        "fits": True,
        "remaining": {"cpu": 8.0, "memory_gb": 16.0, "count": 4},
    }
    evidence = Evidence()
    for index, draft in enumerate(drafts):
        if draft["type"] == "resource":
            evidence.quota[index] = quota
        elif draft["type"] == "deploy":
            item = raw.get("deployment") or {
                "service_name": draft["payload"].get("service_name"),
                "env": draft["payload"].get("env"),
                "available_versions": ["v1.3.8", "v1.3.9", "v1.4.2"],
                "status": "idle",
            }
            evidence.deployment[index] = [item]
        elif draft["type"] == "permission":
            evidence.members[index] = raw.get("members") or [
                {"user_id": 5, "username": "erin", "role": "developer"}
            ]
        if raw.get("duplicate"):
            evidence.duplicate[index] = raw["duplicate"]
    return evidence


def run_scenario(scenario: dict[str, Any], llm: RuleBasedLLM) -> ScenarioResult:
    expect = scenario["expect"]
    project_def = scenario.get("project") or {}
    result = ScenarioResult(scenario_id=scenario["id"], group=scenario.get("group", "misc"))

    extraction = llm.extract(scenario["input"])
    drafts = build_drafts(extraction)
    slots: dict[str, Any] = {}
    if extraction.project_code:
        slots["project_code"] = extraction.project_code
    missing = compute_missing_fields(drafts, slots, None)

    result.checks["intent"] = extraction.intent == expect["intent"]
    if not result.checks["intent"]:
        result.failures.append(f"intent: 期望 {expect['intent']}，实际 {extraction.intent}")

    result.checks["project"] = extraction.project_code == expect.get("project_code")
    if not result.checks["project"]:
        result.failures.append(
            f"project_code: 期望 {expect.get('project_code')}，实际 {extraction.project_code}"
        )

    actual_types = sorted(draft["type"] for draft in drafts)
    expected_types = sorted(expect.get("draft_types", []))
    result.checks["draft_types"] = actual_types == expected_types
    if not result.checks["draft_types"]:
        result.failures.append(f"draft_types: 期望 {expected_types}，实际 {actual_types}")

    flattened = flatten_payload(drafts)
    payload_ok = all(flattened.get(key) == value for key, value in expect.get("payload", {}).items())
    for key in expect.get("payload_has", []):
        payload_ok = payload_ok and bool(flattened.get(key))
    result.checks["payload"] = payload_ok
    if not payload_ok:
        expected = {key: flattened.get(key) for key in expect.get("payload", {})}
        result.failures.append(f"payload: 期望 {expect.get('payload')}，实际 {expected}")

    result.checks["missing_fields"] = set(missing) == set(expect.get("missing_fields", []))
    if not result.checks["missing_fields"]:
        result.failures.append(
            f"missing_fields: 期望 {expect.get('missing_fields')}，实际 {missing}"
        )

    if expect["decision"] == "clarify":
        result.checks["decision"] = bool(missing)
        result.checks["risk_level"] = True
        result.checks["blocking_code"] = True
        if not result.checks["decision"]:
            result.failures.append("decision: 期望进入追问，但 missing_fields 为空")
        return result

    project = None
    if project_def.get("code"):
        project = ProjectFacts(
            project_id=1,
            code=project_def["code"],
            env=project_def.get("env", "staging"),
            owner_id=1,
            actor_role=project_def.get("actor_role"),
        )
    now = datetime.fromisoformat(scenario["now"]) if scenario.get("now") else DEFAULT_NOW
    report = evaluate(
        drafts=drafts,
        project=project,
        evidence=build_evidence(scenario, drafts),
        now=now,
    )

    result.checks["decision"] = report["decision"] == expect["decision"]
    if not result.checks["decision"]:
        result.failures.append(f"decision: 期望 {expect['decision']}，实际 {report['decision']}")

    if "risk_level" in expect:
        result.checks["risk_level"] = report["risk_level"] == expect["risk_level"]
        if not result.checks["risk_level"]:
            result.failures.append(
                f"risk_level: 期望 {expect['risk_level']}，实际 {report['risk_level']}"
            )
    else:
        result.checks["risk_level"] = True

    codes = blocking_codes(report)
    if expect["decision"] == "deny":
        if "blocking_any" in expect:
            ok = any(code in codes for code in expect["blocking_any"])
        else:
            ok = bool(codes) and codes[0] == expect.get("blocking_code")
        result.checks["blocking_code"] = ok
        if not ok:
            result.failures.append(
                f"blocking_code: 期望 {expect.get('blocking_any') or expect.get('blocking_code')}，实际 {codes}"
            )
    else:
        result.checks["blocking_code"] = not codes
        if codes:
            result.failures.append(f"blocking_code: 期望无阻断，实际 {codes}")
    return result


def summarize(results: list[ScenarioResult]) -> dict[str, Any]:
    total = len(results)
    metrics = {
        name: sum(1 for item in results if item.checks.get(name)) / total for name in METRIC_NAMES
    }
    scenario_accuracy = sum(1 for item in results if item.passed) / total
    return {
        "total": total,
        "passed": sum(1 for item in results if item.passed),
        "scenario_accuracy": scenario_accuracy,
        "metrics": metrics,
    }


def write_report(results: list[ScenarioResult], summary: dict[str, Any]) -> None:
    lines = [
        "# OpsPilot 评测报告",
        "",
        f"- 场景数：{summary['total']}，整场景通过：{summary['passed']}",
        f"- 整场景准确率：{summary['scenario_accuracy']:.1%}",
        f"- 生成时间：{clock.now().isoformat()}",
        "- 口径：`LLM_MODE=rule`（确定性规则实现），策略证据由场景给定，时间冻结",
        "",
        "## 指标",
        "",
        "| 指标 | 准确率 | 说明 |",
        "|---|---|---|",
    ]
    descriptions = {
        "intent": "意图识别（5 分类）",
        "project": "项目编码解析",
        "draft_types": "申请类型集合",
        "payload": "关键槽位抽取（cpu/memory/版本/权限码等）",
        "missing_fields": "缺失参数判定（决定是否追问）",
        "decision": "策略决策（allow/need_approval/deny/clarify）",
        "risk_level": "风险等级",
        "blocking_code": "首个阻断码",
    }
    for name in METRIC_NAMES:
        lines.append(f"| {name} | {summary['metrics'][name]:.1%} | {descriptions[name]} |")

    failures = [item for item in results if not item.passed]
    lines.extend(["", "## 未通过场景", ""])
    if not failures:
        lines.append("无。")
    else:
        lines.extend(["| 场景 | 分组 | 失败原因 |", "|---|---|---|"])
        for item in failures:
            lines.append(
                f"| {item.scenario_id} | {item.group} | {'；'.join(item.failures)} |"
            )
    lines.append("")
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="运行离线评测并生成报告")
    parser.add_argument("--json", action="store_true", help="额外打印 JSON 汇总")
    parser.add_argument("--no-report", action="store_true", help="不写 evals/report.md（供测试使用）")
    args = parser.parse_args()

    scenarios = load_scenarios()
    llm = RuleBasedLLM()
    previous = clock.default_clock()
    clock.set_default_clock(FrozenClock(DEFAULT_NOW))
    try:
        results = [run_scenario(scenario, llm) for scenario in scenarios]
    finally:
        clock.set_default_clock(previous)

    summary = summarize(results)
    if not args.no_report:
        write_report(results, summary)

    print(f"scenarios: {summary['total']}  passed: {summary['passed']}")
    for name in METRIC_NAMES:
        print(f"  {name:<16} {summary['metrics'][name]:.1%}")
    if not args.no_report:
        print(f"report: {REPORT_PATH}")
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    if summary["passed"] != summary["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
