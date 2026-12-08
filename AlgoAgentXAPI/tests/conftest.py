import logging
import os
import smtplib

import pytest

# Tests must never send real email. The local .env can enable SMTP with real credentials, so force it
# off before app settings load (environment variables win over .env) ...
os.environ["SMTP_ENABLED"] = "false"

# Captured at conftest import, before any test imports app.main.
_BASELINE_ROOT_LEVEL = logging.getLogger().level


class _NoNetworkSMTP:
    """Stand-in for smtplib.SMTP/SMTP_SSL during tests: refuses to open a real connection."""

    def __init__(self, *args, **kwargs):
        raise RuntimeError("Real SMTP connections are blocked in tests")


@pytest.fixture(autouse=True)
def _block_real_email(monkeypatch):
    """... and, defence in depth, keep SMTP disabled and unreachable for every test.

    A test that needs email behaviour patches its own fake sender/SMTP after this runs.
    """
    try:
        from app.core.config import settings

        monkeypatch.setattr(settings, "smtp_enabled", False, raising=False)
    except Exception:  # noqa: BLE001 - settings import problems surface in the tests themselves
        pass
    monkeypatch.setattr(smtplib, "SMTP", _NoNetworkSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _NoNetworkSMTP)
    yield


@pytest.fixture(autouse=True)
def _restore_root_log_level():
    """Importing app.main runs configure_logging() (root level ERROR, force=True).

    Reset the root level around each test so tests that assert on WARNING/INFO records
    via caplog do not depend on whether an earlier module imported the app.
    """
    root = logging.getLogger()
    root.setLevel(_BASELINE_ROOT_LEVEL)
    yield
    root.setLevel(_BASELINE_ROOT_LEVEL)
