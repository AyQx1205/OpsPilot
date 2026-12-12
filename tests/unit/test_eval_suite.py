"""评测套件回归：27 个场景必须全部通过（脚本退出码 0）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_eval_scenarios_all_pass() -> None:
    completed = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "run_eval.py"), "--no-report"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "passed: 27" in completed.stdout
    assert "intent           100.0%" in completed.stdout
