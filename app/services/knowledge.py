"""Small local knowledge store with traceable source metadata and safe refusal.

Retrieval is character-bigram TF-IDF, which works for Chinese without a tokenizer
and for short English terms. A hit must clear both a similarity floor and a query
coverage floor. Anything weaker returns no hits so callers can report
"evidence insufficient" instead of inventing a source.

Replacing this class with a hybrid BM25/vector retriever must not change
KnowledgeHit's contract.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path

from app.core.models import KnowledgeChunk, KnowledgeHit

_ASCII_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

MIN_SCORE = 0.08
MIN_COVERAGE = 0.4
# Multi-character function phrases only. Single characters are kept so words such as
# "有效" or "是否" are not cut apart.
STOP_PHRASES = (
    "为什么", "什么是", "是什么", "有什么", "怎么办", "怎么样", "怎么", "什么", "多少", "如何",
    "哪些", "请问", "可以", "需要", "一下", "帮我", "给我", "告诉我", "能不能", "是不是",
)
# Questions about another crop are out of scope even if some words overlap.
OTHER_CROPS = (
    "黄瓜", "辣椒", "茄子", "草莓", "小麦", "玉米", "水稻", "生菜", "西瓜", "葡萄", "苹果", "棉花",
)


def _terms(text: str, *, query: bool = False) -> list[str]:
    lowered = text.lower()
    if query:
        for phrase in STOP_PHRASES:
            lowered = lowered.replace(phrase, " ")
    terms = _ASCII_RE.findall(lowered)
    for run in _CJK_RE.findall(lowered):
        if len(run) >= 2:
            terms.extend(run[i : i + 2] for i in range(len(run) - 1))
    return terms


# Kept for callers that only need a token set.
def _tokens(value: str) -> set[str]:
    return set(_terms(value))


class LocalKnowledgeBase:
    def __init__(self, chunks: list[KnowledgeChunk | dict]):
        self.chunks = [
            chunk if isinstance(chunk, KnowledgeChunk) else KnowledgeChunk.model_validate(chunk)
            for chunk in chunks
        ]
        self._docs = [
            Counter(_terms(" ".join([c.title, c.section, c.text, *c.topics]))) for c in self.chunks
        ]
        df: Counter[str] = Counter()
        for doc in self._docs:
            df.update(doc.keys())
        n = max(len(self._docs), 1)
        self._idf = {term: math.log(1 + n / count) for term, count in df.items()}
        self._norms = [self._norm(doc) for doc in self._docs]

    def _norm(self, tf: Counter[str]) -> float:
        return math.sqrt(sum((c * self._idf.get(t, 0.0)) ** 2 for t, c in tf.items())) or 1.0

    @classmethod
    def from_jsonl(cls, path: str | Path) -> "LocalKnowledgeBase":
        rows: list[KnowledgeChunk] = []
        with Path(path).open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                if line.strip():
                    rows.append(KnowledgeChunk.model_validate(json.loads(line)))
        return cls(rows)

    def search(
        self,
        query: str,
        *,
        profile: str | None = None,
        limit: int = 5,
        min_score: float = MIN_SCORE,
        min_coverage: float = MIN_COVERAGE,
    ) -> list[KnowledgeHit]:
        """Return hits that clear both floors, or an empty list (evidence insufficient)."""
        if any(crop in query for crop in OTHER_CROPS) and "番茄" not in query:
            return []
        q_terms = _terms(query, query=True)
        if not q_terms:
            return []
        q_tf = Counter(q_terms)
        q_set = set(q_terms)
        q_norm = self._norm(q_tf)
        hits: list[KnowledgeHit] = []
        for chunk, doc, d_norm in zip(self.chunks, self._docs, self._norms):
            coverage = len(q_set & doc.keys()) / len(q_set)
            dot = sum(c * self._idf.get(t, 0.0) ** 2 * doc[t] for t, c in q_tf.items() if t in doc)
            score = dot / (q_norm * d_norm)
            if score < min_score or coverage < min_coverage:
                continue
            if profile and profile in chunk.applicable_conditions:
                score += 0.1
            hits.append(KnowledgeHit(chunk=chunk, score=round(score, 4), coverage=round(coverage, 4)))
        return sorted(hits, key=lambda hit: hit.score, reverse=True)[:limit]
