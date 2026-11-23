"""
Daily realized-loss stop for live runners.

Semantics (agreed 2026-11-23):
- One independent cap per runner/account.
- Cap is in index points / GBP at size £1/pt (current CONFIG.size is 1.0).
- Day boundary is America/New_York (handles EST/EDT).
- Realized P&L is summed from closed DEAL transactions whose close time falls
  in the current New York day.
- Once realized P&L <= daily_stop_pts (a negative number), no NEW signal is
  placed for the rest of that New York day. Open positions still finish.

The stop state is persisted under the experiment directory so runner restarts
keep the latch. The authoritative P&L is refreshed from IG transaction history
on startup and when a new signal is considered / a tracked position disappears.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyStopStatus:
    enabled: bool
    day: str
    realized_pnl: float
    cap_pts: float
    triggered: bool
    refreshed_at: Optional[str] = None
    error: Optional[str] = None

    def as_execution_fields(self) -> Dict[str, Any]:
        return {
            "daily_stop_day": self.day,
            "daily_stop_realized_pnl": round(self.realized_pnl, 2),
            "daily_stop_cap_pts": self.cap_pts,
        }


class DailyLossStop:
    """Broker-transaction-backed daily loss latch."""

    def __init__(
        self,
        *,
        cap_pts: float,
        timezone_name: str,
        state_file: Path,
        ig_client: Any,
        min_refresh_seconds: float = 30.0,
    ):
        if cap_pts >= 0:
            raise ValueError("daily loss cap must be a negative point value")
        self.cap_pts = float(cap_pts)
        self.tz = ZoneInfo(timezone_name)
        self.timezone_name = timezone_name
        self.state_file = Path(state_file)
        self.ig_client = ig_client
        self.min_refresh_seconds = float(min_refresh_seconds)
        self._last_refresh_monotonic = 0.0
        self._state: Dict[str, Any] = self._load_state()

    # ---------------- persistence ----------------

    def _default_state(self) -> Dict[str, Any]:
        return {
            "day": self._current_day(),
            "realized_pnl": 0.0,
            "references": [],
            "triggered": False,
            "triggered_at": None,
            "updated_at": None,
            "timezone": self.timezone_name,
            "cap_pts": self.cap_pts,
        }

    def _load_state(self) -> Dict[str, Any]:
        if self.state_file.exists():
            try:
                state = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(state, dict):
                    merged = self._default_state()
                    merged.update(state)
                    return merged
            except Exception as e:
                logger.warning(f"[DAILY-STOP] Could not load state {self.state_file}: {e}")
        return self._default_state()

    def _save_state(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except Exception as e:
            logger.error(f"[DAILY-STOP] Could not save state {self.state_file}: {e}")

    # ---------------- date / transaction parsing ----------------

    def _current_day(self, now: Optional[datetime] = None) -> str:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(self.tz).date().isoformat()

    @staticmethod
    def _parse_dt(value: Any) -> Optional[datetime]:
        if value in (None, "", "nan"):
            return None
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _parse_pnl(value: Any) -> float:
        # IG returns strings like "£-21.90"; keep only the numeric part.
        match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value).replace(",", ""))
        return float(match.group(0)) if match else 0.0

    @staticmethod
    def _records(frame_or_records: Any) -> List[Dict[str, Any]]:
        if frame_or_records is None:
            return []
        if isinstance(frame_or_records, list):
            return [r for r in frame_or_records if isinstance(r, dict)]
        if isinstance(frame_or_records, dict):
            # trading_ig normally gives a DataFrame, but tolerate a dict of records.
            if isinstance(frame_or_records.get("transactions"), list):
                return [r for r in frame_or_records["transactions"] if isinstance(r, dict)]
            return [frame_or_records]
        if hasattr(frame_or_records, "to_dict"):
            try:
                return [r for r in frame_or_records.to_dict("records") if isinstance(r, dict)]
            except TypeError:
                raw = frame_or_records.to_dict()
                if isinstance(raw, dict):
                    # Column-oriented fallback
                    keys = list(raw.keys())
                    lengths = [len(v) for v in raw.values() if hasattr(v, "__len__")]
                    if keys and lengths:
                        return [
                            {k: raw[k].get(i) for k in keys}
                            for i in range(min(lengths))
                        ]
        return []

    def _fetch_recent_transactions(self) -> List[Dict[str, Any]]:
        """Fetch recent transaction history and return record dicts.

        A broad UTC-date window is used; rows are then filtered precisely by
        their close timestamp converted to America/New_York.
        """
        service = getattr(self.ig_client, "ig_service", self.ig_client)
        now = datetime.now(timezone.utc)
        from_date = (now - timedelta(days=3)).date().isoformat()
        to_date = (now + timedelta(days=1)).date().isoformat()

        records: List[Dict[str, Any]] = []
        # 5 pages x 50 is far above a normal KC day; stop early on short pages.
        for page in range(1, 6):
            frame = service.fetch_transaction_history(
                trans_type="ALL",
                from_date=from_date,
                to_date=to_date,
                page_size=50,
                page_number=page,
            )
            page_records = self._records(frame)
            if not page_records:
                break
            records.extend(page_records)
            if len(page_records) < 50:
                break
        return records

    def _daily_realized(self, records: Iterable[Dict[str, Any]], day: str) -> Dict[str, Any]:
        deals = []
        for rec in records:
            if str(rec.get("transactionType", "")).upper() != "DEAL":
                continue
            close_ts = self._parse_dt(rec.get("dateUtc") or rec.get("date"))
            if close_ts is None:
                continue
            if close_ts.astimezone(self.tz).date().isoformat() != day:
                continue
            # These accounts are dedicated to the Dow KC runners; keep the
            # instrument guard anyway in case a manual/demo deal appears.
            instrument = str(rec.get("instrumentName") or "")
            if instrument and "wall street" not in instrument.lower():
                continue
            deals.append({
                "reference": str(rec.get("reference") or ""),
                "close_ts": close_ts,
                "pnl": self._parse_pnl(rec.get("profitAndLoss", 0)),
            })
        deals.sort(key=lambda d: d["close_ts"])
        return {
            "realized_pnl": round(sum(d["pnl"] for d in deals), 2),
            "references": [d["reference"] for d in deals if d["reference"]],
        }

    # ---------------- public API ----------------

    def refresh(self, *, force: bool = False) -> DailyStopStatus:
        """Refresh realized P&L from broker history, throttled unless forced."""
        now_mono = time.monotonic()
        if not force and now_mono - self._last_refresh_monotonic < self.min_refresh_seconds:
            return self.status()

        current_day = self._current_day()
        if self._state.get("day") != current_day:
            logger.info(
                f"[DAILY-STOP] New {self.timezone_name} day: "
                f"{self._state.get('day')} -> {current_day}; resetting latch"
            )
            self._state = self._default_state()

        try:
            daily = self._daily_realized(self._fetch_recent_transactions(), current_day)
            realized = float(daily["realized_pnl"])
            self._state.update({
                "day": current_day,
                "realized_pnl": realized,
                "references": daily["references"],
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "last_error": None,
            })
            if realized <= self.cap_pts and not self._state.get("triggered"):
                self._state["triggered"] = True
                self._state["triggered_at"] = datetime.now(timezone.utc).isoformat()
                logger.warning(
                    f"[DAILY-STOP] TRIGGERED for {current_day}: realized {realized:+.2f} "
                    f"<= {self.cap_pts:+.2f}; blocking new signals until the next "
                    f"{self.timezone_name} day"
                )
            self._save_state()
        except Exception as e:
            self._state["last_error"] = str(e)
            logger.error(f"[DAILY-STOP] Refresh failed; keeping last known state: {e}")
        finally:
            self._last_refresh_monotonic = now_mono
        return self.status()

    def status(self) -> DailyStopStatus:
        current_day = self._current_day()
        if self._state.get("day") != current_day:
            self._state = self._default_state()
        return DailyStopStatus(
            enabled=True,
            day=str(self._state.get("day")),
            realized_pnl=float(self._state.get("realized_pnl") or 0.0),
            cap_pts=self.cap_pts,
            triggered=bool(self._state.get("triggered")),
            refreshed_at=self._state.get("updated_at"),
            error=self._state.get("last_error"),
        )

    def is_blocked(self, *, refresh: bool = True) -> DailyStopStatus:
        if refresh:
            return self.refresh(force=False)
        return self.status()

    def note_possible_close(self) -> None:
        """Call when a tracked position disappears or a close order succeeds."""
        self.refresh(force=True)
