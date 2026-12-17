"""Exact-source capability registry; not a strategy parity bypass."""
from __future__ import annotations

from typing import Callable

# adapter_id -> exact-source check. Only explicitly reviewed adapters may cold-reseed
# after an observed broker gap. None is registered: native strategies accept
# broker-verified session gaps themselves.
GAP_RESEED_SOURCE_CHECKS: dict[str, Callable[[str], bool]] = {}


def approved_for_gap_reseed(*, selection, source_code: str, mode: str,
                            suppressed: bool, enabled: bool) -> bool:
    if str(mode).upper() not in {'DEMO', 'LIVE'} or not suppressed or not enabled or selection is None:
        return False
    if selection.strategy_class is None:
        return False
    check = GAP_RESEED_SOURCE_CHECKS.get(str(selection.adapter_id))
    return bool(check is not None and check(source_code))
