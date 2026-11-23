"""Regression tests for the 2026-11-23 live daily realized-loss stop."""

from datetime import datetime, timezone

import pandas as pd

from config import CONFIG
from src.daily_loss_stop import DailyLossStop
from src.order_manager import OrderManager
from src.signal_detector import Signal


class FakeTransactionService:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def fetch_transaction_history(self, **kwargs):
        self.calls += 1
        if kwargs.get("page_number", 1) > 1:
            return pd.DataFrame([])
        return pd.DataFrame(self.rows)


class FakeIG:
    def __init__(self, rows):
        self.ig_service = FakeTransactionService(rows)


def row(ref, close_utc, pnl, instrument="Wall Street Cash (£1)"):
    return {
        "date": close_utc[:10],
        "dateUtc": close_utc,
        "instrumentName": instrument,
        "profitAndLoss": f"£{pnl}",
        "transactionType": "DEAL",
        "reference": ref,
    }


def make_stop(tmp_path, rows, cap=-50.0):
    return DailyLossStop(
        cap_pts=cap,
        timezone_name="America/New_York",
        state_file=tmp_path / "daily_stop_state.json",
        ig_client=FakeIG(rows),
        min_refresh_seconds=0,
    )


def test_daily_stop_triggers_on_new_york_day_realized_pnl(tmp_path):
    stop = make_stop(tmp_path, [
        row("A", "2026-11-23T14:00:00", -30.0),
        row("B", "2026-11-23T15:00:00", -25.0),
        # Different New York day (2026-11-22 local), must not count.
        row("OLD", "2026-11-23T04:30:00", -100.0),
    ])
    stop._current_day = lambda now=None: "2026-11-23"

    status = stop.refresh(force=True)

    assert status.day == "2026-11-23"
    assert status.realized_pnl == -55.0
    assert status.triggered is True

    persisted = make_stop(tmp_path, [], cap=-50.0)
    persisted._current_day = lambda now=None: "2026-11-23"
    assert persisted.status().triggered is True
    assert persisted.status().realized_pnl == -55.0


def test_daily_stop_stays_active_below_cap_and_ignores_non_deals(tmp_path):
    rows = [
        row("A", "2026-11-23T14:00:00", -49.9),
        {**row("WITH1", "2026-11-23T15:00:00", -100.0), "transactionType": "WITH"},
    ]
    stop = make_stop(tmp_path, rows, cap=-50.0)
    stop._current_day = lambda now=None: "2026-11-23"

    status = stop.refresh(force=True)

    assert status.realized_pnl == -49.9
    assert status.triggered is False


def test_daily_stop_resets_on_new_new_york_day(tmp_path):
    stop = make_stop(tmp_path, [], cap=-50.0)
    stop._state.update({
        "day": "2026-11-22",
        "realized_pnl": -100.0,
        "triggered": True,
        "references": ["OLD"],
    })
    stop._current_day = lambda now=None: "2026-11-23"

    status = stop.status()

    assert status.day == "2026-11-23"
    assert status.realized_pnl == 0.0
    assert status.triggered is False


class TriggeredDailyStop:
    def __init__(self):
        self.calls = 0

    def is_blocked(self, refresh=True):
        self.calls += 1
        return make_status()


def make_status():
    from src.daily_loss_stop import DailyStopStatus
    return DailyStopStatus(
        enabled=True,
        day="2026-11-23",
        realized_pnl=-55.0,
        cap_pts=-50.0,
        triggered=True,
    )


class NoOrderClient:
    def fetch_current_price(self, epic):
        raise AssertionError("daily stop must return before any market/order call")


def make_signal():
    return Signal(
        signal_id="sig_daily_stop",
        timestamp_utc=datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc),
        direction="SHORT",
        bar_open=101.0,
        bar_high=101.5,
        bar_low=99.5,
        bar_close=100.0,
        kc_mid=105.0,
        kc_atr=10.0,
        kc_upper=130.0,
        kc_lower=70.0,
        entry_price=100.0,
        stop_loss=110.0,
        experiment_name="test",
        config_id="testcfg",
    )


class FakeKC:
    upper = 130.0
    lower = 70.0
    mid = 105.0


def test_order_manager_blocks_before_rr_or_broker_calls(tmp_path):
    manager = object.__new__(OrderManager)
    manager.experiment_dir = tmp_path
    manager.processed_file = tmp_path / "processed_signals.json"
    manager.processed_signal_ids = set()
    manager.daily_stop = TriggeredDailyStop()
    manager.ig_client = NoOrderClient()
    manager._pending = []
    manager._positions = []

    result = manager.place(make_signal(), FakeKC())

    assert result["status"] == "BLOCKED_DAILY_STOP"
    assert result["daily_stop_day"] == "2026-11-23"
    assert result["daily_stop_realized_pnl"] == -55.0
    assert result["daily_stop_cap_pts"] == -50.0
    assert manager.daily_stop.calls == 1
    assert "sig_daily_stop" not in manager.processed_signal_ids


def test_daily_stop_is_operational_and_does_not_change_config_id():
    original_id = CONFIG.config_id
    original_name = CONFIG.experiment_name
    saved = CONFIG.daily_stop_pts
    try:
        CONFIG.daily_stop_pts = -70.0
        assert CONFIG._generate_config_id() == original_id
        assert CONFIG._generate_experiment_name() == original_name
    finally:
        CONFIG.daily_stop_pts = saved
