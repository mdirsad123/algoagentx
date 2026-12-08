"""AS-4: knowledge base, AI retrieval of approved content, support analytics, AI quality review,
knowledge gaps, permissions and the tamper-evident audit log.

In-memory SQLite, mocked AI providers (``httpx.MockTransport``): no network, no paid calls.
"""
from __future__ import annotations

import io
import json
import time
import uuid
import zipfile
import zlib
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import admin_ai_quality as quality_api
from app.api.v1 import admin_knowledge_base as kb_api
from app.api.v1 import admin_support_ai as copilot_api
from app.api.v1 import admin_support_analytics as analytics_api
from app.api.v1 import support_tickets as tickets_api
from app.core.dependencies import get_admin_user, get_current_user, get_db
from app.db.base import Base
from app.db.models import User
from app.db.models.admin_copilot import AdminCopilotUsage
from app.db.models.knowledge_base import AdminAuditLog, AIReviewItem, KnowledgeArticle, KnowledgeGapSuggestion
from app.db.models.support_tickets import SupportTicket, SupportTicketEvent, SupportTicketInternalNote, SupportTicketMessage
from app.services.ai.admin_copilot import AdminCopilotService, purge_old_snapshots
from app.services.ai.admin_copilot import settings as copilot_settings
from app.services.ai.admin_copilot.settings import AdminAISettingsUpdate, save_config
from app.services.support_kb import retrieval
from app.services.support_kb.extract import ExtractionError, extract_document
from app.services.support_kb.retrieval import combined_knowledge_base
from tests.test_admin_copilot import KB as FILE_KB
from tests.test_admin_copilot import FakeProviders, _dashed_text, make_env

TABLES = [
    "users", "support_tickets", "support_ticket_messages", "support_ticket_attachments", "support_ticket_internal_notes",
    "support_ticket_events", "notifications", "admin_ai_settings", "admin_copilot_usage", "knowledge_articles",
    "knowledge_article_versions", "knowledge_gap_suggestions", "ai_quality_feedback", "ai_review_items", "admin_audit_log",
]
USER = "/api/v1/support-tickets"
ADMIN = "/api/v1/admin/support-tickets"
AI = "/api/v1/admin/support-copilot"
KBP = "/api/v1/admin/knowledge-base"
AN = "/api/v1/admin/support-analytics"
Q = "/api/v1/admin/ai-quality"
NAMES = ("alice", "bob", "admin", "editor", "publisher", "analyst", "manager", "reviewer", "plain")

ARTICLE = {
    "title": "Connecting the MT5 bridge",
    "summary": "How to connect a MetaTrader 5 account.",
    "body": "## Install\nDownload the bridge from Settings and run the installer.\n\n## Troubleshooting\nIf the bridge disconnects, restart the terminal and re-enter the server name.",
    "category": "broker_integration",
    "tags": ["mt5", "bridge"],
}


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES]))
    yield sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def people(factory):
    ids = {name: uuid.uuid4() for name in NAMES}
    async with factory() as db:
        for name, uid in ids.items():
            fullname = "=HYPERLINK(evil)" if name == "manager" else f"{name.title()} Tester"
            db.add(User(id=uid, email=f"{name}@example.test", fullname=fullname, role="user" if name in ("alice", "bob") else "admin",
                        email_verified=True, mobile="+919999999999", password_hash="$2b$12$secret-hash"))
        await db.commit()
    return ids


@pytest.fixture
def env(monkeypatch):
    value = make_env(admin_copilot_response_retention_days=30)
    monkeypatch.setattr(copilot_settings, "_env", lambda: value)
    return value


@pytest.fixture
def fake():
    return FakeProviders()


@pytest_asyncio.fixture
async def client(factory, people, env, fake, monkeypatch, tmp_path):
    monkeypatch.setattr(tickets_api, "column_text", _dashed_text)
    monkeypatch.setattr(tickets_api, "STORAGE_ROOT", tmp_path.resolve())
    monkeypatch.setenv("SUPPORT_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(retrieval, "get_knowledge_base", lambda: FILE_KB)
    retrieval.clear_cache()

    async def no_entitlements(db, user_id):
        raise RuntimeError("no plans in test schema")

    monkeypatch.setattr("app.services.subscriptions.entitlements.get_user_entitlements", no_entitlements)

    app = FastAPI()
    app.include_router(tickets_api.router, prefix=USER)
    app.include_router(tickets_api.admin_router, prefix=ADMIN)
    app.include_router(copilot_api.ticket_router, prefix=ADMIN)
    app.include_router(copilot_api.router, prefix=AI)
    app.include_router(kb_api.router, prefix=KBP)
    app.include_router(analytics_api.router, prefix=AN)
    app.include_router(quality_api.router, prefix=Q)

    async def override_db():
        async with factory() as db:
            yield db

    def identity(request: Request):
        name = request.headers.get("x-test-user")
        if name not in people:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        stale = request.headers.get("x-stale-mfa") == "1"
        return {"user_id": str(people[name]), "role": "user" if name in ("alice", "bob") else "admin", "mfa": True,
                "mfa_at": time.time() - (99999 if stale else 0)}

    def admin_only(request: Request):
        user = identity(request)
        if user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")
        return user

    def service(db: AsyncSession = Depends(get_db)):
        # knowledge_base=None: the Copilot uses the real combined corpus (file KB + published articles).
        return AdminCopilotService(db, env=env, transport=httpx.MockTransport(fake.handler), knowledge_base=None, retry_backoff_seconds=0)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = identity
    app.dependency_overrides[get_admin_user] = admin_only
    app.dependency_overrides[copilot_api.get_copilot_service] = service

    p = lambda n: str(people[n])  # noqa: E731
    async with factory() as db:
        await save_config(db, AdminAISettingsUpdate(permissions={
            "copilot_users": "all_admins",
            "knowledge_manager_ids": [p("editor"), p("publisher")],
            "kb_publisher_ids": [p("publisher")],
            "analytics_viewer_ids": [p("analyst")],
            "performance_viewer_ids": [p("manager")],
            "ai_reviewer_ids": [p("reviewer")],
        }), None, env)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30) as http:
        yield http
    retrieval.clear_cache()


def H(name, **extra):
    return {"x-test-user": name, **extra}


async def _create(client, who="editor", **overrides):
    resp = await client.post(f"{KBP}/articles", json={**ARTICLE, **overrides}, headers=H(who))
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


async def _publish(client, article_id, who="publisher", **body):
    return await client.post(f"{KBP}/articles/{article_id}/publish", json=body, headers=H(who))


async def _preview(client, q="mt5 bridge disconnects"):
    resp = await client.get(f"{KBP}/retrieval-preview", params={"q": q}, headers=H("editor"))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _ticket(client, user="alice", subject="MT5 bridge disconnects", message="My MT5 bridge keeps disconnecting"):
    resp = await client.post(USER, json={"subject": subject, "message": message}, headers=H(user))
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["id"]


def _kb_ids(preview):
    return [r["id"] for r in preview["results"] if r["id"].startswith("kb-")]


# ================================================================== knowledge base

@pytest.mark.asyncio
async def test_article_crud_versions_and_conflict(client):
    a = await _create(client)
    assert a["status"] == "draft" and a["current_version"] == 1 and a["used_by_ai"] is False
    upd = await client.put(f"{KBP}/articles/{a['id']}", json={**ARTICLE, "summary": "Updated", "base_version": 1}, headers=H("editor"))
    assert upd.status_code == 200 and upd.json()["data"]["current_version"] == 2
    stale = await client.put(f"{KBP}/articles/{a['id']}", json={**ARTICLE, "summary": "Other", "base_version": 1}, headers=H("editor"))
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "KB_VERSION_CONFLICT"
    versions = (await client.get(f"{KBP}/articles/{a['id']}/versions", headers=H("editor"))).json()["data"]
    assert [v["version"] for v in versions["items"]] == [2, 1]
    restored = await client.post(f"{KBP}/articles/{a['id']}/versions/1/restore", headers=H("editor"))
    assert restored.json()["data"]["current_version"] == 3 and restored.json()["data"]["summary"] == ARTICLE["summary"]
    bad = await client.post(f"{KBP}/articles", json={**ARTICLE, "category": "nope"}, headers=H("editor"))
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_only_published_version_reaches_ai_and_reindexes(client):
    a = await _create(client)
    assert _kb_ids(await _preview(client)) == []  # drafts are never retrieved
    assert (await _publish(client, a["id"])).status_code == 200
    first = await _preview(client)
    assert any(i.startswith(f"kb-{a['slug']}") for i in _kb_ids(first))
    # edit after publishing: AI keeps the published text until it is republished
    body = ARTICLE["body"].replace("restart the terminal", "reinstall the ZETAWORD bridge")
    await client.put(f"{KBP}/articles/{a['id']}", json={**ARTICLE, "body": body, "base_version": 1}, headers=H("editor"))
    assert not any("ZETAWORD" in r["excerpt"] for r in (await _preview(client, "zetaword bridge"))["results"])
    assert (await _publish(client, a["id"])).json()["data"]["published_version"] == 2
    assert any("ZETAWORD" in r["excerpt"] for r in (await _preview(client, "zetaword bridge"))["results"])
    # unpublish and archive remove it again
    await client.post(f"{KBP}/articles/{a['id']}/unpublish", headers=H("publisher"))
    assert _kb_ids(await _preview(client)) == []
    await _publish(client, a["id"])
    await client.post(f"{KBP}/articles/{a['id']}/archive", headers=H("publisher"))
    assert _kb_ids(await _preview(client)) == []


@pytest.mark.asyncio
async def test_publishing_needs_publish_permission_and_recent_mfa(client):
    a = await _create(client)
    assert (await _publish(client, a["id"], who="editor")).status_code == 403
    assert (await client.post(f"{KBP}/articles/{a['id']}/publish", json={}, headers=H("publisher", **{"x-stale-mfa": "1"}))).status_code == 403
    assert (await _publish(client, a["id"], who="publisher")).status_code == 200
    assert (await client.post(f"{KBP}/articles/{a['id']}/archive", headers=H("editor"))).status_code == 403
    assert (await client.post(f"{KBP}/articles/{a['id']}/verification", json={"status": "verified"}, headers=H("editor"))).status_code == 403
    assert (await client.post(f"{KBP}/articles/{a['id']}/verification", json={"status": "needs_review"}, headers=H("editor"))).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("who,status", [("alice", 403), ("plain", 403), ("analyst", 403), ("reviewer", 403)])
async def test_kb_endpoints_reject_unauthorised(client, who, status):
    assert (await client.get(f"{KBP}/articles", headers=H(who))).status_code == status
    assert (await client.post(f"{KBP}/articles", json=ARTICLE, headers=H(who))).status_code == status
    assert (await client.get(f"{KBP}/meta", headers=H(who))).status_code == status


@pytest.mark.asyncio
async def test_secrets_block_publishing(client):
    a = await _create(client, body=ARTICLE["body"] + "\n\nExample: api_key=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456")
    resp = await _publish(client, a["id"])
    assert resp.status_code == 422 and resp.json()["detail"]["code"] == "KB_SENSITIVE_CONTENT"


@pytest.mark.asyncio
async def test_list_search_filters_and_pagination(client):
    for i in range(7):
        await _create(client, title=f"Alerts guide {i}", category="alerts", body=f"Configure alert number {i} with webhooks and email delivery.")
    await _create(client, title="Credits explained", category="subscription_credits", body="Credits are consumed by backtests and AI analysis.")
    page1 = (await client.get(f"{KBP}/articles", params={"category": "alerts", "page_size": 5}, headers=H("editor"))).json()["data"]
    page2 = (await client.get(f"{KBP}/articles", params={"category": "alerts", "page_size": 5, "page": 2}, headers=H("editor"))).json()["data"]
    assert page1["total"] == 7 and len(page1["items"]) == 5 and len(page2["items"]) == 2
    assert "body" not in page1["items"][0]
    found = (await client.get(f"{KBP}/articles", params={"q": "backtests"}, headers=H("editor"))).json()["data"]
    assert [i["title"] for i in found["items"]] == ["Credits explained"]
    meta = (await client.get(f"{KBP}/meta", headers=H("editor"))).json()["data"]
    assert {c["key"] for c in meta["categories"]} >= {"getting_started", "live_trading", "common_errors"}
    assert next(c for c in meta["categories"] if c["key"] == "alerts")["draft"] == 7


@pytest.mark.asyncio
async def test_list_status_and_verification_filters_keep_enum_validation(client):
    draft = await _create(client, title="Draft only", body="A draft about broker connections and settings.")
    pub = await _create(client, title="Published one", body="A published article about broker connections.")
    assert (await _publish(client, pub["id"])).status_code == 200
    review = await _create(client, title="Needs a look", body="An article flagged for review about connections.")
    assert (await client.post(f"{KBP}/articles/{review['id']}/verification", json={"status": "needs_review"}, headers=H("publisher"))).status_code == 200

    async def titles(**params):
        resp = await client.get(f"{KBP}/articles", params=params, headers=H("editor"))
        assert resp.status_code == 200, resp.text
        return {i["title"] for i in resp.json()["data"]["items"]}

    assert await titles() == {"Draft only", "Published one", "Needs a look"}  # no filter = all
    assert await titles(status="draft") == {"Draft only", "Needs a look"}
    assert await titles(status="published") == {"Published one"}
    assert await titles(status="archived") == set()
    assert await titles(verification="needs_review") == {"Needs a look"}
    assert "Draft only" in await titles(verification="unverified")
    assert isinstance(await titles(verification="verified"), set)
    # Enum validation is preserved: "" and "all" are still rejected (the UI omits the parameter instead).
    for params in ({"status": ""}, {"verification": ""}, {"status": "all"}, {"verification": "any"}):
        assert (await client.get(f"{KBP}/articles", params=params, headers=H("editor"))).status_code == 422
    assert draft["status"] == "draft"


# ------------------------------------------------------------------ uploads

def _pdf(text_value: bytes, extra: bytes = b"") -> bytes:
    content = b"BT /F1 12 Tf 72 720 Td (" + text_value + b") Tj ET"
    comp = zlib.compress(content)
    return (b"%PDF-1.4\n1 0 obj << /Type /Page " + extra + b">> endobj\n2 0 obj << /Length " + str(len(comp)).encode()
            + b" /Filter /FlateDecode >>\nstream\n" + comp + b"\nendstream\nendobj\ntrailer << >>\n%%EOF\n")


def _docx(document_xml: bytes, extra: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml", document_xml)
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


W = b'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
DOCX_OK = (b'<w:document ' + W + b'><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Resetting 2FA</w:t></w:r></w:p>'
           b'<w:p><w:r><w:t>Open Security settings and choose Reset two-factor authentication.</w:t></w:r></w:p></w:body></w:document>')


def test_extractor_accepts_supported_files():
    pdf = extract_document("guide.pdf", _pdf(b"Reset your broker password from the settings page"), max_bytes=10**6)
    assert "Reset your broker password" in pdf.text and pdf.meta["type"] == "pdf" and len(pdf.meta["sha256"]) == 64
    docx = extract_document("2fa.docx", _docx(DOCX_OK), max_bytes=10**6)
    assert docx.text.startswith("## Resetting 2FA") and "Reset two-factor" in docx.text
    txt = extract_document("notes.md", "# Title\n\nPlain <b>markdown</b> text body here.".encode(), max_bytes=10**6)
    assert txt.title == "Title"


@pytest.mark.parametrize("name,data,code", [
    ("tool.exe", b"MZ\x90\x00", "KB_UPLOAD_TYPE"),
    ("fake.pdf", b"not a pdf at all, just text pretending", "KB_UPLOAD_MALFORMED"),
    ("script.pdf", _pdf(b"Hello world hello world hello", b"/OpenAction << /S /JavaScript /JS (app.alert(1)) >> "), "KB_UPLOAD_ACTIVE_CONTENT"),
    ("enc.pdf", _pdf(b"Hello world hello world hello", b"/Encrypt 5 0 R "), "KB_UPLOAD_MALFORMED"),
    ("scan.pdf", _pdf(b""), "KB_UPLOAD_NO_TEXT"),
    ("bomb.docx", _docx(b'<!DOCTYPE x [<!ENTITY a "aaaa">]><w:document ' + W + b'/>'), "KB_UPLOAD_MALFORMED"),
    ("macro.docx", _docx(DOCX_OK, {"word/vbaProject.bin": b"\x00" * 10}), "KB_UPLOAD_ACTIVE_CONTENT"),
    ("broken.docx", b"PK\x03\x04garbage", "KB_UPLOAD_MALFORMED"),
    ("binary.txt", b"abc\x00def" * 10, "KB_UPLOAD_MALFORMED"),
    ("latin.txt", "caf\xe9 ".encode("latin-1") * 10, "KB_UPLOAD_MALFORMED"),
    ("empty.txt", b"", "KB_UPLOAD_EMPTY"),
])
def test_extractor_rejects_unsafe_or_malformed(name, data, code):
    with pytest.raises(ExtractionError) as exc:
        extract_document(name, data, max_bytes=10**6)
    assert exc.value.code == code


def test_extractor_enforces_size():
    with pytest.raises(ExtractionError) as exc:
        extract_document("big.txt", b"a" * 2_000_000, max_bytes=1_000_000)
    assert exc.value.code == "KB_UPLOAD_TOO_LARGE"


@pytest.mark.asyncio
async def test_upload_creates_reviewable_draft_and_blocks_unreviewed_publish(client):
    files = {"file": ("2fa.docx", _docx(DOCX_OK), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}
    resp = await client.post(f"{KBP}/uploads", files=files, data={"category": "account_authentication"}, headers=H("editor"))
    assert resp.status_code == 201, resp.text
    art = resp.json()["data"]
    assert art["status"] == "draft" and art["verification_status"] == "needs_review" and art["source_type"] == "upload"
    assert art["source_meta"]["filename"] == "2fa.docx" and art["source_meta"]["sha256"]
    assert _kb_ids(await _preview(client, "reset two-factor authentication")) == []
    dup = await client.post(f"{KBP}/uploads", files=files, data={"category": "account_authentication"}, headers=H("editor"))
    assert dup.status_code == 409 and dup.json()["detail"]["article_id"] == art["id"]
    blocked = await _publish(client, art["id"])
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "KB_REVIEW_REQUIRED"
    ok = await _publish(client, art["id"], mark_verified=True)
    assert ok.status_code == 200 and ok.json()["data"]["verification_status"] == "verified"
    assert _kb_ids(await _preview(client, "reset two-factor authentication"))


@pytest.mark.asyncio
async def test_upload_endpoint_rejections(client):
    r1 = await client.post(f"{KBP}/uploads", files={"file": ("x.html", b"<script>alert(1)</script>", "text/html")}, headers=H("editor"))
    assert r1.status_code == 422 and r1.json()["detail"]["code"] == "KB_UPLOAD_TYPE"
    r2 = await client.post(f"{KBP}/uploads", files={"file": ("a.pdf", _pdf(b"x" * 40, b"/Launch "), "application/pdf")}, headers=H("editor"))
    assert r2.json()["detail"]["code"] == "KB_UPLOAD_ACTIVE_CONTENT"
    r3 = await client.post(f"{KBP}/uploads", files={"file": ("a.txt", b"hello world " * 10, "text/plain")}, headers=H("plain"))
    assert r3.status_code == 403
    r4 = await client.post(f"{KBP}/uploads", files={"file": ("a.txt", b"hello world " * 10, "text/plain")}, headers=H("alice"))
    assert r4.status_code == 403


# ------------------------------------------------------------------ retrieval / copilot integration

@pytest.mark.asyncio
async def test_copilot_cites_published_article_and_records_retrieval(client, factory, fake):
    a = await _create(client)
    await _publish(client, a["id"])
    tid = await _ticket(client)
    resp = await client.post(f"{ADMIN}/{tid}/ai/summary", json={}, headers=H("admin"))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert any(s["id"].startswith(f"kb-{a['slug']}") for s in data["sources"])
    assert "<doc id=\"S1\"" in fake.user_turn() or "S1" in fake.user_turn()
    assert data["usage_id"]
    async with factory() as db:
        row = await db.get(AdminCopilotUsage, uuid.UUID(data["usage_id"]))
    assert row.documentation_found is True and row.retrieved_articles[0]["id"].startswith("kb-")
    assert row.response_snapshot and "Customer cannot sign in" in row.response_snapshot


@pytest.mark.asyncio
async def test_draft_or_archived_articles_never_reach_copilot(client, factory, fake):
    await _create(client, body=ARTICLE["body"] + "\n\nSECRETDRAFTWORD")
    tid = await _ticket(client)
    resp = await client.post(f"{ADMIN}/{tid}/ai/summary", json={}, headers=H("admin"))
    assert "SECRETDRAFTWORD" not in fake.prompt()
    assert not any(s["id"].startswith("kb-") for s in resp.json()["data"]["sources"])


@pytest.mark.asyncio
async def test_private_tickets_and_notes_are_never_indexed(client, factory, people):
    tid = await _ticket(client, subject="PRIVATEWORD broker", message="PRIVATEWORD in my message")
    await client.post(f"{ADMIN}/{tid}/notes", json={"body": "PRIVATENOTE internal"}, headers=H("admin"))
    a = await _create(client)
    await _publish(client, a["id"])
    async with factory() as db:
        index = await combined_knowledge_base(db)
    corpus = " ".join(x.title + x.body for x in index.articles)
    assert "PRIVATEWORD" not in corpus and "PRIVATENOTE" not in corpus
    assert {x.source for x in index.articles} <= {"faq", "documentation", "knowledge_base"}


# ------------------------------------------------------------------ audit log

@pytest.mark.asyncio
async def test_audit_chain_records_actions_and_detects_tampering(client, factory):
    a = await _create(client)
    await _publish(client, a["id"])
    await client.post(f"{KBP}/articles/{a['id']}/archive", headers=H("publisher"))
    log = (await client.get(f"{KBP}/audit", params={"entity_id": a["id"]}, headers=H("editor"))).json()["data"]
    assert [i["action"] for i in log["items"]] == ["kb.article_archived", "kb.article_published", "kb.article_created"]
    assert (await client.get(f"{KBP}/audit/verify", headers=H("editor"))).status_code == 403
    ok = (await client.get(f"{KBP}/audit/verify", headers=H("admin"))).json()["data"]
    assert ok["ok"] is True and ok["checked"] >= 3
    async with factory() as db:
        await db.execute(text("UPDATE admin_audit_log SET details = '{\"version\": 99}' WHERE action = 'kb.article_published'"))
        await db.commit()
    bad = (await client.get(f"{KBP}/audit/verify", headers=H("admin"))).json()["data"]
    assert bad["ok"] is False and bad["first_invalid_id"] is not None


@pytest.mark.asyncio
async def test_ai_settings_changes_are_audited_without_values(client, factory):
    resp = await client.put(f"{AI}/settings", json={"limits": {"daily_global": 50, "daily_per_admin": 10, "daily_per_ticket": 5, "per_minute_per_admin": 3}}, headers=H("admin"))
    assert resp.status_code == 200, resp.text
    async with factory() as db:
        rows = (await db.execute(select(AdminAuditLog).where(AdminAuditLog.action == "ai.settings_updated"))).scalars().all()
    assert rows and rows[-1].details["fields"] == ["limits"]
    assert "sk-" not in json.dumps(rows[-1].details)


# ================================================================== analytics

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


async def _seed(factory, people, specs):
    """specs: dicts with created (datetime), status, priority, category, assigned, first_reply_after (min), resolved_after (min), reopened."""
    ids = []
    async with factory() as db:
        for s in specs:
            t = SupportTicket(id=uuid.uuid4(), user_id=people["alice"], subject=s.get("subject", "TICKETSUBJECT secret"), message="TICKETBODY",
                              category=s.get("category", "technical"), priority=s.get("priority", "medium"), status=s.get("status", "open"),
                              assigned_admin_id=people[s["assigned"]] if s.get("assigned") else None, last_reply_by=s.get("last_reply_by", "user"),
                              created_at=s["created"], updated_at=s["created"] + timedelta(minutes=s.get("resolved_after", 0) or 0))
            if s.get("status") == "closed" and s.get("resolved_after") is not None:
                t.closed_at = s["created"] + timedelta(minutes=s["resolved_after"])
            db.add(t)
            await db.flush()
            if s.get("first_reply_after") is not None:
                db.add(SupportTicketMessage(ticket_id=t.id, sender_id=people["admin"], sender_role="admin", message="REPLYTEXT",
                                            created_at=s["created"] + timedelta(minutes=s["first_reply_after"])))
            if s.get("status") == "resolved" and s.get("resolved_after") is not None:
                db.add(SupportTicketEvent(ticket_id=t.id, actor_role="admin", event_type="status_changed", from_value="open", to_value="resolved",
                                          created_at=s["created"] + timedelta(minutes=s["resolved_after"])))
            if s.get("reopened"):
                db.add(SupportTicketEvent(ticket_id=t.id, actor_role="user", event_type="reopened", from_value="closed", to_value="open",
                                          created_at=s["created"] + timedelta(minutes=5)))
            db.add(SupportTicketInternalNote(ticket_id=t.id, author_id=people["admin"], body="INTERNALNOTE"))
            ids.append(t.id)
        await db.commit()
    return ids


async def _analytics(client, who="analyst", **params):
    return await client.get(AN, params=params, headers=H(who))


@pytest.mark.asyncio
async def test_analytics_cover_the_full_dataset_not_a_page(client, factory, people):
    now = datetime.now(timezone.utc)
    specs = [{"created": now - timedelta(days=1, minutes=i), "status": "resolved" if i % 3 == 0 else "open", "resolved_after": 60 if i % 3 == 0 else None,
              "first_reply_after": 30} for i in range(130)]
    await _seed(factory, people, specs)
    data = (await _analytics(client, days=7)).json()["data"]
    assert data["cohort"]["created"] == 130
    assert data["cohort"]["resolved"] == 44
    assert data["snapshot"]["total"] == 130 and data["snapshot"]["open"] == 86
    assert data["cohort"]["avg_first_response_minutes"] == 30.0
    assert data["cohort"]["avg_resolution_minutes"] == 60.0
    assert data["activity"]["resolved_in_period"] == 44
    assert sum(d["created"] for d in data["daily"]) == 130


@pytest.mark.asyncio
async def test_missing_timestamps_are_excluded_not_zero(client, factory, people):
    now = datetime.now(timezone.utc)
    await _seed(factory, people, [
        {"created": now - timedelta(hours=10), "first_reply_after": 120, "status": "closed", "resolved_after": 240},
        {"created": now - timedelta(hours=9)},  # no reply yet
        {"created": now - timedelta(hours=8), "status": "resolved"},  # resolved with no recorded timestamp
    ])
    c = (await _analytics(client, days=1)).json()["data"]["cohort"]
    assert c["avg_first_response_minutes"] == 120.0 and c["awaiting_first_response"] == 1
    assert c["avg_resolution_minutes"] == 240.0 and c["resolution_time_unknown"] == 1
    assert c["resolution_rate_pct"] == pytest.approx(66.7)


@pytest.mark.asyncio
async def test_timezone_boundaries_for_custom_ranges(client, factory, people):
    await _seed(factory, people, [{"created": datetime(2026, 3, 1, 23, 30, tzinfo=timezone.utc)}])
    utc = (await _analytics(client, **{"from": "2026-03-02", "to": "2026-03-02"})).json()["data"]
    ist = (await _analytics(client, **{"from": "2026-03-02", "to": "2026-03-02", "tz": "Asia/Kolkata"})).json()["data"]
    assert utc["cohort"]["created"] == 0 and ist["cohort"]["created"] == 1
    assert ist["daily"] == [{"date": "2026-03-02", "created": 1, "resolved": 0, "reopened": 0, "avg_first_response_minutes": None}]
    bad = await _analytics(client, **{"from": "2026-03-05", "to": "2026-03-02"})
    assert bad.status_code == 422
    assert (await _analytics(client, tz="Mars/Olympus")).status_code == 422


@pytest.mark.asyncio
async def test_sla_is_null_until_configured_then_computed(client, factory, people):
    now = datetime.now(timezone.utc)
    await _seed(factory, people, [
        {"created": now - timedelta(hours=5), "priority": "high", "first_reply_after": 20},
        {"created": now - timedelta(hours=5), "priority": "high", "first_reply_after": 200},
        {"created": now - timedelta(hours=5), "priority": "high"},  # no reply, past target -> breached + overdue
        {"created": now - timedelta(minutes=5), "priority": "high"},  # still within target -> pending
    ])
    before = (await _analytics(client)).json()["data"]
    assert before["cohort"]["sla"] is None and before["snapshot"]["overdue"] is None and before["sla_configured"] is False
    targets = {p: {"first_response_minutes": 60, "resolution_minutes": 1440} for p in ("low", "medium", "high", "urgent")}
    assert (await client.put(f"{AN}/sla", json={"enabled": True, "targets": targets}, headers=H("analyst"))).status_code == 403
    assert (await client.put(f"{AN}/sla", json={"enabled": True, "targets": targets}, headers=H("admin", **{"x-stale-mfa": "1"}))).status_code == 403
    bad = await client.put(f"{AN}/sla", json={"enabled": True, "targets": {"high": targets["high"]}}, headers=H("admin"))
    assert bad.status_code == 422
    assert (await client.put(f"{AN}/sla", json={"enabled": True, "targets": targets}, headers=H("admin"))).status_code == 200
    after = (await _analytics(client)).json()["data"]
    fr = after["cohort"]["sla"]["first_response"]
    assert (fr["met"], fr["breached"], fr["pending"]) == (1, 2, 1) and fr["compliance_pct"] == pytest.approx(33.3)
    assert after["snapshot"]["overdue"] == 1


@pytest.mark.asyncio
async def test_filters_reopens_and_breakdowns(client, factory, people):
    now = datetime.now(timezone.utc)
    await _seed(factory, people, [
        {"created": now - timedelta(hours=3), "category": "broker", "priority": "urgent", "assigned": "admin"},
        {"created": now - timedelta(hours=3), "category": "broker", "priority": "low", "reopened": True},
        {"created": now - timedelta(hours=3), "category": "billing", "priority": "low", "status": "closed", "resolved_after": 30},
    ])
    data = (await _analytics(client, category="broker")).json()["data"]
    assert data["cohort"]["created"] == 2 and data["snapshot"]["urgent"] == 1 and data["snapshot"]["unassigned"] == 1
    assert data["cohort"]["reopened_tickets"] == 1 and data["activity"]["reopened_in_period"] == 1
    assert (await _analytics(client, priority="low")).json()["data"]["cohort"]["created"] == 2
    assert (await _analytics(client, status="closed")).json()["data"]["cohort"]["created"] == 1
    assert (await _analytics(client, assigned_admin_id=str(people["admin"]))).json()["data"]["cohort"]["created"] == 1
    assert (await _analytics(client, assigned_admin_id="unassigned")).json()["data"]["cohort"]["created"] == 2
    full = (await _analytics(client)).json()["data"]
    assert {r["category"]: r["created"] for r in full["by_category"]} == {"broker": 2, "billing": 1}
    assert full["csat"]["available"] is False


@pytest.mark.asyncio
async def test_analytics_and_performance_authorization(client):
    assert (await _analytics(client, who="alice")).status_code == 403
    assert (await _analytics(client, who="plain")).status_code == 403
    assert (await _analytics(client, who="editor")).status_code == 403
    assert (await _analytics(client, who="analyst")).status_code == 200
    assert (await client.get(f"{AN}/performance", headers=H("analyst"))).status_code == 403
    assert (await client.get(f"{AN}/performance", headers=H("manager"))).status_code == 200
    assert (await _analytics(client, who="manager")).status_code == 200


@pytest.mark.asyncio
async def test_admin_performance_is_not_a_leaderboard(client, factory, people):
    now = datetime.now(timezone.utc)
    await _seed(factory, people, [
        {"created": now - timedelta(hours=4), "assigned": "manager", "first_reply_after": 10, "status": "closed", "resolved_after": 50},
        {"created": now - timedelta(hours=4), "assigned": "manager"},
        {"created": now - timedelta(hours=4), "assigned": "admin", "first_reply_after": 30},
    ])
    data = (await client.get(f"{AN}/performance", headers=H("manager"))).json()["data"]
    rows = {r["admin_id"]: r for r in data["admins"]}
    m = rows[str(people["manager"]).lower()]
    assert (m["assigned"], m["resolved"], m["outstanding"], m["avg_first_response_minutes"]) == (2, 1, 1, 10.0)
    assert [r["name"].lower() for r in data["admins"]] == sorted(r["name"].lower() for r in data["admins"])
    assert "not as a ranking" in data["note"]


@pytest.mark.asyncio
async def test_csv_export_has_no_ticket_text_or_notes_and_is_injection_safe(client, factory, people):
    now = datetime.now(timezone.utc)
    await _seed(factory, people, [{"created": now - timedelta(hours=2), "assigned": "manager", "first_reply_after": 5}])
    resp = await client.get(f"{AN}/export.csv", headers=H("manager"))
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    body = resp.text
    for secret in ("TICKETSUBJECT", "TICKETBODY", "INTERNALNOTE", "REPLYTEXT", "alice@example.test"):
        assert secret not in body
    assert "'=HYPERLINK(evil)" in body and ",=HYPERLINK" not in body
    analyst = (await client.get(f"{AN}/export.csv", headers=H("analyst"))).text
    assert "admin_performance" not in analyst


# ================================================================== AI quality

async def _run(client, action="reply-draft", who="admin", tid=None):
    tid = tid or await _ticket(client)
    resp = await client.post(f"{ADMIN}/{tid}/ai/{action}", json={}, headers=H(who))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


@pytest.mark.asyncio
async def test_feedback_is_first_hand_and_negative_feedback_is_queued(client, factory):
    data = await _run(client)
    uid = data["usage_id"]
    other = await client.post(f"{Q}/results/{uid}/feedback", json={"rating": "helpful"}, headers=H("editor"))
    assert other.status_code == 404
    assert (await client.post(f"{Q}/results/{uid}/feedback", json={"rating": "brilliant"}, headers=H("admin"))).status_code == 422
    ok = await client.post(f"{Q}/results/{uid}/feedback", json={"rating": "helpful"}, headers=H("admin"))
    assert ok.status_code == 200 and ok.json()["data"]["queued_for_review"] is False
    neg = await client.post(f"{Q}/results/{uid}/feedback", json={"rating": "incorrect_information", "comment": "Wrong menu", "article_refs": ["faq-login"]}, headers=H("admin"))
    assert neg.json()["data"]["queued_for_review"] is True
    assert (await client.post(f"{Q}/results/{uid}/feedback", json={"rating": "helpful"}, headers=H("alice"))).status_code == 403
    async with factory() as db:
        items = (await db.execute(select(AIReviewItem))).scalars().all()
    assert len(items) == 1 and items[0].reason == "incorrect_information"


@pytest.mark.asyncio
async def test_quality_metrics_from_usage_feedback_and_outcomes(client, factory, fake):
    d1 = await _run(client)
    d2 = await _run(client)
    await _run(client, action="summary")
    fake.mode["openai"] = ("status", 500)
    fake.mode["anthropic"] = ("status", 500)
    fake.mode["cohere"] = ("status", 500)
    tid = await _ticket(client)
    for _ in range(2):
        assert (await client.post(f"{ADMIN}/{tid}/ai/summary", json={}, headers=H("admin"))).status_code >= 500
    m = (await client.get(f"{Q}/metrics", headers=H("reviewer"))).json()["data"]
    assert m["feedback"]["helpful_pct"] is None  # a returned answer is not counted as correct
    await client.post(f"{Q}/results/{d1['usage_id']}/outcome", json={"action": "inserted"}, headers=H("admin"))
    await client.post(f"{Q}/results/{d1['usage_id']}/outcome", json={"action": "sent", "edited": True}, headers=H("admin"))
    await client.post(f"{Q}/results/{d1['usage_id']}/outcome", json={"action": "discarded"}, headers=H("admin"))  # sent is final
    await client.post(f"{Q}/results/{d2['usage_id']}/outcome", json={"action": "discarded"}, headers=H("admin"))
    await client.post(f"{Q}/results/{d2['usage_id']}/feedback", json={"rating": "not_helpful"}, headers=H("admin"))
    m = (await client.get(f"{Q}/metrics", headers=H("reviewer"))).json()["data"]
    o = m["overall"]
    assert (o["requests"], o["success"], o["failed"]) == (5, 3, 2) and o["success_rate_pct"] == 60.0
    assert m["drafts"]["drafts_generated"] == 2 and m["drafts"]["acceptance_rate_pct"] == 50.0 and m["drafts"]["edit_rate_pct"] == 100.0
    assert m["feedback"]["counts"]["not_helpful"] == 1 and m["feedback"]["helpful_pct"] == 0.0
    assert m["repeated_failures"][0]["failures"] == 2
    assert {r["operation"] for r in m["by_operation"]} == {"reply_generation", "ticket_summary"}
    only_failed = (await client.get(f"{Q}/metrics", params={"outcome": "failed"}, headers=H("reviewer"))).json()["data"]
    assert only_failed["overall"]["requests"] == 2
    summary_only = (await client.get(f"{Q}/metrics", params={"operation": "ticket_summary"}, headers=H("reviewer"))).json()["data"]
    assert summary_only["overall"]["requests"] == 3
    assert (await client.get(f"{Q}/metrics", headers=H("editor"))).status_code == 403
    summary_usage = next(r for r in await _usage_rows(factory) if r.operation == "ticket_summary" and r.status == "success")
    resp = await client.post(f"{Q}/results/{summary_usage.id}/outcome", json={"action": "inserted"}, headers=H("admin"))
    assert resp.status_code == 409


async def _usage_rows(factory):
    async with factory() as db:
        return (await db.execute(select(AdminCopilotUsage))).scalars().all()


@pytest.mark.asyncio
async def test_review_queue_shows_redacted_response_and_raises_kb_task(client, factory, fake):
    fake.mode["openai"] = ("ok", {"reply": "Use the key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 to reconnect.", "language": "English"})
    data = await _run(client)
    await client.post(f"{Q}/results/{data['usage_id']}/feedback", json={"rating": "missing_documentation"}, headers=H("admin"))
    assert (await client.get(f"{Q}/review", headers=H("editor"))).status_code == 403
    queue = (await client.get(f"{Q}/review", headers=H("reviewer"))).json()["data"]
    item = queue["items"][0]
    assert item["operation"] == "reply_generation" and item["provider"] == "openai" and item["feedback"][0]["rating"] == "missing_documentation"
    assert item["response_retained"] and "ABCDEFGHIJKLMNOP" not in json.dumps(item["response"])
    decision = await client.post(f"{Q}/review/{item['id']}", json={"status": "reviewed", "note": "Needs MT5 article", "create_kb_task": True,
                                                                   "kb_task_category": "broker_integration"}, headers=H("reviewer"))
    assert decision.status_code == 200 and decision.json()["data"]["kb_task_id"]
    gaps = (await client.get(f"{KBP}/gaps", headers=H("editor"))).json()["data"]
    assert gaps["items"][0]["kind"] == "review_task" and gaps["items"][0]["source"] == "ai_review"
    async with factory() as db:
        articles = (await db.execute(select(KnowledgeArticle))).scalars().all()
        audit = (await db.execute(select(AdminAuditLog.action))).scalars().all()
    assert articles == []  # documentation is never changed automatically
    assert "ai.review_decision" in audit


@pytest.mark.asyncio
async def test_response_snapshot_retention(client, factory, env):
    env.admin_copilot_response_retention_days = 0
    d = await _run(client, action="summary")
    async with factory() as db:
        assert (await db.get(AdminCopilotUsage, uuid.UUID(d["usage_id"]))).response_snapshot is None
    env.admin_copilot_response_retention_days = 30
    d2 = await _run(client, action="summary")
    async with factory() as db:
        row = await db.get(AdminCopilotUsage, uuid.UUID(d2["usage_id"]))
        row.created_at = datetime.now(timezone.utc) - timedelta(days=40)
        await db.commit()
        assert await purge_old_snapshots(db, 30) == 1
        assert (await db.get(AdminCopilotUsage, uuid.UUID(d2["usage_id"]))).response_snapshot is None


# ================================================================== knowledge gaps

@pytest.mark.asyncio
async def test_gap_detection_groups_questions_and_converts_to_draft(client, factory):
    ids = [await _ticket(client, subject=f"Zerodha kite token expired {i}", message="details") for i in range(3)]
    await _ticket(client, subject="Unrelated question about invoices", message="x")
    resp = await client.post(f"{KBP}/gaps/refresh", headers=H("editor"))
    assert resp.status_code == 200, resp.text
    gaps = (await client.get(f"{KBP}/gaps", headers=H("editor"))).json()["data"]["items"]
    gap = next(g for g in gaps if "kite" in g["keywords"] or "zerodha" in g["keywords"])
    assert gap["kind"] == "missing" and gap["ticket_count"] == 3 and sorted(gap["ticket_refs"]) == sorted(ids)
    assert "Zerodha kite token expired 1" not in json.dumps(gaps)  # ticket text is not stored
    await client.post(f"{KBP}/gaps/refresh", headers=H("editor"))
    async with factory() as db:
        assert len((await db.execute(select(KnowledgeGapSuggestion))).scalars().all()) == len(gaps)  # no duplicates
    conv = await client.post(f"{KBP}/gaps/{gap['id']}/convert", headers=H("editor"))
    assert conv.status_code == 200 and conv.json()["data"]["created"] is True
    art = (await client.get(f"{KBP}/articles/{conv.json()['data']['article_id']}", headers=H("editor"))).json()["data"]
    assert art["status"] == "draft" and art["verification_status"] == "needs_review" and art["published_version"] is None
    assert (await client.post(f"{KBP}/gaps/refresh", headers=H("analyst"))).status_code == 403


@pytest.mark.asyncio
async def test_outdated_article_gap_flags_for_review_and_dismiss(client, factory):
    a = await _create(client, title="Kite token renewal", body="## Renew\nRenew the Zerodha kite token every morning from the broker page.", category="broker_integration")
    await _publish(client, a["id"])
    await client.post(f"{KBP}/articles/{a['id']}/verification", json={"status": "needs_review"}, headers=H("editor"))
    for i in range(2):
        await _ticket(client, subject=f"Zerodha kite token renewal fails {i}", message="x")
    await client.post(f"{KBP}/gaps/refresh", headers=H("editor"))
    gaps = (await client.get(f"{KBP}/gaps", headers=H("editor"))).json()["data"]["items"]
    gap = next(g for g in gaps if g["kind"] == "outdated")
    assert gap["article_id"] == a["id"]
    dismissed = await client.post(f"{KBP}/gaps/{gap['id']}/dismiss", headers=H("editor"))
    assert dismissed.json()["data"]["status"] == "dismissed"
    assert all(g["id"] != gap["id"] for g in (await client.get(f"{KBP}/gaps", headers=H("editor"))).json()["data"]["items"])


@pytest.mark.asyncio
async def test_copilot_status_exposes_new_permissions(client):
    perms = (await client.get(f"{AI}/status", headers=H("publisher"))).json()["data"]["permissions"]
    assert perms["manage_knowledge"] and perms["publish_knowledge"] and not perms["view_analytics"] and not perms["review_ai_quality"]
    perms = (await client.get(f"{AI}/status", headers=H("admin"))).json()["data"]["permissions"]
    assert all(perms[k] for k in ("manage_knowledge", "publish_knowledge", "view_analytics", "view_performance", "review_ai_quality", "configure"))
