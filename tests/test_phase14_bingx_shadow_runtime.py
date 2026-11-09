from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from apps.core.application.shadow_parity import (
    ALL_SHADOW_PARITY_DIMENSIONS,
    ShadowBehaviorEvidence,
    ShadowEvidenceState,
    ShadowParityDimension,
)
from scripts.bingx_vst_observer_runtime import ObserverSnapshot
from scripts.phase14_bingx_shadow_runtime import (
    _payload,
    run_shadow_cycle,
)


def _observer_snapshot() -> ObserverSnapshot:
    return ObserverSnapshot(
        environment="BINGX_VST",
        symbol="BTCUSDT",
        observed_at="2026-09-21T14:00:00+00:00",
        source_state="CURRENT",
        account_query="PASS",
        open_orders_query="PASS",
        positions_query="PASS",
        fills_query="PASS",
        balance_assets=("VST",),
        open_order_count=0,
        position_count=0,
        fill_count=0,
        writes_attempted=False,
        production_authority=False,
        strategy_execution_allowed=False,
    )


async def _observer_current() -> ObserverSnapshot:
    return _observer_snapshot()


async def _candidate_ok() -> dict[str, object]:
    return {
        "service": "nexus-v2-core",
        "mode": "SIMULATION_ONLY",
        "startup_reconciliation": "MATCHED",
        "strategy_execution_allowed": True,
        "portfolio_risk": "APPROVED",
        "execution_state": "COMPLETED",
        "order_status": "ACCEPTED",
        "post_execution_reconciliation": "MATCHED",
        "venue_writes": 1,
        "real_exchange_writes": 0,
        "production_authority": False,
        "status": "RUNNING",
        "shadow_evidence": {
            "signals_intents": {"intent": "same"},
            "risk_decisions": {"risk": "same"},
            "order_intent": {"order": "same"},
            "positions": {"positions": "same"},
            "fills_reconciliation": {"fills": "same"},
            "pnl_attribution": {"pnl": "same"},
            "execution_quality": {"quality": "same"},
            "failures_stale_states": {"failure": "same"},
        },
    }


async def _reference_ok() -> ShadowBehaviorEvidence:
    candidate = await _candidate_ok()
    raw = candidate["shadow_evidence"]
    assert isinstance(raw, dict)
    return ShadowBehaviorEvidence(
        source="LEGACY_REFERENCE",
        observed_at=datetime.now(UTC),
        state=ShadowEvidenceState.CURRENT,
        dimensions={
            dimension: raw[dimension.value]
            for dimension in ALL_SHADOW_PARITY_DIMENSIONS
        },
    )


def test_shadow_cycle_combines_real_readonly_and_simulated_candidate() -> None:
    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=_observer_current,
            candidate_runner=_candidate_ok,
            reference_runner=_reference_ok,
        )
    )

    assert snapshot.ready is True
    assert snapshot.environment == "BINGX_VST"
    assert snapshot.source_state == "CURRENT"

    assert snapshot.simulated_venue_writes == 1
    assert snapshot.real_exchange_writes == 0

    assert snapshot.production_authority is False
    assert snapshot.strategy_execution_allowed is False
    assert snapshot.writes_attempted is False

    # Foundation readiness must never claim full shadow parity closure.
    assert snapshot.shadow_gate_open is False
    assert snapshot.parity_state == "PASS"
    assert set(snapshot.parity_dimensions.values()) == {"PASS"}
    assert snapshot.parity_critical_mismatches == ()
    assert snapshot.error is None


def test_shadow_cycle_fails_closed_when_real_observation_is_unavailable() -> None:
    async def unavailable() -> ObserverSnapshot:
        return replace(
            _observer_snapshot(),
            source_state="UNAVAILABLE",
        )

    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=unavailable,
            candidate_runner=_candidate_ok,
            reference_runner=_reference_ok,
        )
    )

    assert snapshot.ready is False
    assert snapshot.shadow_gate_open is False
    assert (
        snapshot.error
        == "bingx_observation_not_current_or_not_read_only"
    )


def test_shadow_cycle_fails_closed_if_candidate_reports_real_exchange_write() -> None:
    async def unsafe_candidate() -> dict[str, object]:
        candidate = await _candidate_ok()
        candidate["real_exchange_writes"] = 1
        return candidate

    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=_observer_current,
            candidate_runner=unsafe_candidate,
            reference_runner=_reference_ok,
        )
    )

    assert snapshot.ready is False
    assert snapshot.real_exchange_writes == 1
    assert snapshot.shadow_gate_open is False
    assert (
        snapshot.error
        == "candidate_real_exchange_write_detected"
    )


def test_runtime_payload_never_exposes_live_authority() -> None:
    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=_observer_current,
            candidate_runner=_candidate_ok,
            reference_runner=_reference_ok,
        )
    )

    payload = _payload(snapshot)

    assert payload["runtime_mode"] == (
        "PHASE14_BINGX_VST_SHADOW_READ_ONLY"
    )
    assert payload["ready"] is True
    assert payload["production_authority"] is False
    assert payload["strategy_execution_allowed"] is False
    assert payload["writes_attempted"] is False
    assert payload["shadow_gate_open"] is False
    assert "protective_close_checks" not in payload


def test_shadow_cycle_fails_closed_on_reference_mismatch() -> None:
    async def mismatched_reference() -> ShadowBehaviorEvidence:
        reference = await _reference_ok()
        dimensions = dict(reference.dimensions)
        dimensions[ShadowParityDimension.ORDER_INTENT] = {"order": "different"}
        return ShadowBehaviorEvidence(
            source=reference.source,
            observed_at=reference.observed_at,
            state=reference.state,
            dimensions=dimensions,
        )

    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=_observer_current,
            candidate_runner=_candidate_ok,
            reference_runner=mismatched_reference,
        )
    )
    assert snapshot.ready is False
    assert snapshot.parity_state == "FAIL"
    assert snapshot.parity_critical_mismatches == ("order_intent",)
    assert snapshot.error == "shadow_parity_mismatch"


def test_shadow_cycle_missing_reference_is_not_comparable() -> None:
    async def unavailable_reference() -> ShadowBehaviorEvidence:
        return ShadowBehaviorEvidence(
            source="LEGACY_REFERENCE",
            observed_at=datetime.now(UTC),
            state=ShadowEvidenceState.UNAVAILABLE,
            dimensions={
                dimension: None
                for dimension in ALL_SHADOW_PARITY_DIMENSIONS
            },
            errors=("reference unavailable",),
        )

    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=_observer_current,
            candidate_runner=_candidate_ok,
            reference_runner=unavailable_reference,
        )
    )
    assert snapshot.ready is False
    assert snapshot.parity_state == "NOT_COMPARABLE"
    assert set(snapshot.parity_dimensions.values()) == {"NOT_COMPARABLE"}
    assert snapshot.error == "shadow_parity_not_comparable"


def _protective_close(*, booked="0.480", peer_state="CANCELLED", peer_quantity="0"):
    return {
        "case": {
            "id": "archived-protective-group", "symbol": "BTCUSDT", "close_reason": "TAKE_PROFIT",
            "exit_quantity": "10.0", "exit_price": "96",
        },
        "exit_fee": {"currency": "USDT", "booked": booked, "observed": "0.48"},
        "peer_order": {"state": peer_state, "filled_quantity": peer_quantity},
    }


async def _candidate_closed() -> dict[str, object]:
    candidate = await _candidate_ok()
    candidate.update(
        mode="PHASE14_PROTECTIVE_RECOVERY_ONLY", startup_reconciliation="RECOVERY_ONLY",
        strategy_execution_allowed=False, portfolio_risk="NOT_EVALUATED", execution_state="CLOSED",
        order_status="FILLED", venue_writes=0, protective_close=_protective_close(),
        shadow_evidence={"order_intent": {}, "pnl_attribution": {}, "positions": {},
                         "fills_reconciliation": {}},
    )
    return candidate


def _publish_closure_reference(tmp_path, monkeypatch, evidence, **overrides) -> None:
    path = tmp_path / "closure-reference.json"
    payload = {
        "source": "LEGACY_REFERENCE", "source_state": "CURRENT",
        "observed_at": datetime.now(UTC).isoformat(), "protective_close": evidence,
        **overrides,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("NEXUS_PHASE14_CLOSURE_REFERENCE_FILE", str(path))


@pytest.mark.parametrize(
    ("booked", "peer_state", "peer_quantity", "expected_fee", "expected_peer"),
    [
        ("0.48", "CANCELLED", "0", "PASS", "PASS"),
        ("0", "CANCELLED", "0", "FAIL", "PASS"),
        ("0.48", "ACCEPTED", "0", "PASS", "FAIL"),
        ("0.48", "CANCELLED", "1", "PASS", "FAIL"),
        (None, "CANCELLED", "0", "NOT_COMPARABLE", "PASS"),
        ("NaN", "CANCELLED", "0", "NOT_COMPARABLE", "PASS"),
        ("0.48", "UNKNOWN", None, "PASS", "NOT_COMPARABLE"),
    ],
)
def test_closure_checks_compare_fees_and_peer_independently(
    tmp_path, monkeypatch, booked, peer_state, peer_quantity, expected_fee, expected_peer,
) -> None:
    _publish_closure_reference(
        tmp_path, monkeypatch,
        _protective_close(booked=booked, peer_state=peer_state, peer_quantity=peer_quantity),
    )
    snapshot = asyncio.run(run_shadow_cycle(
        observer=_observer_current, candidate_runner=_candidate_closed, reference_runner=_reference_ok,
    ))
    report = _payload(snapshot)["protective_close_checks"]
    assert report["exit_fee"]["state"] == expected_fee
    assert report["peer_order"]["state"] == expected_peer
    assert snapshot.parity_state == "NOT_COMPARABLE"
    assert snapshot.parity_dimensions["risk_decisions"] == "NOT_COMPARABLE"
    assert snapshot.ready is snapshot.shadow_gate_open is snapshot.production_authority is False
    assert snapshot.real_exchange_writes == 0


@pytest.mark.parametrize("fault", ["case", "archived", "stale", "future", "missing", "age_limit"])
def test_closure_checks_reject_unrelated_or_noncurrent_reference(tmp_path, monkeypatch, fault) -> None:
    evidence = _protective_close()
    now = datetime.now(UTC)
    if fault == "case":
        evidence["case"]["exit_price"] = "102"
    overrides = {
        "archived": {"source_state": "ARCHIVED"},
        "stale": {"observed_at": (now - timedelta(days=1)).isoformat()},
        "future": {"observed_at": (now + timedelta(days=1)).isoformat()},
    }
    if fault == "missing":
        monkeypatch.delenv("NEXUS_PHASE14_CLOSURE_REFERENCE_FILE", raising=False)
    else:
        _publish_closure_reference(tmp_path, monkeypatch, evidence, **overrides.get(fault, {}))
    if fault == "age_limit":
        monkeypatch.setenv("NEXUS_PHASE14_REFERENCE_MAX_AGE_SECONDS", "nan")

    snapshot = asyncio.run(run_shadow_cycle(
        observer=_observer_current, candidate_runner=_candidate_closed, reference_runner=_reference_ok,
    ))
    checks = snapshot.protective_close_checks
    assert checks is not None
    assert checks.exit_fee.state == checks.peer_order.state == "NOT_COMPARABLE"
    assert snapshot.ready is snapshot.shadow_gate_open is False


def test_closure_checks_do_not_use_evidence_after_a_real_write() -> None:
    async def unsafe_candidate() -> dict[str, object]:
        candidate = await _candidate_closed()
        candidate["real_exchange_writes"] = 1
        return candidate

    async def no_reference_read() -> dict[str, object]:
        raise AssertionError("unsafe candidate must not reach the closure reference")

    snapshot = asyncio.run(run_shadow_cycle(
        observer=_observer_current, candidate_runner=unsafe_candidate, reference_runner=_reference_ok,
        closure_reference_runner=no_reference_read,
    ))
    checks = snapshot.protective_close_checks
    assert checks is not None
    assert checks.exit_fee.state == checks.peer_order.state == "NOT_COMPARABLE"
    assert snapshot.ready is snapshot.shadow_gate_open is False
    assert snapshot.error == "candidate_real_exchange_write_detected"


def test_matching_incorrect_fees_and_active_peers_still_fail(tmp_path, monkeypatch) -> None:
    facts = _protective_close(booked="0", peer_state="ACCEPTED")
    _publish_closure_reference(tmp_path, monkeypatch, facts)

    async def incorrect_candidate() -> dict[str, object]:
        candidate = await _candidate_closed()
        candidate["protective_close"] = facts
        return candidate

    snapshot = asyncio.run(run_shadow_cycle(
        observer=_observer_current, candidate_runner=incorrect_candidate, reference_runner=_reference_ok,
    ))
    checks = snapshot.protective_close_checks
    assert checks is not None
    assert checks.exit_fee.state == checks.peer_order.state == "FAIL"
    assert checks.exit_fee.reason == "candidate exit fee differs from fills"


def test_candidate_without_full_shadow_evidence_is_not_comparable() -> None:
    async def incomplete_candidate() -> dict[str, object]:
        candidate = await _candidate_ok()
        raw = candidate["shadow_evidence"]
        assert isinstance(raw, dict)
        raw.pop("pnl_attribution")
        return candidate

    snapshot = asyncio.run(
        run_shadow_cycle(
            observer=_observer_current,
            candidate_runner=incomplete_candidate,
            reference_runner=_reference_ok,
        )
    )

    assert snapshot.ready is False
    assert snapshot.parity_state == "NOT_COMPARABLE"
    assert snapshot.error == "shadow_parity_not_comparable"
