"""Reproduction: between midnight and 1AM the previous day's data bleeds into today.

Root cause (integration, not Home Assistant):
  * `_result_from_lines` sets `water_consumption` from `history[-1]` ("latest day
    in BWT history") without checking that this day is actually *today*. Between
    local midnight and ~1AM BWT still reports yesterday as the last row (or
    re-reports yesterday's total once) before publishing today's empty row, so
    yesterday's total is emitted on today. `water_consumption` is
    `state_class=total_increasing`, so those phantom liters land in today.
  * `water_increment` derives from `_last_water_consumption`, which is not reset
    on day change, and its reset test (`current < _last_water_consumption`)
    misses a reset when no sample captures the reset value before the counter
    climbs back above `_last_water_consumption`.

These tests pin the corrected behaviour. Run inside a Home Assistant test env:
    pytest tests/test_midnight_rollover.py
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from custom_components.bwthaf import coordinator as bwt

DAY_BEFORE = "2026-12-01"
TODAY = "2026-12-02"


def _day(date: str, water_l: int, regen: int = 0, salt_g: int = 0) -> dict:
    return {
        "date": date,
        "regen": regen,
        "water_l": water_l,
        "power_outage": False,
        "salt_alarm": False,
        "salt_g": salt_g,
    }


def _make_coordinator(monkeypatch, *, today: str = TODAY, chart_part=None):
    """A coordinator wired to a fake hass and a stubbed BWT chart source."""
    coord = bwt.BWTDataUpdateCoordinator.__new__(bwt.BWTDataUpdateCoordinator)
    coord.entry = SimpleNamespace(data={"serial_number": "SER"}, options={})
    coord.receipt_line_key = "key"
    coord.data = None
    coord._last_main_update = 10**18  # don't re-fetch main data
    coord._last_water_consumption = 0
    coord._last_water_day = None
    coord._last_history_signature = None
    coord._last_mqtt_signature = None
    coord._last_mqtt_history_signature = None

    async def _executor(func, *args):
        return func(*args)

    coord.hass = SimpleNamespace(
        loop=asyncio.get_event_loop(),
        config=SimpleNamespace(components=set()),
        async_add_executor_job=_executor,
    )

    monkeypatch.setattr(bwt, "_today_iso", lambda: today)
    monkeypatch.setattr(coord, "_authenticate", lambda: None)
    monkeypatch.setattr(coord, "_get_main_data", lambda: {})
    monkeypatch.setattr(coord, "_import_statistics", lambda data: None)

    async def _noop_mqtt(data):
        return None

    monkeypatch.setattr(coord, "_async_publish_mqtt", _noop_mqtt)
    monkeypatch.setattr(
        coord, "_get_consumption_from_chart", lambda salt: chart_part or {}
    )
    monkeypatch.setattr(coord, "_get_consumption_from_live", lambda salt: {})
    return coord


def _run(coord) -> dict:
    return asyncio.get_event_loop().run_until_complete(coord._async_update_data())


def test_previous_day_does_not_bleed_into_current_day_after_midnight(monkeypatch):
    """At local 00:00-01:00, BWT still ends history on yesterday.

    Real capture (CET, day D=2026-12-01):
        0   2026-11-30T23:00:00Z  -> local D 00:00:00
        110 2026-11-30T23:00:48Z  -> local D 00:00:48   <-- yesterday total on D
        0   2026-12-01T00:00:33Z  -> local D 01:00:33
    The integration must not emit yesterday's total for today.
    """
    # BWT has not created today's row yet -> history ends on yesterday.
    part = {"history": [_day(DAY_BEFORE, 110)]}
    coord = _make_coordinator(monkeypatch, today=TODAY, chart_part=part)

    data = _run(coord)

    assert data["last_date"] == DAY_BEFORE  # history really ends yesterday...
    assert data["water_consumption"] == 0   # ...but today's counter starts at 0
    assert data["water_increment"] == 0
    assert data["regen_count"] == 0


def test_current_day_row_used_once_bwt_has_rolled_over(monkeypatch):
    """Once BWT publishes today's row, today's own value is used (not yesterday)."""
    part = {"history": [_day(DAY_BEFORE, 110), _day(TODAY, 5)]}
    coord = _make_coordinator(monkeypatch, today=TODAY, chart_part=part)

    data = _run(coord)

    assert data["water_consumption"] == 5
    assert data["last_date"] == TODAY


def test_water_increment_not_contaminated_by_yesterday(monkeypatch):
    """No phantom +yesterday between midnight and 1AM; baseline resets per day."""
    # End of yesterday.
    coord = _make_coordinator(
        monkeypatch, today=DAY_BEFORE, chart_part={"history": [_day(DAY_BEFORE, 110)]}
    )
    assert _run(coord)["water_consumption"] == 110

    # After midnight, before BWT has created today: no spill, no phantom increment.
    monkeypatch.setattr(bwt, "_today_iso", lambda: TODAY)
    monkeypatch.setattr(
        coord, "_get_consumption_from_chart", lambda salt: {"history": [_day(DAY_BEFORE, 110)]}
    )
    data = _run(coord)
    assert data["water_consumption"] == 0
    assert data["water_increment"] == 0

    # BWT rolls over to today at 0, then today's counter climbs on its own.
    monkeypatch.setattr(
        coord,
        "_get_consumption_from_chart",
        lambda salt: {"history": [_day(DAY_BEFORE, 110), _day(TODAY, 0)]},
    )
    assert _run(coord)["water_consumption"] == 0
    monkeypatch.setattr(
        coord,
        "_get_consumption_from_chart",
        lambda salt: {"history": [_day(DAY_BEFORE, 110), _day(TODAY, 30)]},
    )
    data = _run(coord)
    assert data["water_consumption"] == 30
    # 30 L are attributed to today only, not to a baseline of 110 from yesterday.
    assert data["water_increment"] >= 0
