"""Approved AlgoAgentX support knowledge base with lightweight BM25 retrieval.

Sources are ONLY the files listed in ``knowledge/manifest.json`` (curated FAQs and public
product documentation) whose entries carry ``"approved": true``. Support tickets, ticket
attachments and user conversations are never indexed: there is deliberately no code path that
adds runtime data to the index.

Retrieval is in-process BM25 over title + body (title weighted), with tiny stemming. It needs
no vector store and is fast enough for a few hundred articles; swap ``KnowledgeBase.search``
for an embedding index later without changing callers.
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger("app.ai.support.kb")

KNOWLEDGE_DIR = Path(__file__).resolve().parent / "knowledge"
# Documentation paths in the manifest are resolved against the API project root and must stay in it.
API_ROOT = Path(__file__).resolve().parents[4]
MAX_CHUNK_CHARS = 2400
TITLE_WEIGHT = 3

_STOPWORDS = frozenset(
    """a an and are as at be but by can do does for from how i if in into is it its me my of on or our
    so than that the their them then there these they this to us was we what when where which who why
    will with you your yours have has had not no yes am been being would should could get got
    work works working does did done""".split()
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _stem(token: str) -> str:
    """Tiny suffix stripper: enough to match plurals and -ing/-ed forms of the same word."""
    if len(token) <= 3:
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith(("sses", "xes", "zes", "ches", "shes")):
        return token[:-2]
    if token.endswith("ing") and len(token) > 5:
        return token[:-3]
    if token.endswith("ed") and len(token) > 4:
        return token[:-2]
    if token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def tokenize(text: str) -> list[str]:
    return [_stem(t) for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS and len(t) > 1]


@dataclass(frozen=True)
class KBArticle:
    id: str
    title: str
    body: str
    url: str
    tags: tuple[str, ...] = ()
    source: str = "faq"
    # Ranking multiplier (0 < weight <= 1). Long-form documents can sit slightly below curated
    # FAQs so a short approved answer still comes first when both match about equally well.
    weight: float = 1.0

    def reference(self) -> dict[str, str]:
        """Public reference returned to clients (never the full body)."""
        return {"id": self.id, "title": self.title, "url": self.url}


@dataclass(frozen=True)
class SearchHit:
    article: KBArticle
    score: float


@dataclass
class KnowledgeBase:
    articles: list[KBArticle]
    _tf: list[Counter] = field(default_factory=list, init=False, repr=False)
    _len: list[int] = field(default_factory=list, init=False, repr=False)
    _df: Counter = field(default_factory=Counter, init=False, repr=False)
    _avg_len: float = field(default=1.0, init=False, repr=False)
    _by_id: dict[str, KBArticle] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for article in self.articles:
            tokens = tokenize(article.title) * TITLE_WEIGHT + tokenize(" ".join(article.tags)) * 2 + tokenize(article.body)
            tf = Counter(tokens)
            self._tf.append(tf)
            self._len.append(len(tokens))
            self._df.update(tf.keys())
            self._by_id[article.id] = article
        self._avg_len = (sum(self._len) / len(self._len)) if self._len else 1.0

    def get(self, article_id: str) -> Optional[KBArticle]:
        return self._by_id.get(article_id)

    def search(self, query: str, *, top_k: int = 4, k1: float = 1.4, b: float = 0.75) -> list[SearchHit]:
        terms = list(dict.fromkeys(tokenize(query)))[:40]
        if not terms or not self.articles:
            return []
        n = len(self.articles)
        hits: list[SearchHit] = []
        for idx, tf in enumerate(self._tf):
            score = 0.0
            for term in terms:
                freq = tf.get(term)
                if not freq:
                    continue
                idf = math.log(1 + (n - self._df[term] + 0.5) / (self._df[term] + 0.5))
                score += idf * (freq * (k1 + 1)) / (freq + k1 * (1 - b + b * self._len[idx] / self._avg_len))
            if score > 0:
                hits.append(SearchHit(self.articles[idx], round(score * self.articles[idx].weight, 4)))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:top_k]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "section"


def _split_long(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for para in re.split(r"\n\s*\n", text):
        if current and len(current) + len(para) + 2 > limit:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{para}" if current else para
        while len(current) > limit:
            chunks.append(current[:limit])
            current = current[limit:]
    if current:
        chunks.append(current)
    return chunks


def chunk_markdown(doc_id: str, doc_title: str, url: str, text: str, weight: float = 1.0) -> list[KBArticle]:
    """One article per ``## `` section (long sections split by paragraph)."""
    articles: list[KBArticle] = []
    sections = re.split(r"(?m)^## +", text)
    for raw in sections[1:]:
        heading, _, body = raw.partition("\n")
        heading = heading.strip()
        body = body.strip().strip("-").strip()
        if not body:
            continue
        anchor = _slug(heading)
        for i, part in enumerate(_split_long(body)):
            articles.append(
                KBArticle(
                    id=f"{doc_id}#{anchor}" + (f"-{i + 1}" if i else ""),
                    title=f"{doc_title}: {heading}",
                    body=part,
                    url=f"{url}#{anchor}",
                    source="documentation",
                    weight=weight,
                )
            )
    return articles


def _resolve_doc_path(relative: str) -> Path:
    path = (API_ROOT / relative).resolve()
    if API_ROOT != path and API_ROOT not in path.parents:
        raise ValueError(f"Knowledge document outside the API root: {relative}")
    return path


def load_articles(knowledge_dir: Path = KNOWLEDGE_DIR) -> list[KBArticle]:
    manifest = json.loads((knowledge_dir / "manifest.json").read_text(encoding="utf-8"))
    articles: list[KBArticle] = []
    for name in manifest.get("faq_files", []):
        path = (knowledge_dir / name).resolve()
        if knowledge_dir.resolve() not in path.parents:
            raise ValueError(f"FAQ file outside the knowledge directory: {name}")
        for item in json.loads(path.read_text(encoding="utf-8")):
            if item.get("approved") is not True:
                continue
            articles.append(
                KBArticle(
                    id=str(item["id"]),
                    title=str(item["title"]),
                    body=str(item["body"]),
                    url=str(item.get("url") or ""),
                    tags=tuple(str(t) for t in item.get("tags", [])),
                    source="faq",
                )
            )
    for doc in manifest.get("documents", []):
        if doc.get("approved") is not True:
            continue
        try:
            text = _resolve_doc_path(str(doc["path"])).read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.warning("support_ai.kb_missing_document id=%s", doc.get("id"))
            continue
        weight = float(doc.get("weight", 1.0))
        if not 0 < weight <= 1:
            raise ValueError(f"Knowledge document weight must be in (0, 1]: {doc.get('id')}")
        articles.extend(chunk_markdown(str(doc["id"]), str(doc["title"]), str(doc.get("url") or ""), text, weight))
    ids = [a.id for a in articles]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ValueError(f"Duplicate knowledge-base ids: {sorted(duplicates)}")
    return articles


@lru_cache(maxsize=1)
def get_knowledge_base() -> KnowledgeBase:
    kb = KnowledgeBase(load_articles())
    logger.info("support_ai.kb_loaded articles=%d", len(kb.articles))
    return kb


def build_knowledge_base(articles: Iterable[KBArticle]) -> KnowledgeBase:
    return KnowledgeBase(list(articles))
