"""条款号提取单测：中文上下文与版本号边界。"""

from __future__ import annotations

import pytest

from app.rag.tokenizer import clause_numbers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("查看 RS-001#3.2 条款", {"3.2"}),
        ("条款3.2规定", {"3.2"}),
        ("3.2", {"3.2"}),
        ("3.2 与 4.10", {"3.2", "4.10"}),
        ("v1.4.2 与 3.2 及 3.2.1", {"3.2"}),
        ("版本 1.4.2", set()),
        ("IP 10.0.0.1", set()),
        ("没有条款号", set()),
    ],
)
def test_clause_numbers(text: str, expected: set[str]) -> None:
    assert clause_numbers(text) == expected
