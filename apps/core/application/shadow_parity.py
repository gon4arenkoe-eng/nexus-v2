"""Deterministic Phase 14 shadow-parity evidence comparison.

This module compares behavior evidence only. It owns no venue writes, execution
permission, strategy activation or production authority.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import Mapping, TypeAlias

from apps.core.ports.venue import VenueOrderState

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]


class ShadowEvidenceState(StrEnum):
    CURRENT = "CURRENT"
    STALE = "STALE"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"


class ShadowParityState(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_COMPARABLE = "NOT_COMPARABLE"


class ShadowParityDimension(StrEnum):
    SIGNALS_INTENTS = "signals_intents"
    RISK_DECISIONS = "risk_decisions"
    ORDER_INTENT = "order_intent"
    POSITIONS = "positions"
    FILLS_RECONCILIATION = "fills_reconciliation"
    PNL_ATTRIBUTION = "pnl_attribution"
    EXECUTION_QUALITY = "execution_quality"
    FAILURES_STALE_STATES = "failures_stale_states"


ALL_SHADOW_PARITY_DIMENSIONS: tuple[ShadowParityDimension, ...] = tuple(
    ShadowParityDimension
)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("shadow evidence timestamp must be timezone-aware")
    return value.astimezone(UTC)


def _canonical_json(value: JsonValue) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _fingerprint(value: JsonValue) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _frozen_dimensions(
    dimensions: Mapping[ShadowParityDimension, JsonValue],
) -> Mapping[ShadowParityDimension, JsonValue]:
    missing = set(ALL_SHADOW_PARITY_DIMENSIONS) - set(dimensions)
    extra = set(dimensions) - set(ALL_SHADOW_PARITY_DIMENSIONS)
    if missing or extra:
        raise ValueError(
            "shadow evidence dimensions must be exact; "
            f"missing={sorted(item.value for item in missing)} "
            f"extra={sorted(str(item) for item in extra)}"
        )
    return MappingProxyType(dict(dimensions))


@dataclass(frozen=True, slots=True)
class ShadowBehaviorEvidence:
    source: str
    observed_at: datetime
    state: ShadowEvidenceState
    dimensions: Mapping[ShadowParityDimension, JsonValue]
    errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        source = self.source.strip()
        if not source:
            raise ValueError("shadow evidence source must be non-empty")
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "observed_at", _utc(self.observed_at))
        if not isinstance(self.state, ShadowEvidenceState):
            raise ValueError("state must be ShadowEvidenceState")
        object.__setattr__(self, "dimensions", _frozen_dimensions(self.dimensions))
        object.__setattr__(
            self,
            "errors",
            tuple(item.strip() for item in self.errors if item.strip()),
        )


@dataclass(frozen=True, slots=True)
class ShadowDimensionComparison:
    dimension: ShadowParityDimension
    state: ShadowParityState
    reference_fingerprint: str | None
    candidate_fingerprint: str | None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ShadowParityReport:
    state: ShadowParityState
    comparisons: tuple[ShadowDimensionComparison, ...]
    critical_mismatches: tuple[str, ...]
    reference_source: str
    candidate_source: str

    @property
    def dimension_states(self) -> Mapping[str, str]:
        return MappingProxyType(
            {item.dimension.value: item.state.value for item in self.comparisons}
        )


def compare_shadow_behavior(
    reference: ShadowBehaviorEvidence,
    candidate: ShadowBehaviorEvidence,
) -> ShadowParityReport:
    source_comparable = (
        reference.state is ShadowEvidenceState.CURRENT
        and candidate.state is ShadowEvidenceState.CURRENT
    )

    comparisons: list[ShadowDimensionComparison] = []
    for dimension in ALL_SHADOW_PARITY_DIMENSIONS:
        left = reference.dimensions[dimension]
        right = candidate.dimensions[dimension]

        if not source_comparable:
            comparisons.append(
                ShadowDimensionComparison(
                    dimension=dimension,
                    state=ShadowParityState.NOT_COMPARABLE,
                    reference_fingerprint=None,
                    candidate_fingerprint=None,
                    reason=(
                        "non-current evidence: "
                        f"reference={reference.state.value}, "
                        f"candidate={candidate.state.value}"
                    ),
                )
            )
            continue

        if left is None or right is None:
            comparisons.append(
                ShadowDimensionComparison(
                    dimension=dimension,
                    state=ShadowParityState.NOT_COMPARABLE,
                    reference_fingerprint=(None if left is None else _fingerprint(left)),
                    candidate_fingerprint=(None if right is None else _fingerprint(right)),
                    reason="dimension evidence unavailable",
                )
            )
            continue

        left_hash = _fingerprint(left)
        right_hash = _fingerprint(right)
        state = (
            ShadowParityState.PASS
            if left_hash == right_hash
            else ShadowParityState.FAIL
        )
        comparisons.append(
            ShadowDimensionComparison(
                dimension=dimension,
                state=state,
                reference_fingerprint=left_hash,
                candidate_fingerprint=right_hash,
                reason=None if state is ShadowParityState.PASS else "evidence mismatch",
            )
        )

    if any(item.state is ShadowParityState.FAIL for item in comparisons):
        overall = ShadowParityState.FAIL
    elif any(item.state is ShadowParityState.NOT_COMPARABLE for item in comparisons):
        overall = ShadowParityState.NOT_COMPARABLE
    else:
        overall = ShadowParityState.PASS

    critical = tuple(
        item.dimension.value
        for item in comparisons
        if item.state is ShadowParityState.FAIL
    )

    return ShadowParityReport(
        state=overall,
        comparisons=tuple(comparisons),
        critical_mismatches=critical,
        reference_source=reference.source,
        candidate_source=candidate.source,
    )


@dataclass(frozen=True, slots=True)
class ProtectiveCloseCheck:
    state: ShadowParityState
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ProtectiveCloseChecks:
    exit_fee: ProtectiveCloseCheck
    peer_order: ProtectiveCloseCheck


def _decimal_observation(raw: object) -> Decimal | None:
    if not isinstance(raw, str):
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _close_case(raw: object) -> tuple[str, str, str, Decimal, Decimal] | None:
    if not isinstance(raw, dict):
        return None
    case_id, symbol, reason = raw.get("id"), raw.get("symbol"), raw.get("close_reason")
    quantity = _decimal_observation(raw.get("exit_quantity"))
    price = _decimal_observation(raw.get("exit_price"))
    if (
        not isinstance(case_id, str) or not case_id.strip()
        or not isinstance(symbol, str) or not symbol.strip()
        or not isinstance(reason, str) or reason not in ("STOP_LOSS", "TAKE_PROFIT")
        or quantity is None or quantity <= 0
        or price is None or price <= 0
    ):
        return None
    return case_id, symbol, reason, quantity, price


def _exit_fee(raw: object) -> tuple[str, Decimal, Decimal] | None:
    if not isinstance(raw, dict):
        return None
    currency = raw.get("currency")
    booked = _decimal_observation(raw.get("booked"))
    observed = _decimal_observation(raw.get("observed"))
    if not isinstance(currency, str) or not currency.strip() or booked is None or observed is None:
        return None
    return currency, booked, observed


def _peer_order(raw: object) -> tuple[VenueOrderState, Decimal] | None:
    if not isinstance(raw, dict):
        return None
    status = raw.get("state")
    if not isinstance(status, str):
        return None
    try:
        state = VenueOrderState(status)
    except ValueError:
        return None
    quantity = _decimal_observation(raw.get("filled_quantity"))
    if state is VenueOrderState.UNKNOWN or quantity is None:
        return None
    return state, quantity


def _compare_exit_fee(reference: object, candidate: object) -> ProtectiveCloseCheck:
    left, right = _exit_fee(reference), _exit_fee(candidate)
    if left is None or right is None or left[0] != right[0]:
        return ProtectiveCloseCheck(ShadowParityState.NOT_COMPARABLE, "exit fee evidence unavailable")
    _, reference_booked, reference_observed = left
    _, candidate_booked, candidate_observed = right
    if candidate_booked != candidate_observed:
        return ProtectiveCloseCheck(ShadowParityState.FAIL, "candidate exit fee differs from fills")
    if reference_observed != candidate_observed:
        return ProtectiveCloseCheck(ShadowParityState.FAIL, "observed exit fees differ")
    if reference_booked != reference_observed:
        return ProtectiveCloseCheck(ShadowParityState.FAIL, "reference exit fee differs from fills")
    return ProtectiveCloseCheck(ShadowParityState.PASS)


def _compare_peer_order(reference: object, candidate: object) -> ProtectiveCloseCheck:
    left, right = _peer_order(reference), _peer_order(candidate)
    if left is None or right is None:
        return ProtectiveCloseCheck(ShadowParityState.NOT_COMPARABLE, "peer order evidence unavailable")
    terminal = (VenueOrderState.CANCELLED, Decimal("0"))
    if right != terminal:
        return ProtectiveCloseCheck(ShadowParityState.FAIL, "candidate peer requires cancellation and zero fills")
    if left != terminal:
        return ProtectiveCloseCheck(ShadowParityState.FAIL, "reference peer requires cancellation and zero fills")
    return ProtectiveCloseCheck(ShadowParityState.PASS)


def compare_protective_close(
    reference: object, candidate: object, *, symbol: str,
) -> ProtectiveCloseChecks:
    """Compare two closure facts independently of the eight-dimension gate."""
    if not isinstance(reference, dict) or not isinstance(candidate, dict):
        missing = ProtectiveCloseCheck(ShadowParityState.NOT_COMPARABLE, "closure evidence unavailable")
        return ProtectiveCloseChecks(missing, missing)
    case = _close_case(candidate.get("case"))
    if case is None or case[1] != symbol or _close_case(reference.get("case")) != case:
        mismatch = ProtectiveCloseCheck(ShadowParityState.NOT_COMPARABLE, "closure case mismatch")
        return ProtectiveCloseChecks(mismatch, mismatch)
    return ProtectiveCloseChecks(
        exit_fee=_compare_exit_fee(reference.get("exit_fee"), candidate.get("exit_fee")),
        peer_order=_compare_peer_order(reference.get("peer_order"), candidate.get("peer_order")),
    )
