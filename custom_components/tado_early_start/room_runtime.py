"""Pure, fail-closed room decision logic for Early Start contract v1."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

@dataclass(frozen=True)
class RoomSnapshot:
    now: datetime
    ready_at: datetime
    target_c: float
    indoor_c: float | None
    scheduled_target_c: float | None
    effective_presence: str | None
    zone_mode: str | None
    permission: bool | None
    contract_version: int | None
    zone_unique: bool = True
    paused: bool = False
    dry_run: bool = False
    overlay: bool = False
    pending_external: bool = False
    evidence_valid: bool = True
    provider_supported: bool = True

@dataclass(frozen=True)
class Decision:
    eligible: bool
    code: str
    start_at: datetime | None = None
    timer_minutes: int = 0


def evaluate_room(s: RoomSnapshot, lead_minutes: float, max_lead_minutes: int = 15) -> Decision:
    """Evaluate an immutable snapshot. This function performs no HA I/O."""
    now = _utc(s.now)
    ready = _utc(s.ready_at)
    if s.paused: return Decision(False, "F1_PAUSED")
    if s.dry_run: return Decision(False, "F1_DRY_RUN")
    if not s.zone_unique: return Decision(False, "F1_DUPLICATE_ZONE")
    if not s.provider_supported or s.contract_version != 1: return Decision(False, "F1_NO_CONTRACT")
    if s.effective_presence != "HOME" or s.permission is not True: return Decision(False, "F2_NOT_AUTHORIZED")
    if s.overlay or s.pending_external or s.zone_mode != "SCHEDULE": return Decision(False, "F3_ZONE_HELD")
    if not s.evidence_valid or not _finite_range(s.indoor_c, -10, 50) or not _finite_range(s.target_c, 5, 35):
        return Decision(False, "F4_INVALID_EVIDENCE")
    if ready <= now: return Decision(False, "F5_EXPIRED")
    if s.indoor_c >= s.target_c - 0.05 or (s.scheduled_target_c is not None and s.scheduled_target_c >= s.target_c - 0.05):
        return Decision(False, "F6_ALREADY_SATISFIED")
    bounded = max(0, min(int(lead_minutes), max_lead_minutes, 15))
    start = max(now, ready - timedelta(minutes=bounded))
    remaining = int((ready - start).total_seconds() // 60)
    if remaining < 1: return Decision(False, "F5_TOO_LATE")
    return Decision(True, "F8_START", start, remaining)

def _utc(value: datetime) -> datetime:
    if value.tzinfo is None: raise ValueError("timezone-aware datetime required")
    return value.astimezone(timezone.utc)

def _finite_range(value: Any, low: float, high: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and low <= value <= high
