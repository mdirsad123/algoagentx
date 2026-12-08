"""Final QA: every application module imports, and every mounted API router resolves.

Catches references to removed models (e.g. the deleted LiveTradingApproval) and other broken
imports that only surface when a rarely used module is loaded in production.
"""
from __future__ import annotations

import importlib
import pkgutil

import app


def test_every_app_module_imports():
    import app.main  # noqa: F401  (registers models the way the real process does)

    failures = []
    for info in pkgutil.walk_packages(app.__path__, "app."):
        try:
            importlib.import_module(info.name)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{info.name}: {type(exc).__name__}: {exc}")
    assert failures == []


def test_active_api_router_mounts_routes():
    from app.api.v1.router import api_router
    from app.main import app as fastapi_app

    paths = {getattr(r, "path", "") for r in fastapi_app.routes}
    assert len(api_router.routes) > 100
    for required in ("/api/v1/admin/platform-operations", "/api/v1/admin/live-settings/kill-switch",
                     "/api/v1/funded-backtests/history/calendar", "/health"):
        assert required in paths, required


def test_removed_live_approval_model_is_not_referenced():
    import app.db.models as models

    assert not hasattr(models, "LiveTradingApproval")
    for info in pkgutil.walk_packages(app.__path__, "app."):
        module = importlib.import_module(info.name)
        assert not hasattr(module, "LiveTradingApproval"), info.name
