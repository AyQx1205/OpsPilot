from __future__ import annotations

from app.rag.hybrid import reciprocal_rank_fusion, rule_multiplier
from app.rag.models import KnowledgeChunk


def make_chunk(
    *, chunk_id: str = "RS-001#3.2", heading: str = "3.2 测试环境配额上限", clause: str = "3.2"
) -> KnowledgeChunk:
    return KnowledgeChunk(
        chunk_id=chunk_id,
        doc_id="RS-001",
        title="资源申请规范",
        category="resource",
        clause=clause,
        heading=heading,
        text="测试环境单项目配额上限为 16 核 CPU、32G 内存。",
        source="resource/rs-001.md",
    )


def test_rrf_rewards_items_present_in_both_lists() -> None:
    scores = reciprocal_rank_fusion(["a", "b"], ["b", "c"])

    # b 同时出现在两路（1/62 与 1/61 之和），a 只有一路第 1，c 只有一路第 2
    assert scores["b"] > scores["a"] > scores["c"]


def test_rrf_single_list_rank_one() -> None:
    scores = reciprocal_rank_fusion(["only"], [], k=60)

    assert scores["only"] == 1 / 61


def test_clause_hit_boost_is_strongest() -> None:
    chunk = make_chunk()
    plain = rule_multiplier(chunk, tokens=set(), clauses=set())
    with_clause = rule_multiplier(chunk, tokens=set(), clauses={"3.2"})

    assert plain == 1.0
    assert with_clause > plain


def test_heading_token_boost() -> None:
    chunk = make_chunk()
    hit = rule_multiplier(chunk, tokens={"配额"}, clauses=set())
    miss = rule_multiplier(chunk, tokens={"回滚"}, clauses=set())

    assert hit > miss


def test_category_bonus() -> None:
    chunk = make_chunk()
    matched = rule_multiplier(chunk, tokens=set(), clauses=set(), category="resource")
    unmatched = rule_multiplier(chunk, tokens=set(), clauses=set(), category="deploy")

    assert matched > unmatched


def test_empty_query_signals_do_not_amplify() -> None:
    chunk = make_chunk()

    assert rule_multiplier(chunk, tokens=set(), clauses=set()) == 1.0
