import pytest

from app.scenarios import load_knowledge


@pytest.mark.parametrize(
    ("query", "chunk_id"),
    [
        ("为什么要按根区深度折算灌水量？", "fa56-root-depth-001"),
        ("滴灌有什么注意事项？", "agri-drip-001"),
        ("暂停和恢复为什么权限不同", "project-rules-005"),
        ("什么是易有效水？", "fa56-irrigation-001"),
        ("回执和实测含水率冲突怎么处理", "project-rules-004"),
    ],
)
def test_in_scope_questions_find_the_right_chunk(query, chunk_id):
    hits = load_knowledge().search(query, limit=3)
    assert hits, query
    assert hits[0].chunk.chunk_id == chunk_id


@pytest.mark.parametrize(
    "query",
    [
        "番茄的种植密度标准是多少",
        "黄瓜的作物系数是多少",
        "温室二氧化碳浓度标准是什么",
        "番茄生长期施肥的标准用量是多少",
        "番茄病虫害防治的标准流程是什么",
        "你好",
    ],
)
def test_out_of_scope_questions_return_no_evidence(query):
    assert load_knowledge().search(query) == []


def test_every_chunk_has_version_and_source():
    for chunk in load_knowledge().chunks:
        assert chunk.version and chunk.source_id and chunk.chunk_id
