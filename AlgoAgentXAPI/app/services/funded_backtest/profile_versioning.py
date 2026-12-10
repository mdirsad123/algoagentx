"""Funded profile versioning schema readiness helpers.

PostgreSQL remains authoritative. This check keeps Phase 6 APIs fail-closed and
returns a clear not-migrated response until the additive Phase 6 migration exists.
"""
from __future__ import annotations

import time
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SCHEMA: dict[str, float | bool] = {"ready": False, "checked": 0.0}


async def profile_version_schema_ready(db: AsyncSession, *, ttl_seconds: float = 300.0) -> bool:
    if _SCHEMA["ready"]:
        return True
    checked = float(_SCHEMA["checked"])
    if checked and time.monotonic() - checked < ttl_seconds:
        return False
    ready = bool((await db.execute(text(
        "SELECT to_regclass('funded_account_profile_versions') IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'funded_account_profiles' AND column_name = 'version') "
        "AND EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'funded_account_profiles' AND column_name = 'source_template_id') "
        "AND EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'funded_account_profiles' AND column_name = 'metadata_json')"
    ))).scalar())
    _SCHEMA.update(ready=ready, checked=time.monotonic())
    return ready


def reset_profile_version_schema_cache_for_tests() -> None:
    _SCHEMA.update(ready=False, checked=0.0)
