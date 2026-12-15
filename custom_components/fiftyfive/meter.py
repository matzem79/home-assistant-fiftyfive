"""Absolute hardware meter readings from transaction logs."""

from __future__ import annotations

import logging
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)
_WARNED_DATES: set[str] = set()

_METER_READING = re.compile(r"\bMeter\s+(?:start|stop):\s*(\d+)\s*Wh\b", re.IGNORECASE)


def extract_meter_stop(rows: Any) -> int | None:
    """Return the highest absolute Wh reading, independent of log ordering."""
    if not isinstance(rows, list):
        return None
    readings = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        event = row.get("EVENT_DATA")
        if isinstance(event, str) and (match := _METER_READING.search(event)):
            readings.append(int(match[1]))
    return max(readings, default=None)


# Month abbreviations seen in the portal log, which follows the account
# language (e.g. "14-Dez-2026 17:00:05"). Parsed without the process locale.
_MONTHS = {
    **dict.fromkeys(("jan", "janv", "jän"), 1),
    **dict.fromkeys(("feb", "febr", "fév", "févr", "fev", "fevr"), 2),
    **dict.fromkeys(("mar", "mär", "mrz", "mrt", "mars"), 3),
    **dict.fromkeys(("apr", "avr", "avril"), 4),
    **dict.fromkeys(("may", "mai", "mei"), 5),
    **dict.fromkeys(("jun", "juin"), 6),
    **dict.fromkeys(("jul", "juil"), 7),
    **dict.fromkeys(("aug", "aoû", "aou", "août", "aout"), 8),
    **dict.fromkeys(("sep", "sept"), 9),
    **dict.fromkeys(("oct", "okt"), 10),
    **dict.fromkeys(("nov",), 11),
    **dict.fromkeys(("dec", "dez", "déc"), 12),
}
_LOG_DATE = re.compile(
    r"^\s*(\d{1,2})[-. ]([^\W\d_]+)\.?[-. ](\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$"
)


def parse_log_date(value: Any) -> str:
    """Return an ISO timestamp for a portal log date, or "" if unknown."""
    from datetime import datetime

    date = str(value or "").strip()
    if match := _LOG_DATE.match(date):
        name = match[2].lower()
        month = _MONTHS.get(name) or _MONTHS.get(name[:3])
        if month:
            try:
                return datetime(int(match[3]), month, int(match[1]), int(match[4]),
                                int(match[5]), int(match[6] or 0)).isoformat()
            except ValueError:
                return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(date, fmt).isoformat()
        except ValueError:
            continue
    return ""


def extract_meter_event(rows: Any) -> dict | None:
    """Identify the latest absolute meter event, including its transaction.

    A stop event also carries ``start_wh`` from the same transaction's start
    row when the log contains it, so the session energy of a finished
    transaction does not depend on an older locally remembered start.
    """
    if not isinstance(rows, list):
        return None
    events = []
    starts: dict[str, int] = {}
    pattern = re.compile(r"\bMeter\s+(start|stop):\s*(\d+)\s*Wh\b", re.I)
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("EVENT_DATA"), str):
            continue
        match = pattern.search(row["EVENT_DATA"])
        if not match:
            continue
        date = str(row.get("LOG_DATE") or "")
        timestamp = parse_log_date(date)
        if not timestamp and date not in _WARNED_DATES:
            _WARNED_DATES.add(date)
            _LOGGER.warning("Unrecognised 50five log date %r; meter anchor may be stale", date)
        tx = re.search(r"Transaction ID:\s*(\d+)", row["EVENT_DATA"], re.I)
        event = {"kind": match[1].lower(), "wh": int(match[2]), "time": date,
                 "transaction": tx[1] if tx else None, "order": timestamp}
        if event["kind"] == "start" and event["transaction"]:
            starts[event["transaction"]] = event["wh"]
        events.append((timestamp, event["wh"], event["kind"] == "stop", event))
    if not events:
        return None
    latest = max(events, key=lambda item: item[:3])[3]
    if latest["kind"] == "stop" and latest["transaction"] in starts:
        latest["start_wh"] = starts[latest["transaction"]]
    return latest


class MeterEstimate:
    """Combine an absolute start reading with cumulative session energy."""

    def __init__(self) -> None:
        self.event = None
        self.energy_kwh = 0.0
        self.value = None

    def update(self, event: dict | None, energy: Any) -> None:
        """Use official readings as anchors; never repeatedly add a session total."""
        from math import isfinite

        if event is not None and event != self.event:
            # Ignore older log windows. Official events may correct an estimate
            # downward, but an old reading must never replace a newer anchor.
            if self.event is not None:
                if event["wh"] < self.event["wh"]:
                    return
                if event.get("order") and self.event.get("order") and event["order"] < self.event["order"]:
                    return
            self.event = event
            self.energy_kwh = 0.0
            self.value = event["wh"] / 1000
        if self.event is None or self.event["kind"] != "start":
            return
        try:
            energy = float(energy)
        except (TypeError, ValueError):
            return
        if not isfinite(energy) or energy < 0:
            return
        # Reset/decreasing session totals may arrive before the new start log.
        # Wait for that anchor instead of counting a second transaction twice.
        self.energy_kwh = max(self.energy_kwh, energy)
        self.value = self.event["wh"] / 1000 + self.energy_kwh
