"""GitHub Actions CI 配置的本地静态契约测试。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def load() -> tuple[str, dict[str, Any]]:
    text = WORKFLOW.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return text, data


def test_workflow_triggers_permissions_and_concurrency() -> None:
    text, data = load()
    triggers = data.get("on", data.get(True))
    assert triggers == {"push": None, "pull_request": None}
    assert data["permissions"] == {"contents": "read"}
    assert "pull_request_target" not in text
    assert "secrets." not in text
    concurrency = data["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    assert "github.ref" in concurrency["group"]


def test_all_jobs_have_timeouts_and_trusted_actions() -> None:
    text, data = load()
    assert set(data["jobs"]) == {
        "static-and-unit",
        "integration",
        "compose-static",
        "compose-smoke",
    }
    for name, job in data["jobs"].items():
        assert isinstance(job["timeout-minutes"], int), name
        assert job["timeout-minutes"] > 0
    uses = [line.strip() for line in text.splitlines() if line.strip().startswith("- uses:")]
    assert uses, "CI 必须包含 actions"
    assert all("actions/checkout@" in line or "actions/setup-python@" in line for line in uses)
    for line in uses:
        match = re.search(r"@([0-9a-f]{40})\s", line)
        assert match is not None, f"Action 必须固定 40 位 commit SHA：{line}"
        assert "  # v" in line, f"固定 SHA 时必须注释主版本：{line}"
        assert not re.search(r"@v\d+", line), f"不得使用可变 Tag：{line}"
    # 不使用额外第三方 Action
    assert len({line.split("@", 1)[0] for line in uses}) == 2
    assert "permissions: write" not in text


def test_static_job_runs_ruff_mypy_and_unit_tests() -> None:
    _, data = load()
    commands = "\n".join(
        step.get("run", "") for step in data["jobs"]["static-and-unit"]["steps"]
    )
    assert "ruff check app tests scripts migrations" in commands
    assert "mypy app" in commands
    assert "pytest tests/unit -q" in commands
    assert 'pip install -e ".[dev]"' in commands


def test_integration_job_uses_services_and_runs_full_pytest() -> None:
    _, data = load()
    job = data["jobs"]["integration"]
    services = job["services"]
    assert services["postgres"]["image"] == "postgres:16"
    assert "127.0.0.1:15432:5432" in services["postgres"]["ports"]
    assert services["redis"]["image"] == "redis:7"
    assert "127.0.0.1:16379:6379" in services["redis"]["ports"]
    for name in ("postgres", "redis"):
        assert "--health-cmd" in services[name]["options"]
    env = job["env"]
    for key in (
        "TEST_POSTGRES_PASSWORD",
        "TEST_REDIS_PASSWORD",
        "TEST_DATABASE_URL",
        "TEST_REDIS_URL",
    ):
        assert key in env
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    # 完整 pytest：不得通过 --ignore/-k 隐藏应用自身失败
    assert "pytest -q" in commands
    assert "--ignore" not in commands


def test_migrate_wait_uses_all_containers_and_current_project() -> None:
    _, data = load()
    smoke_cmds = "\n".join(
        step.get("run", "") for step in data["jobs"]["compose-smoke"]["steps"]
    )
    # migrate 成功后容器已停止，必须用 --all 才能查到
    assert "ps --all -q migrate" in smoke_cmds or "ps -a -q migrate" in smoke_cmds
    assert "com.docker.compose.project" in smoke_cmds
    assert "COMPOSE_PROJECT_NAME" in smoke_cmds
    assert ".State.ExitCode" in smoke_cmds


def test_compose_jobs_build_and_smoke_with_isolated_project() -> None:
    _, data = load()
    static = data["jobs"]["compose-static"]
    static_cmds = "\n".join(step.get("run", "") for step in static["steps"])
    assert "pytest tests/integration/test_compose_env.py -q" in static_cmds
    assert "docker build" in static_cmds
    assert "docker push" not in static_cmds
    assert "rendered-compose" in static_cmds

    smoke = data["jobs"]["compose-smoke"]
    assert set(smoke["needs"]) == {"static-and-unit", "integration", "compose-static"}
    smoke_cmds = "\n".join(step.get("run", "") for step in smoke["steps"])
    assert "docker compose" in smoke_cmds
    assert "/readyz" in smoke_cmds
    assert "/healthz" in smoke_cmds
    assert "scripts/seed_demo.py" in smoke_cmds
    assert "docker kill" in smoke_cmds
    assert smoke["env"]["COMPOSE_PROJECT_NAME"].startswith("opspilot-ci-")
    assert "down -v" in smoke_cmds
    assert "--profile milvus" not in smoke_cmds
    # 失败时必须输出诊断信息
    assert "logs --no-color" in smoke_cmds
