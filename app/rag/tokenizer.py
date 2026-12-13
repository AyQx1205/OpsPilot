"""中文分词与查询特征提取。

统一用 jieba 搜索模式，保证 BM25 建索引与查询走同一套切词规则。
"""

from __future__ import annotations

import logging
import re

import jieba

jieba.setLogLevel(logging.WARNING)

_MEANINGFUL_CHAR = re.compile(r"[0-9a-zA-Z\u4e00-\u9fff]")
# 前后不能是数字或点：既支持中文直接相邻（"3.2规定"），也不会把 "v1.4.2" 截成 "1.4"
_CLAUSE_PATTERN = re.compile(r"(?<![\d.])(\d+\.\d+)(?![\d.])")


def tokenize(text: str) -> list[str]:
    """切词并过滤纯标点，保留中文、字母与数字片段。"""
    tokens: list[str] = []
    for piece in jieba.lcut_for_search(text or ""):
        token = piece.strip().lower()
        if not token:
            continue
        if not any(_MEANINGFUL_CHAR.match(char) for char in token):
            continue
        tokens.append(token)
    return tokens


def query_tokens(text: str) -> set[str]:
    """用于规则加权的查询词集合，过滤过短（1 字）噪声词。"""
    return {token for token in tokenize(text) if len(token) >= 2}


def clause_numbers(text: str) -> set[str]:
    """提取查询中显式出现的条款号，例如 "3.2"。"""
    return set(_CLAUSE_PATTERN.findall(text or ""))
