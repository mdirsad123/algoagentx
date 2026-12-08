"""Support analytics and admin performance (AS-4).

All figures come from the complete ticket dataset with aggregate/grouped SQL (one query per
dataset, no per-ticket queries, never a paginated list). Definitions:

* Period: ``[start, end)``. "Last N days" is rolling from now; a custom range is whole calendar
  days in the requested IANA time zone (default UTC). Daily trends bucket by that zone too.
  Timestamps are stored and compared in UTC.
* Cohort = tickets CREATED in the period (after filters). Cohort metrics: created, resolved (now
  resolved/closed), resolution rate (= resolved / created), average first response, average
  resolution time, SLA compliance, tickets reopened.
* First response = first admin message on the ticket. Tickets without one are excluded from the
  average (never counted as zero) and reported as ``awaiting_first_response``.
* Resolution time = resolution timestamp - created. Resolution timestamp: ``closed_at`` for closed
  tickets, otherwise the latest change to resolved/closed in the activity log. A resolved ticket
  with no recorded timestamp is excluded from averages and counted in
  ``resolution_time_unknown``.
* Resolved in period = tickets currently resolved/closed whose resolution timestamp is in the
  period (any creation date). Reopened in period = reopen events in the period.
* Current snapshot (ignores the period, applies the filters): open backlog, waiting on admin
  (last reply by user), waiting on user (last reply by admin), unassigned, urgent, overdue.
* SLA: calendar minutes per priority, configured by an AI/support settings manager. Without a
  configured policy, SLA compliance and overdue are ``null`` ("not configured"), never invented.
  Compliance = met / (met + breached); tickets still inside their target are excluded.
* CSAT: not collected for support tickets, so reported as unavailable.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.admin_copilot import AdminAISettings
from app.db.models.support_tickets import SupportTicket, SupportTicketEvent, SupportTicketMessage, TicketPriority, TicketStatus
from app.db.models.users import User

DONE = (TicketStatus.RESOLVED, TicketStatus.CLOSED)
PRIORITIES = (TicketPriority.LOW, TicketPriority.MEDIUM, TicketPriority.HIGH, TicketPriority.URGENT)
SLA_ROW_ID = "support_sla"
MAX_RANGE_DAYS = 366


class AnalyticsError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------ SLA policy

class SLATarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first_response_minutes: int = Field(ge=5, le=60 * 24 * 30)
    resolution_minutes: int = Field(ge=15, le=60 * 24 * 90)


class SLAPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    targets: dict[str, SLATarget] = Field(default_factory=dict)

    def model_post_init(self, _: Any) -> None:
        unknown = set(self.targets) - set(PRIORITIES)
        if unknown:
            raise ValueError(f"Unknown priority: {sorted(unknown)[0]}")
        if self.enabled and set(self.targets) != set(PRIORITIES):
            raise ValueError("An enabled SLA policy needs targets for every priority (low, medium, high, urgent).")
        for t in self.targets.values():
            if t.resolution_minutes < t.first_response_minutes:
                raise ValueError("Resolution target must be at least the first-response target.")


async def load_sla(db: AsyncSession) -> SLAPolicy:
    try:
        row = await db.get(AdminAISettings, SLA_ROW_ID)
    except Exception:
        await db.rollback()
        return SLAPolicy()
    if row is None:
        return SLAPolicy()
    try:
        return SLAPolicy.model_validate(row.data or {})
    except Exception:
        return SLAPolicy()


async def save_sla(db: AsyncSession, policy: SLAPolicy, actor: Any) -> SLAPolicy:
    """Persist (in the existing non-secret settings table, separate row). Caller commits with its audit entry."""
    import uuid as _uuid

    row = await db.get(AdminAISettings, SLA_ROW_ID)
    if row is None:
        row = AdminAISettings(id=SLA_ROW_ID, data={})
        db.add(row)
    row.data = policy.model_dump()
    try:
        row.updated_by_id = _uuid.UUID(str(actor))
    except (TypeError, ValueError):
        row.updated_by_id = None
    row.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return policy


# ------------------------------------------------------------------ period & filters

@dataclass
class Period:
    start: datetime
    end: datetime
    tz: ZoneInfo
    label: str

    @property
    def days(self) -> int:
        return max(1, round((self.end - self.start).total_seconds() / 86400))


def resolve_period(*, days: Optional[int], date_from: Optional[str], date_to: Optional[str], tz_name: str = "UTC", now: Optional[datetime] = None) -> Period:
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise AnalyticsError("ANALYTICS_BAD_TIMEZONE", "Unknown time zone.") from None
    now = now or datetime.now(timezone.utc)
    if date_from or date_to:
        if not (date_from and date_to):
            raise AnalyticsError("ANALYTICS_BAD_RANGE", "A custom range needs both a start and an end date.")
        try:
            d1, d2 = date.fromisoformat(date_from), date.fromisoformat(date_to)
        except ValueError:
            raise AnalyticsError("ANALYTICS_BAD_RANGE", "Dates must be YYYY-MM-DD.") from None
        if d2 < d1:
            raise AnalyticsError("ANALYTICS_BAD_RANGE", "The end date is before the start date.")
        if (d2 - d1).days + 1 > MAX_RANGE_DAYS:
            raise AnalyticsError("ANALYTICS_BAD_RANGE", f"The range can be at most {MAX_RANGE_DAYS} days.")
        start = datetime.combine(d1, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        end = datetime.combine(d2 + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        return Period(start, end, tz, f"{d1.isoformat()} to {d2.isoformat()}")
    n = int(days or 30)
    if n < 1 or n > MAX_RANGE_DAYS:
        raise AnalyticsError("ANALYTICS_BAD_RANGE", f"Days must be between 1 and {MAX_RANGE_DAYS}.")
    return Period(now - timedelta(days=n), now, tz, f"Last {n} days")


@dataclass
class Filters:
    category: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    assigned_admin_id: Optional[str] = None  # uuid string, or "unassigned"

    def conditions(self, *, include_status: bool = True) -> list[Any]:
        conds: list[Any] = []
        if self.category:
            conds.append(SupportTicket.category == self.category)
        if self.priority:
            conds.append(SupportTicket.priority == self.priority)
        if include_status and self.status:
            conds.append(SupportTicket.status == self.status)
        if self.assigned_admin_id == "unassigned":
            conds.append(SupportTicket.assigned_admin_id.is_(None))
        elif self.assigned_admin_id:
            import uuid as _uuid

            try:
                conds.append(SupportTicket.assigned_admin_id == _uuid.UUID(self.assigned_admin_id))
            except ValueError:
                raise AnalyticsError("ANALYTICS_BAD_FILTER", "Unknown admin.") from None
        return conds


# ------------------------------------------------------------------ dataset

def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@dataclass
class TicketFacts:
    category: str
    priority: str
    status: str
    assigned_admin_id: Optional[str]
    created_at: datetime
    first_reply_at: Optional[datetime]
    resolved_at: Optional[datetime]
    reopen_count: int

    @property
    def done(self) -> bool:
        return self.status in DONE

    @property
    def first_response_minutes(self) -> Optional[float]:
        return (self.first_reply_at - self.created_at).total_seconds() / 60 if self.first_reply_at else None

    @property
    def resolution_minutes(self) -> Optional[float]:
        if not self.done or not self.resolved_at:
            return None
        return max(0.0, (self.resolved_at - self.created_at).total_seconds() / 60)


def _facts_query(conds: list[Any]):
    first_reply = (
        select(SupportTicketMessage.ticket_id.label("tid"), func.min(SupportTicketMessage.created_at).label("first_reply_at"))
        .where(SupportTicketMessage.sender_role == "admin")
        .group_by(SupportTicketMessage.ticket_id)
        .subquery()
    )
    done_values = list(DONE)
    resolved_evt = or_(
        and_(SupportTicketEvent.event_type == "status_changed", SupportTicketEvent.to_value.in_(done_values)),
        SupportTicketEvent.event_type == "closed_by_user",
    )
    reopen_evt = or_(
        SupportTicketEvent.event_type == "reopened",
        and_(SupportTicketEvent.event_type == "status_changed", SupportTicketEvent.from_value.in_(done_values), SupportTicketEvent.to_value.notin_(done_values)),
    )
    events = (
        select(
            SupportTicketEvent.ticket_id.label("tid"),
            func.max(case((resolved_evt, SupportTicketEvent.created_at), else_=None)).label("resolved_evt_at"),
            func.sum(case((reopen_evt, 1), else_=0)).label("reopens"),
        )
        .group_by(SupportTicketEvent.ticket_id)
        .subquery()
    )
    q = (
        select(
            SupportTicket.category, SupportTicket.priority, SupportTicket.status, SupportTicket.assigned_admin_id,
            SupportTicket.created_at, SupportTicket.closed_at, first_reply.c.first_reply_at, events.c.resolved_evt_at, events.c.reopens,
        )
        .select_from(SupportTicket)
        .outerjoin(first_reply, first_reply.c.tid == SupportTicket.id)
        .outerjoin(events, events.c.tid == SupportTicket.id)
    )
    return q.where(and_(*conds)) if conds else q


def _to_facts(rows: Iterable[Any]) -> list[TicketFacts]:
    out: list[TicketFacts] = []
    for category, priority, status, assigned, created, closed, first_reply, resolved_evt, reopens in rows:
        status = str(status or "")
        resolved_at = None
        if status in DONE:
            resolved_at = _utc(closed) if status == TicketStatus.CLOSED and closed else _utc(resolved_evt)
            if resolved_at is None and closed:
                resolved_at = _utc(closed)
        out.append(TicketFacts(
            category=str(category or "other"), priority=str(priority or "medium"), status=status,
            assigned_admin_id=str(assigned).lower() if assigned else None, created_at=_utc(created),
            first_reply_at=_utc(first_reply), resolved_at=resolved_at, reopen_count=int(reopens or 0),
        ))
    return out


async def load_facts(db: AsyncSession, conds: list[Any]) -> list[TicketFacts]:
    return _to_facts((await db.execute(_facts_query(conds))).all())


# ------------------------------------------------------------------ aggregation

def _avg(values: list[float]) -> Optional[float]:
    return round(sum(values) / len(values), 1) if values else None


def _median(values: list[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return round(ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2, 1)


def _sla(facts: list[TicketFacts], policy: SLAPolicy, now: datetime) -> Optional[dict[str, Any]]:
    if not policy.enabled:
        return None
    fr = {"met": 0, "breached": 0, "pending": 0}
    res = {"met": 0, "breached": 0, "pending": 0}
    for f in facts:
        target = policy.targets.get(f.priority)
        if target is None:
            continue
        if f.first_response_minutes is not None:
            fr["met" if f.first_response_minutes <= target.first_response_minutes else "breached"] += 1
        elif (now - f.created_at).total_seconds() / 60 > target.first_response_minutes:
            fr["breached"] += 1
        else:
            fr["pending"] += 1
        if f.resolution_minutes is not None:
            res["met" if f.resolution_minutes <= target.resolution_minutes else "breached"] += 1
        elif not f.done and (now - f.created_at).total_seconds() / 60 > target.resolution_minutes:
            res["breached"] += 1
        else:
            res["pending"] += 1

    def rate(d: dict[str, int]) -> Optional[float]:
        decided = d["met"] + d["breached"]
        return round(100 * d["met"] / decided, 1) if decided else None

    return {"first_response": {**fr, "compliance_pct": rate(fr)}, "resolution": {**res, "compliance_pct": rate(res)}}


def _cohort(facts: list[TicketFacts], policy: SLAPolicy, now: datetime) -> dict[str, Any]:
    created = len(facts)
    resolved = sum(1 for f in facts if f.done)
    fr = [f.first_response_minutes for f in facts if f.first_response_minutes is not None]
    rt = [f.resolution_minutes for f in facts if f.resolution_minutes is not None]
    return {
        "created": created,
        "resolved": resolved,
        "resolution_rate_pct": round(100 * resolved / created, 1) if created else None,
        "avg_first_response_minutes": _avg(fr),
        "median_first_response_minutes": _median(fr),
        "awaiting_first_response": sum(1 for f in facts if f.first_reply_at is None and not f.done),
        "avg_resolution_minutes": _avg(rt),
        "median_resolution_minutes": _median(rt),
        "resolution_time_unknown": sum(1 for f in facts if f.done and f.resolved_at is None),
        "reopened_tickets": sum(1 for f in facts if f.reopen_count > 0),
        "sla": _sla(facts, policy, now),
    }


def _overdue(f: TicketFacts, policy: SLAPolicy, now: datetime) -> bool:
    target = policy.targets.get(f.priority)
    if target is None or f.done:
        return False
    age = (now - f.created_at).total_seconds() / 60
    return (f.first_reply_at is None and age > target.first_response_minutes) or age > target.resolution_minutes


async def _snapshot(db: AsyncSession, filters: Filters, policy: SLAPolicy, now: datetime) -> dict[str, Any]:
    conds = filters.conditions()
    open_cond = SupportTicket.status.notin_(list(DONE))
    q = select(
        func.count(SupportTicket.id),
        func.sum(case((open_cond, 1), else_=0)),
        func.sum(case((and_(open_cond, SupportTicket.last_reply_by == "user"), 1), else_=0)),
        func.sum(case((and_(open_cond, SupportTicket.last_reply_by == "admin"), 1), else_=0)),
        func.sum(case((and_(open_cond, SupportTicket.assigned_admin_id.is_(None)), 1), else_=0)),
        func.sum(case((and_(open_cond, SupportTicket.priority == TicketPriority.URGENT), 1), else_=0)),
        func.sum(case((SupportTicket.status.in_(list(DONE)), 1), else_=0)),
    )
    if conds:
        q = q.where(and_(*conds))
    total, open_, waiting_admin, waiting_user, unassigned, urgent, resolved = (await db.execute(q)).one()
    overdue = None
    if policy.enabled:
        open_facts = await load_facts(db, [*conds, open_cond])
        overdue = sum(1 for f in open_facts if _overdue(f, policy, now))
    return {
        "total": int(total or 0),
        "open": int(open_ or 0),
        "backlog": int(open_ or 0),
        "waiting_admin": int(waiting_admin or 0),
        "waiting_user": int(waiting_user or 0),
        "unassigned": int(unassigned or 0),
        "urgent": int(urgent or 0),
        "resolved_or_closed": int(resolved or 0),
        "overdue": overdue,
    }


def _group(facts: list[TicketFacts], key: str, policy: SLAPolicy, now: datetime) -> list[dict[str, Any]]:
    groups: dict[str, list[TicketFacts]] = defaultdict(list)
    for f in facts:
        groups[getattr(f, key)].append(f)
    rows = []
    for value, items in groups.items():
        c = _cohort(items, policy, now)
        rows.append({key: value, **{k: c[k] for k in ("created", "resolved", "resolution_rate_pct", "avg_first_response_minutes", "avg_resolution_minutes", "reopened_tickets")},
                     "sla_first_response_pct": (c["sla"] or {}).get("first_response", {}).get("compliance_pct") if c["sla"] else None,
                     "open": sum(1 for f in items if not f.done)})
    rows.sort(key=lambda r: (-r["created"], str(r[key])))
    return rows


def _daily(period: Period, created: list[TicketFacts], resolved: list[TicketFacts], reopen_times: list[datetime]) -> list[dict[str, Any]]:
    start_local = period.start.astimezone(period.tz).date()
    end_local = (period.end - timedelta(microseconds=1)).astimezone(period.tz).date()
    days: dict[str, dict[str, Any]] = {}
    d = start_local
    while d <= end_local and len(days) <= MAX_RANGE_DAYS + 1:
        days[d.isoformat()] = {"date": d.isoformat(), "created": 0, "resolved": 0, "reopened": 0, "_fr": []}
        d += timedelta(days=1)

    def bucket(ts: datetime) -> Optional[dict[str, Any]]:
        return days.get(ts.astimezone(period.tz).date().isoformat())

    for f in created:
        b = bucket(f.created_at)
        if b is not None:
            b["created"] += 1
            if f.first_response_minutes is not None:
                b["_fr"].append(f.first_response_minutes)
    for f in resolved:
        b = bucket(f.resolved_at)
        if b is not None:
            b["resolved"] += 1
    for ts in reopen_times:
        b = bucket(ts)
        if b is not None:
            b["reopened"] += 1
    out = []
    for b in days.values():
        fr = b.pop("_fr")
        b["avg_first_response_minutes"] = _avg(fr)
        out.append(b)
    return out


async def _resolved_in_period(db: AsyncSession, filters: Filters, period: Period) -> list[TicketFacts]:
    # Resolution happens no later than the ticket's last update, so updated_at bounds the scan.
    conds = [*filters.conditions(), SupportTicket.status.in_(list(DONE)), SupportTicket.updated_at >= period.start]
    facts = await load_facts(db, conds)
    return [f for f in facts if f.resolved_at is not None and period.start <= f.resolved_at < period.end]


async def _reopen_times(db: AsyncSession, filters: Filters, period: Period) -> list[datetime]:
    done_values = list(DONE)
    reopen_evt = or_(
        SupportTicketEvent.event_type == "reopened",
        and_(SupportTicketEvent.event_type == "status_changed", SupportTicketEvent.from_value.in_(done_values), SupportTicketEvent.to_value.notin_(done_values)),
    )
    q = (
        select(SupportTicketEvent.created_at)
        .join(SupportTicket, SupportTicket.id == SupportTicketEvent.ticket_id)
        .where(reopen_evt, SupportTicketEvent.created_at >= period.start, SupportTicketEvent.created_at < period.end, *filters.conditions(include_status=False))
    )
    return [_utc(ts) for ts in (await db.execute(q)).scalars().all()]


async def support_analytics(db: AsyncSession, period: Period, filters: Filters, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    policy = await load_sla(db)
    cohort_facts = await load_facts(db, [*filters.conditions(), SupportTicket.created_at >= period.start, SupportTicket.created_at < period.end])
    resolved = await _resolved_in_period(db, filters, period)
    reopen_times = await _reopen_times(db, filters, period)
    snapshot = await _snapshot(db, filters, policy, now)
    return {
        "period": {"start": period.start.isoformat(), "end": period.end.isoformat(), "timezone": str(period.tz.key), "label": period.label},
        "filters": {"category": filters.category, "priority": filters.priority, "status": filters.status, "assigned_admin_id": filters.assigned_admin_id},
        "snapshot": snapshot,
        "cohort": _cohort(cohort_facts, policy, now),
        "activity": {"resolved_in_period": len(resolved), "reopened_in_period": len(reopen_times),
                     "avg_resolution_minutes_of_resolved": _avg([f.resolution_minutes for f in resolved if f.resolution_minutes is not None])},
        "by_category": _group(cohort_facts, "category", policy, now),
        "by_priority": _group(cohort_facts, "priority", policy, now),
        "daily": _daily(period, cohort_facts, resolved, reopen_times),
        "sla_policy": policy.model_dump(),
        "sla_configured": policy.enabled,
        "csat": {"available": False, "reason": "Customer satisfaction ratings are not collected for support tickets yet."},
        "generated_at": now.isoformat(),
    }


async def _admin_names(db: AsyncSession, ids: Iterable[str]) -> dict[str, str]:
    import uuid as _uuid

    uids = []
    for i in ids:
        try:
            uids.append(_uuid.UUID(str(i)))
        except ValueError:
            continue
    if not uids:
        return {}
    rows = (await db.execute(select(User.id, User.fullname, User.email).where(User.id.in_(uids)))).all()
    return {str(uid).lower(): (fullname or email or "Admin") for uid, fullname, email in rows}


async def admin_performance(db: AsyncSession, period: Period, filters: Filters, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    policy = await load_sla(db)
    base = filters.conditions()
    cohort = await load_facts(db, [*base, SupportTicket.created_at >= period.start, SupportTicket.created_at < period.end, SupportTicket.assigned_admin_id.isnot(None)])
    outstanding_q = (
        select(SupportTicket.assigned_admin_id, func.count(SupportTicket.id))
        .where(SupportTicket.assigned_admin_id.isnot(None), SupportTicket.status.notin_(list(DONE)), *filters.conditions(include_status=False))
        .group_by(SupportTicket.assigned_admin_id)
    )
    outstanding = {str(a).lower(): int(n) for a, n in (await db.execute(outstanding_q)).all()}
    by_admin: dict[str, list[TicketFacts]] = defaultdict(list)
    for f in cohort:
        by_admin[f.assigned_admin_id].append(f)
    ids = set(by_admin) | set(outstanding)
    names = await _admin_names(db, ids)
    rows = []
    for admin_id in ids:
        items = by_admin.get(admin_id, [])
        c = _cohort(items, policy, now)
        rows.append({
            "admin_id": admin_id,
            "name": names.get(admin_id, "Former admin"),
            "assigned": len(items),
            "resolved": c["resolved"],
            "resolution_rate_pct": c["resolution_rate_pct"],
            "avg_first_response_minutes": c["avg_first_response_minutes"],
            "avg_resolution_minutes": c["avg_resolution_minutes"],
            "reopened_tickets": c["reopened_tickets"],
            "outstanding": outstanding.get(admin_id, 0),
            "urgent_or_high_share_pct": round(100 * sum(1 for f in items if f.priority in ("urgent", "high")) / len(items), 1) if items else None,
            "sla_first_response_pct": c["sla"]["first_response"]["compliance_pct"] if c["sla"] else None,
            "sla_resolution_pct": c["sla"]["resolution"]["compliance_pct"] if c["sla"] else None,
        })
    rows.sort(key=lambda r: r["name"].lower())  # alphabetical on purpose: this is not a leaderboard
    return {
        "period": {"start": period.start.isoformat(), "end": period.end.isoformat(), "timezone": str(period.tz.key), "label": period.label},
        "admins": rows,
        "sla_configured": policy.enabled,
        "note": "Figures cover tickets currently assigned to each admin and created in the period. Ticket mix, priority and complexity differ between admins, so compare figures in context, not as a ranking.",
        "generated_at": now.isoformat(),
    }


def analytics_csv(report: dict[str, Any], performance: Optional[dict[str, Any]] = None) -> str:
    """Aggregate figures only: no ticket text, customer data or internal notes."""
    buf = io.StringIO()
    raw = csv.writer(buf)

    class _SafeWriter:
        """Neutralise spreadsheet formulas (CSV injection) in every text cell."""

        @staticmethod
        def writerow(row: list[Any]) -> None:
            raw.writerow([("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v for v in row])

    w = _SafeWriter()
    period = report["period"]
    w.writerow(["AlgoAgentX support analytics", period["label"], period["start"], period["end"], period["timezone"]])
    w.writerow([])
    w.writerow(["Section", "Metric", "Value"])
    for section in ("snapshot", "cohort", "activity"):
        for key, value in report[section].items():
            if key == "sla":
                continue
            w.writerow([section, key, "" if value is None else value])
    sla = report["cohort"].get("sla")
    w.writerow(["sla", "first_response_compliance_pct", (sla or {}).get("first_response", {}).get("compliance_pct", "not configured") if sla else "not configured"])
    w.writerow(["sla", "resolution_compliance_pct", (sla or {}).get("resolution", {}).get("compliance_pct", "not configured") if sla else "not configured"])
    for name in ("by_category", "by_priority"):
        rows = report[name]
        w.writerow([])
        if rows:
            w.writerow([name, *rows[0].keys()])
            for r in rows:
                w.writerow(["", *["" if v is None else v for v in r.values()]])
    w.writerow([])
    w.writerow(["daily", "date", "created", "resolved", "reopened", "avg_first_response_minutes"])
    for d in report["daily"]:
        w.writerow(["", d["date"], d["created"], d["resolved"], d["reopened"], "" if d["avg_first_response_minutes"] is None else d["avg_first_response_minutes"]])
    if performance:
        w.writerow([])
        w.writerow(["admin_performance", "name", "assigned", "resolved", "outstanding", "avg_first_response_minutes", "avg_resolution_minutes", "reopened_tickets", "sla_first_response_pct"])
        for r in performance["admins"]:
            w.writerow(["", r["name"], r["assigned"], r["resolved"], r["outstanding"], r["avg_first_response_minutes"] or "", r["avg_resolution_minutes"] or "", r["reopened_tickets"], r["sla_first_response_pct"] if r["sla_first_response_pct"] is not None else ""])
    return buf.getvalue()
