"""Validate real stored-candle metadata without fabricated trading data."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from app.services.live.verified_recovery import validate_recovery_state


def test_frozen_batch_utc_naive_dates_match_aware_cursor():
    previous = datetime(2026, 11, 17, 22, 5, tzinfo=timezone.utc)
    target = datetime(2026, 11, 17, 22, 25, tzinfo=timezone.utc)
    generated = pd.DataFrame({'Date': [previous.replace(tzinfo=None), target.replace(tzinfo=None)]})
    entry = SimpleNamespace(fingerprint='fp', candle_time=target, candle_count=2)
    validate_recovery_state(generated=generated, entry=entry, fingerprint='fp', opens=(target,), previous=previous)
    with pytest.raises(ValueError, match='RECOVERY_STATE_VALIDATION_FAILED'):
        validate_recovery_state(generated=generated, entry=entry, fingerprint='changed', opens=(target,), previous=previous)