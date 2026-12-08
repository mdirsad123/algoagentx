"""AS-2: Admin support workspace - queues, stats, search, pagination, internal notes, activity,
assignment validation, customer context and attachment access.

In-memory SQLite; no network, no AI. User-facing ticket endpoints are exercised to prove internal
notes never reach customers and existing user flows keep working.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import String, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import support_tickets as tickets_api
from app.core.dependencies import get_admin_user, get_current_user, get_db
from app.db.base import Base
from app.db.models import User
from app.db.models.support_tickets import (
    SupportTicket,
    SupportTicketAttachment,
    SupportTicketEvent,
    SupportTicketInternalNote,
    SupportTicketMessage,
)

TABLES = [
    "users",
    "support_tickets",
    "support_ticket_messages",
    "support_ticket_attachments",
    "support_ticket_internal_notes",
    "support_ticket_events",
    "notifications",
]
USER = "/api/v1/support-tickets"
ADMIN = "/api/v1/admin/support-tickets"


def _dashed_text(column):
    """SQLite stores UUIDs as 32 hex chars; render them dashed like PostgreSQL's ::text."""
    c = func.lower(cast(column, String))
    return func.substr(c, 1, 8) + "-" + func.substr(c, 9, 4) + "-" + func.substr(c, 13, 4) + "-" + func.substr(c, 17, 4) + "-" + func.substr(c, 21, 12)


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES]))
    yield sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def people(factory):
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "admin", "admin2", "mallory")}
    async with factory() as db:
        for name, uid in ids.items():
            db.add(User(
                id=uid,
                email=f"{name}@example.test",
                fullname=name.title(),
                role="admin" if name.startswith("admin") else "user",
                email_verified=True,
                mobile="+910000000000",
                google_sub=f"google-{name}",
                password_hash="$2b$12$secret-hash",
            ))
        await db.commit()
    return ids


@pytest_asyncio.fixture
async def client(factory, people, monkeypatch):
    monkeypatch.setattr(tickets_api, "column_text", _dashed_text)

    async def no_entitlements(db, user_id):  # plans tables are not part of this schema
        raise RuntimeError("no plans in test schema")

    monkeypatch.setattr("app.services.subscriptions.entitlements.get_user_entitlements", no_entitlements)

    app = FastAPI()
    app.include_router(tickets_api.router, prefix=USER)
    app.include_router(tickets_api.admin_router, prefix=ADMIN)

    async def override_db():
        async with factory() as db:
            yield db

    def identity(request: Request):
        name = request.headers.get("x-test-user")
        if name not in people:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        return {"user_id": str(people[name]), "role": "admin" if name.startswith("admin") else "user", "mfa": True}

    def admin_only(request: Request):
        user = identity(request)
        if user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")
        return user

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = identity
    app.dependency_overrides[get_admin_user] = admin_only
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http


def H(name):
    return {"x-test-user": name}


async def _ticket(client, user="alice", subject="Login broken", message="I cannot sign in", **extra):
    resp = await client.post(USER, json={"subject": subject, "message": message, **extra}, headers=H(user))
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["id"]


# ------------------------------------------------------------------ authorization

@pytest.mark.asyncio
async def test_admin_endpoints_reject_non_admins(client):
    tid = await _ticket(client)
    for method, path in [
        ("get", ADMIN), ("get", f"{ADMIN}/stats"), ("get", f"{ADMIN}/assignees"), ("get", f"{ADMIN}/{tid}"),
        ("get", f"{ADMIN}/{tid}/notes"), ("get", f"{ADMIN}/{tid}/activity"), ("get", f"{ADMIN}/{tid}/context"),
    ]:
        assert (await getattr(client, method)(path, headers=H("alice"))).status_code == 403, path
    resp = await client.post(f"{ADMIN}/{tid}/notes", json={"body": "x"}, headers=H("alice"))
    assert resp.status_code == 403
    assert (await client.get(f"{ADMIN}/stats")).status_code == 401


# ------------------------------------------------------------------ inbox: queues, stats, search, pagination

@pytest.mark.asyncio
async def test_queues_and_stats_are_accurate(client, people):
    t_new = await _ticket(client, subject="New one")
    t_urgent = await _ticket(client, "bob", subject="Payment failed", priority="urgent", category="billing")
    t_answered = await _ticket(client, subject="Answered")
    t_mine = await _ticket(client, "bob", subject="Mine")
    t_done = await _ticket(client, subject="Done")

    await client.post(f"{ADMIN}/{t_answered}/messages", json={"message": "Try again now"}, headers=H("admin2"))
    await client.post(f"{ADMIN}/{t_mine}/assign", headers=H("admin"))
    await client.patch(f"{ADMIN}/{t_done}", json={"status": "resolved"}, headers=H("admin"))

    stats = (await client.get(f"{ADMIN}/stats", headers=H("admin"))).json()["data"]
    assert stats == {
        "all": 5, "active": 4, "mine": 1, "unassigned": 2, "urgent": 1,
        "waiting_admin": 3, "waiting_user": 1, "resolved": 1,
    }

    async def queue(name):
        data = (await client.get(ADMIN, params={"queue": name}, headers=H("admin"))).json()["data"]
        return {i["id"] for i in data["items"]}, data["total"]

    assert await queue("mine") == ({t_mine}, 1)
    assert await queue("unassigned") == ({t_new, t_urgent}, 2)
    assert await queue("urgent") == ({t_urgent}, 1)
    assert await queue("waiting_user") == ({t_answered}, 1)
    assert await queue("resolved") == ({t_done}, 1)
    assert (await queue("waiting_admin"))[1] == 3
    assert (await client.get(ADMIN, params={"queue": "bogus"}, headers=H("admin"))).status_code == 422

    # "mine" is per admin.
    other = (await client.get(f"{ADMIN}/stats", headers=H("admin2"))).json()["data"]
    assert other["mine"] == 1  # admin2 was auto-assigned by replying


@pytest.mark.asyncio
async def test_user_reply_moves_ticket_back_to_waiting_admin(client):
    tid = await _ticket(client)
    await client.post(f"{ADMIN}/{tid}/messages", json={"message": "Please send a screenshot"}, headers=H("admin"))
    assert (await client.get(f"{ADMIN}/stats", headers=H("admin"))).json()["data"]["waiting_user"] == 1
    await client.post(f"{USER}/{tid}/messages", json={"message": "Here it is"}, headers=H("alice"))
    stats = (await client.get(f"{ADMIN}/stats", headers=H("admin"))).json()["data"]
    assert (stats["waiting_admin"], stats["waiting_user"]) == (1, 0)


@pytest.mark.asyncio
async def test_search_filters_sort_and_pagination(client):
    ids = [await _ticket(client, subject=f"Backtest issue {i}", category="backtest") for i in range(5)]
    await _ticket(client, "bob", subject="Broker disconnected", category="broker", priority="urgent")

    page1 = (await client.get(ADMIN, params={"limit": 2, "skip": 0}, headers=H("admin"))).json()["data"]
    page3 = (await client.get(ADMIN, params={"limit": 2, "skip": 4}, headers=H("admin"))).json()["data"]
    assert page1["total"] == 6 and len(page1["items"]) == 2 and len(page3["items"]) == 2
    assert not {i["id"] for i in page1["items"]} & {i["id"] for i in page3["items"]}

    by_email = (await client.get(ADMIN, params={"search": "bob@example"}, headers=H("admin"))).json()["data"]
    assert [i["subject"] for i in by_email["items"]] == ["Broker disconnected"]
    by_id = (await client.get(ADMIN, params={"search": ids[2]}, headers=H("admin"))).json()["data"]
    assert [i["id"] for i in by_id["items"]] == [ids[2]]
    by_cat = (await client.get(ADMIN, params={"category": "broker", "priority": "urgent"}, headers=H("admin"))).json()["data"]
    assert by_cat["total"] == 1
    by_priority = (await client.get(ADMIN, params={"sort": "priority"}, headers=H("admin"))).json()["data"]
    assert by_priority["items"][0]["priority"] == "urgent"
    assert (await client.get(ADMIN, params={"sort": "nope"}, headers=H("admin"))).status_code == 422


@pytest.mark.asyncio
async def test_list_and_detail_include_admin_fields(client):
    tid = await _ticket(client)
    await client.post(f"{ADMIN}/{tid}/messages", json={"message": "On it"}, headers=H("admin"))
    item = (await client.get(ADMIN, headers=H("admin"))).json()["data"]["items"][0]
    assert item["assigned_admin_name"] == "Admin" and item["assigned_admin_email"] == "admin@example.test"
    assert item["first_admin_reply_at"] and item["waiting_on"] == "user" and item["last_activity_at"]
    assert item["user_email"] == "alice@example.test"
    detail = (await client.get(f"{ADMIN}/{tid}", headers=H("admin"))).json()["data"]
    assert detail["assigned_admin_name"] == "Admin" and len(detail["messages"]) == 2


# ------------------------------------------------------------------ internal notes are private

@pytest.mark.asyncio
async def test_internal_notes_never_reach_the_customer(client, factory):
    tid = await _ticket(client)
    secret = "INTERNAL: suspected chargeback, do not refund"
    resp = await client.post(f"{ADMIN}/{tid}/notes", json={"body": secret}, headers=H("admin"))
    assert resp.status_code == 201 and resp.json()["data"]["internal"] is True
    await client.post(f"{ADMIN}/{tid}/messages", json={"message": "Public reply"}, headers=H("admin"))

    notes = (await client.get(f"{ADMIN}/{tid}/notes", headers=H("admin2"))).json()["data"]["items"]
    assert [n["body"] for n in notes] == [secret] and notes[0]["author_name"] == "Admin"

    for path in (f"{USER}/{tid}", USER):
        body = (await client.get(path, headers=H("alice"))).text
        assert "chargeback" not in body and "INTERNAL" not in body
    user_view = (await client.get(f"{USER}/{tid}", headers=H("alice"))).json()["data"]
    assert [m["message"] for m in user_view["messages"]] == ["I cannot sign in", "Public reply"]
    assert "chargeback" not in (await client.get(f"{ADMIN}/{tid}", headers=H("admin"))).text  # notes are a separate resource

    # A note is not a reply: no status change, no customer notification, no message row.
    async with factory() as db:
        ticket = await db.get(SupportTicket, uuid.UUID(tid))
        msgs = (await db.execute(select(SupportTicketMessage.message))).scalars().all()
        notified = (await db.execute(text("SELECT message FROM notifications"))).scalars().all()
    assert secret not in msgs and not any("chargeback" in (n or "") for n in notified)
    assert ticket.last_reply_by == "admin"  # from the public reply only

    assert (await client.post(f"{ADMIN}/{tid}/notes", json={"body": "   "}, headers=H("admin"))).status_code == 422
    assert (await client.post(f"{ADMIN}/{tid}/notes", json={"body": "x" * 5001}, headers=H("admin"))).status_code == 422
    assert (await client.get(f"{ADMIN}/{uuid.uuid4()}/notes", headers=H("admin"))).status_code == 404


# ------------------------------------------------------------------ assignment, status, priority + activity

@pytest.mark.asyncio
async def test_assignment_validation_and_activity(client, people, factory):
    tid = await _ticket(client)
    assignees = (await client.get(f"{ADMIN}/assignees", headers=H("admin"))).json()["data"]["items"]
    assert {a["email"] for a in assignees} == {"admin@example.test", "admin2@example.test"}
    assert all(set(a) == {"id", "email", "name", "is_me"} for a in assignees)

    bad = await client.post(f"{ADMIN}/{tid}/assign", json={"admin_id": str(people["mallory"])}, headers=H("admin"))
    assert bad.status_code == 422
    bad = await client.patch(f"{ADMIN}/{tid}", json={"assigned_admin_id": str(people["bob"])}, headers=H("admin"))
    assert bad.status_code == 422

    ok = await client.post(f"{ADMIN}/{tid}/assign", json={"admin_id": str(people["admin2"])}, headers=H("admin"))
    assert ok.status_code == 200 and ok.json()["data"]["status"] == "in_progress"
    async with factory() as db:
        notes = (await db.execute(text("SELECT title FROM notifications WHERE CAST(user_id AS TEXT) LIKE :u"), {"u": f"%{people['admin2'].hex}%"})).scalars().all()
    assert "Support ticket assigned to you" in notes

    await client.patch(f"{ADMIN}/{tid}", json={"priority": "urgent", "category": "billing"}, headers=H("admin"))
    unassign = await client.post(f"{ADMIN}/{tid}/assign", json={"unassign": True}, headers=H("admin"))
    assert unassign.json()["data"]["assigned_admin_id"] is None
    await client.post(f"{ADMIN}/{tid}/notes", json={"body": "checked logs"}, headers=H("admin"))
    await client.post(f"{USER}/{tid}/messages", json={"message": "any update?"}, headers=H("alice"))
    await client.patch(f"{USER}/{tid}/close", headers=H("alice"))
    await client.post(f"{USER}/{tid}/messages", json={"message": "actually still broken"}, headers=H("alice"))

    events = (await client.get(f"{ADMIN}/{tid}/activity", headers=H("admin"))).json()["data"]["items"]
    kinds = [e["event_type"] for e in events]
    assert kinds == [
        "created", "assigned", "status_changed", "priority_changed", "category_changed",
        "unassigned", "note_added", "user_reply", "closed_by_user", "user_reply", "reopened",
    ]
    assert events[3]["from_value"] == "medium" and events[3]["to_value"] == "urgent"
    assert events[0]["actor_name"] == "Alice" and events[1]["actor_name"] == "Admin"
    assert "checked logs" not in str(events)  # activity never stores note/message text


@pytest.mark.asyncio
async def test_admin_reply_records_reply_status_and_auto_assignment(client):
    tid = await _ticket(client)
    await client.post(f"{ADMIN}/{tid}/messages", json={"message": "Fixed", "status": "resolved"}, headers=H("admin"))
    events = (await client.get(f"{ADMIN}/{tid}/activity", headers=H("admin"))).json()["data"]["items"]
    assert [e["event_type"] for e in events] == ["created", "admin_reply", "status_changed", "assigned"]


@pytest.mark.asyncio
async def test_legacy_ticket_activity_derives_creation(client, factory, people):
    async with factory() as db:
        t = SupportTicket(user_id=people["alice"], subject="Old", message="old", category="other")
        db.add(t)
        await db.commit()
        tid = str(t.id)
    events = (await client.get(f"{ADMIN}/{tid}/activity", headers=H("admin"))).json()["data"]["items"]
    assert [e["event_type"] for e in events] == ["created"] and events[0]["derived"] is True


@pytest.mark.asyncio
async def test_activity_logging_failure_never_breaks_ticket_operations(client, factory):
    tid = await _ticket(client)
    async with factory() as db:
        await db.execute(text("DROP TABLE support_ticket_events"))
        await db.commit()
    assert (await client.patch(f"{ADMIN}/{tid}", json={"status": "in_progress"}, headers=H("admin"))).status_code == 200
    assert (await client.post(f"{ADMIN}/{tid}/messages", json={"message": "hi"}, headers=H("admin"))).status_code == 201
    assert (await client.post(f"{USER}/{tid}/messages", json={"message": "thanks"}, headers=H("alice"))).status_code == 201
    assert (await client.post(USER, json={"subject": "s", "message": "m"}, headers=H("alice"))).status_code == 201


# ------------------------------------------------------------------ customer context

@pytest.mark.asyncio
async def test_customer_context_exposes_only_authorised_fields(client, people):
    current = await _ticket(client)
    older = await _ticket(client, subject="Earlier problem")
    await client.patch(f"{ADMIN}/{older}", json={"status": "closed"}, headers=H("admin"))
    await _ticket(client, "bob", subject="Bob's ticket")

    data = (await client.get(f"{ADMIN}/{current}/context", headers=H("admin"))).json()["data"]
    customer = data["customer"]
    assert customer["id"] == str(people["alice"]) and customer["email"] == "alice@example.test"
    assert set(customer) == {"id", "email", "name", "role", "created_at", "email_verified", "auth_provider", "last_login_at", "is_active"}
    raw = str(data)
    for forbidden in ("secret-hash", "+910000000000", "google-alice", "password", "encrypted"):
        assert forbidden not in raw
    assert data["tickets"]["total"] == 2 and data["tickets"]["open"] == 1
    assert [t["subject"] for t in data["tickets"]["recent"]] == ["Earlier problem"]  # current excluded, Bob's never included
    assert set(data["references"]) == {"broker_connections", "live_deployments"}
    assert data["plan"] is None  # entitlements unavailable -> omitted, not an error


# ------------------------------------------------------------------ attachments

@pytest.mark.asyncio
async def test_attachment_access_is_owner_or_admin_only(client, factory, people, tmp_path):
    tid = await _ticket(client)
    stored = tmp_path / "proof.png"
    stored.write_bytes(b"\x89PNG fake")
    async with factory() as db:
        att = SupportTicketAttachment(ticket_id=uuid.UUID(tid), uploaded_by_id=people["alice"], original_filename="proof.png", stored_filename="x_proof.png", file_path=str(stored), content_type="image/png", size_bytes=9)
        db.add(att)
        await db.commit()
        att_id = str(att.id)
    url = f"{USER}/{tid}/attachments/{att_id}"
    assert (await client.get(url, headers=H("bob"))).status_code == 404
    owner = await client.get(url, headers=H("alice"))
    admin = await client.get(url, headers=H("admin"))
    assert owner.status_code == admin.status_code == 200 and admin.content == b"\x89PNG fake"
    assert "attachment" in admin.headers.get("content-disposition", "")
    assert (await client.get(f"{USER}/{tid}/attachments/{uuid.uuid4()}", headers=H("admin"))).status_code == 404
