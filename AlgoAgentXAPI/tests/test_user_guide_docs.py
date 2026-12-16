"""User Guide articles: one source in docs/user-guide, an identical copy served by the frontend at
/user-guide/<slug>.md (rendered on /help/<slug>), and indexed for the Support AI Assistant."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.ai.support.knowledge_base import KNOWLEDGE_DIR, KnowledgeBase, load_articles

ROOT = Path(__file__).resolve().parents[1]
GUIDE_DIR = ROOT / "docs" / "user-guide"
PUBLIC_DIR = ROOT.parent / "AlgoAgentXApp" / "public" / "user-guide"


def _guide_entries() -> list[dict]:
    manifest = json.loads((KNOWLEDGE_DIR / "manifest.json").read_text(encoding="utf-8"))
    return [doc for doc in manifest["documents"] if doc["id"].startswith("user-guide-")]


def test_every_guide_file_is_in_the_manifest_with_a_help_url():
    entries = _guide_entries()
    files = sorted(p.stem for p in GUIDE_DIR.glob("*.md"))
    assert files, "no user guide articles"
    assert sorted(doc["id"].removeprefix("user-guide-") for doc in entries) == files
    for doc in entries:
        slug = doc["id"].removeprefix("user-guide-")
        assert doc["path"] == f"docs/user-guide/{slug}.md"
        assert doc["url"] == f"/help/{slug}"
        first_line = (GUIDE_DIR / f"{slug}.md").read_text(encoding="utf-8").splitlines()[0]
        assert first_line == f"# {doc['title']}"


def test_frontend_copy_matches_backend_copy():
    if not PUBLIC_DIR.exists():
        pytest.skip("frontend checkout not present")
    assert sorted(p.name for p in PUBLIC_DIR.glob("*.md")) == sorted(p.name for p in GUIDE_DIR.glob("*.md"))
    for path in GUIDE_DIR.glob("*.md"):
        assert (PUBLIC_DIR / path.name).read_text(encoding="utf-8") == path.read_text(encoding="utf-8"), path.name


def test_guide_sections_are_indexed_with_section_links():
    chunks = [a for a in load_articles() if a.id.startswith("user-guide-")]
    slugs = {doc["id"].removeprefix("user-guide-") for doc in _guide_entries()}
    assert {c.id.split("#")[0].removeprefix("user-guide-") for c in chunks} == slugs, "every article has sections"
    for chunk in chunks:
        assert chunk.url.startswith("/help/") and "#" in chunk.url
        assert chunk.source == "documentation"


def test_guide_has_no_internal_notes_or_banned_claims():
    banned = ("CHECK IN LIVE APP", "risk-free", "guaranteed profit", "guaranteed payout", "proven strateg")
    for path in GUIDE_DIR.glob("*.md"):
        text = path.read_text(encoding="utf-8").lower()
        for phrase in banned:
            assert phrase.lower() not in text, f"{path.name}: {phrase}"


def test_guide_entries_are_weighted_below_curated_faqs():
    for doc in _guide_entries():
        assert doc.get("weight") == 0.8, doc["id"]
    articles = load_articles()
    assert all(a.weight == 0.8 for a in articles if a.id.startswith("user-guide-"))
    assert not any(a.id.endswith("#related-guides") for a in articles), "related links are not their own section"
    kb = KnowledgeBase(articles)
    assert kb.search("I forgot my password")[0].article.id == "kb-password-reset"
    assert kb.search("how do credits work")[0].article.id == "faq-credits"
