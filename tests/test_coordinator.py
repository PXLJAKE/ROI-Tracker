"""Tests für den Coordinator mit simulierter Recorder-Statistik (ohne HA).

Ausführen:  python -m pytest tests/
"""

from __future__ import annotations

import asyncio
import os
import sys
import types
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))

import ha_stubs  # noqa: E402

coordinator_mod = ha_stubs.install()

UTC = timezone.utc
H = timedelta(hours=1)
# Startdatum 01.05. (lokal Berlin) = 30.04. 22:00 UTC
START_UTC = datetime(2026, 4, 30, 22, 0, tzinfo=UTC)
NOW = datetime(2026, 5, 3, 10, 20, tzinfo=UTC)

BASE_CFG = {
    "name": "PV",
    "investment": 1000,
    "start_date": "2026-05-01",
    "calc_mode": "house",
    "consumption_sensor": "sensor.house",
    "grid_import_sensor": "sensor.import",
    "export_sensor": "sensor.export",
    "production_sensor": None,
    "battery_charge_sensor": None,
    "battery_discharge_sensor": None,
    "price_sensor": "sensor.price",
    "price_fixed": None,
    "reward_fixed": 0.08,
}


class FakeRecorder:
    """Liefert Statistik wie ``history.async_get_statistics``."""

    def __init__(self) -> None:
        self.hourly: dict[str, dict[datetime, float]] = {}
        self.five: dict[str, dict[datetime, float]] = {}
        self.mean: dict[str, dict[datetime, float]] = {}
        self.points: dict[str, list] = {}

    def fill_hours(self, sensor: str, value: float, start: datetime, end: datetime) -> None:
        h = start
        while h < end:
            self.hourly.setdefault(sensor, {})[h] = value
            h += H

    def fill_mean(self, sensor: str, value: float, start: datetime, end: datetime) -> None:
        h = start
        while h < end:
            self.mean.setdefault(sensor, {})[h] = value
            h += H

    async def stats(self, hass, start, end, ids, period, stat_type):
        src = self.mean if stat_type == "mean" else (self.hourly if period == "hour" else self.five)
        out = {}
        for sid in ids:
            rows = {h: v for h, v in src.get(sid, {}).items() if start <= h < end}
            if rows:
                out[sid] = rows
        return out

    async def state_points(self, hass, entity_id, start, end):
        return list(self.points.get(entity_id, []))


def _setup(cfg=None, recorder=None, price_unit="EUR/kWh", price_state="0.30"):
    ha_stubs.Clock.now = NOW
    rec = recorder or FakeRecorder()
    coordinator_mod.async_get_statistics = rec.stats
    coordinator_mod.async_get_state_points = rec.state_points
    hass = ha_stubs.HomeAssistant()
    hass.states["sensor.price"] = ha_stubs.State(price_state, {"unit_of_measurement": price_unit})
    for s in ("sensor.house", "sensor.import", "sensor.export"):
        hass.states[s] = ha_stubs.State("0", {"state_class": "total_increasing"})
    entry = ha_stubs.ConfigEntry(dict(cfg or BASE_CFG))
    return hass, entry, rec


def _standard_recorder(until: datetime = datetime(2026, 5, 3, 10, 0, tzinfo=UTC)) -> FakeRecorder:
    rec = FakeRecorder()
    rec.fill_hours("sensor.house", 2.0, START_UTC, until)
    rec.fill_hours("sensor.import", 0.5, START_UTC, until)
    rec.fill_hours("sensor.export", 1.0, START_UTC, until)
    rec.fill_mean("sensor.price", 0.30, START_UTC, until)
    return rec


async def _run(hass, entry):
    c = coordinator_mod.RoiTrackerCoordinator(hass, entry)
    await c.async_load()
    await c.async_refresh()
    return c


def setup_function() -> None:
    ha_stubs.Store.DATA.clear()


# ── Tests ─────────────────────────────────────────────────────────────────────


def test_hourly_calculation_and_local_days() -> None:
    rec = _standard_recorder()
    # Laufende Stunde (noch nicht kompiliert): 3 × 0,2 kWh Hausverbrauch
    for m in (0, 5, 10):
        rec.five.setdefault("sensor.house", {})[datetime(2026, 5, 3, 10, m, tzinfo=UTC)] = 0.2
    hass, entry, _ = _setup(recorder=rec)
    c = asyncio.run(_run(hass, entry))
    d = c.data

    # 60 Stunden à (2 − 0,5) kWh × 0,30 € = 27,00 € + 3 × 0,2 kWh × 0,30 € live
    assert round(d["savings"], 2) == round(27.0 + 0.18, 2)
    # 60 Stunden à 1 kWh × 0,08 €
    assert d["revenue"] == 4.8
    assert d["total_return"] == round(27.18 + 4.8, 2)
    # Tage nach lokaler Zeit: 01.05. und 02.05. je 24 h, 03.05. 12 h (+ live)
    assert sorted(c.days) == ["2026-05-01", "2026-05-02", "2026-05-03"]
    assert round(c.days["2026-05-03"]["savings"], 4) == 5.4
    assert d["data_since"] == "2026-05-01"


def test_uncompiled_hours_are_picked_up_later_without_double_counting() -> None:
    rec = _standard_recorder(until=datetime(2026, 5, 3, 8, 0, tzinfo=UTC))
    hass, entry, _ = _setup(recorder=rec)
    c = asyncio.run(_run(hass, entry))
    assert round(c.data["savings"], 2) == round(58 * 0.45, 2)

    # Die Stunden 08:00 und 09:00 werden nachträglich kompiliert
    rec.fill_hours("sensor.house", 2.0, datetime(2026, 5, 3, 8, 0, tzinfo=UTC), datetime(2026, 5, 3, 10, 0, tzinfo=UTC))
    rec.fill_hours("sensor.import", 0.5, datetime(2026, 5, 3, 8, 0, tzinfo=UTC), datetime(2026, 5, 3, 10, 0, tzinfo=UTC))
    ha_stubs.Clock.now = NOW + timedelta(minutes=20)
    asyncio.run(c.async_refresh())
    assert round(c.data["savings"], 2) == 27.0
    asyncio.run(c.async_refresh())  # erneutes Update ändert nichts
    assert round(c.data["savings"], 2) == 27.0


def test_restart_keeps_values_and_config_change_recalculates() -> None:
    hass, entry, rec = _setup(recorder=_standard_recorder())
    first = asyncio.run(_run(hass, entry))
    assert first.data["total_return"] == 31.8

    # Neustart mit gleicher Konfiguration: gespeicherte Tage, keine Doppelzählung
    again = asyncio.run(_run(hass, entry))
    assert again.data["total_return"] == 31.8

    # Einspeisevergütung geändert → komplette Neuberechnung
    entry.options = {"reward_fixed": 0.10}
    changed = asyncio.run(_run(hass, entry))
    assert changed.data["revenue"] == 6.0
    assert changed.data["savings"] == 27.0

    # Investition ändert nur ROI, nicht die Tageswerte
    entry.options = {"reward_fixed": 0.10, "investment": 30}
    roi = asyncio.run(_run(hass, entry))
    assert roi.data["total_return"] == 33.0
    assert roi.data["breakeven_reached"] is True
    assert roi.data["remaining"] == 0.0
    assert roi.data["roi"] == 10.0


def test_price_sensor_without_statistics_uses_history_and_unit() -> None:
    rec = _standard_recorder()
    rec.mean.clear()
    # Preis-Sensor in ct/kWh, nur als Zustands-Historie vorhanden
    rec.points["sensor.price"] = [(START_UTC - H, 30.0)]
    hass, entry, _ = _setup(recorder=rec, price_unit="ct/kWh", price_state="30")
    c = asyncio.run(_run(hass, entry))
    assert c.data["savings"] == 27.0
    assert c.missing_price_hours == 0


def test_missing_price_falls_back_to_fixed_price() -> None:
    rec = _standard_recorder()
    rec.mean.clear()
    cfg = {**BASE_CFG, "price_fixed": 0.20}
    hass, entry, _ = _setup(cfg=cfg, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    assert c.data["savings"] == round(60 * 1.5 * 0.20, 2)
    assert c.missing_price_hours == 60


def test_pv_mode_with_battery_and_fixed_price() -> None:
    rec = FakeRecorder()
    end = datetime(2026, 5, 3, 10, 0, tzinfo=UTC)
    rec.fill_hours("sensor.pv", 3.0, START_UTC, end)
    rec.fill_hours("sensor.export", 1.0, START_UTC, end)
    rec.fill_hours("sensor.chg", 1.0, START_UTC, end)
    rec.fill_hours("sensor.dis", 0.5, START_UTC, end)
    cfg = {
        **BASE_CFG,
        "calc_mode": "pv",
        "production_sensor": "sensor.pv",
        "battery_charge_sensor": "sensor.chg",
        "battery_discharge_sensor": "sensor.dis",
        "price_sensor": None,
        "price_fixed": 0.30,
    }
    hass, entry, _ = _setup(cfg=cfg, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    # (3 − 1 + 0,5 − 1) = 1,5 kWh/h × 60 h × 0,30 €
    assert c.data["self_kwh"] == 90.0
    assert c.data["savings"] == 27.0


def test_start_date_before_available_data() -> None:
    cfg = {**BASE_CFG, "start_date": "2026-01-01"}
    hass, entry, _ = _setup(cfg=cfg, recorder=_standard_recorder())
    c = asyncio.run(_run(hass, entry))
    assert c.data["total_return"] == 31.8
    assert c.data["data_since"] == "2026-05-01"


def test_export_for_card() -> None:
    hass, entry, _ = _setup(recorder=_standard_recorder())
    c = asyncio.run(_run(hass, entry))
    out = c.export()
    assert out["currency"] == "EUR"
    assert [m["period"] for m in out["months"]] == ["2026-05"]
    assert out["months"][0]["total"] == 31.8
    assert [y["period"] for y in out["years"]] == ["2026"]
    assert [d["period"] for d in out["days"]] == ["2026-05-01", "2026-05-02", "2026-05-03"]
    assert out["days"][0]["avg_price"] == 0.3
    assert c.export("2026-04")["days"] == []


def test_pv_mode_adds_several_production_sensors() -> None:
    """Zwei PV-Strings (z. B. Ost/West) werden addiert."""
    rec = FakeRecorder()
    end = datetime(2026, 5, 3, 10, 0, tzinfo=UTC)
    rec.fill_hours("sensor.pv1", 2.0, START_UTC, end)
    rec.fill_hours("sensor.pv2", 1.0, START_UTC, end)
    rec.fill_hours("sensor.export", 1.0, START_UTC, end)
    rec.fill_hours("sensor.chg", 1.0, START_UTC, end)
    rec.fill_hours("sensor.dis", 0.5, START_UTC, end)
    cfg = {
        **BASE_CFG,
        "calc_mode": "pv",
        "production_sensor": ["sensor.pv1", "sensor.pv2"],
        "battery_charge_sensor": "sensor.chg",
        "battery_discharge_sensor": "sensor.dis",
        "price_sensor": None,
        "price_fixed": 0.30,
    }
    hass, entry, _ = _setup(cfg=cfg, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    # (2 + 1 − 1 + 0,5 − 1) = 1,5 kWh/h × 60 h × 0,30 €
    assert c.data["self_kwh"] == 90.0
    assert c.data["savings"] == 27.0
    assert c.data["revenue"] == 4.8


def test_hours_before_production_meter_existed_do_not_go_negative() -> None:
    """PV-Zähler erst später angelegt: Einspeisung davor zählt nur als Vergütung."""
    rec = FakeRecorder()
    end = datetime(2026, 5, 3, 10, 0, tzinfo=UTC)
    pv_start = START_UTC + 24 * H
    rec.fill_hours("sensor.pv", 3.0, pv_start, end)
    rec.fill_hours("sensor.export", 1.0, START_UTC, end)
    cfg = {
        **BASE_CFG,
        "calc_mode": "pv",
        "production_sensor": "sensor.pv",
        "price_sensor": None,
        "price_fixed": 0.30,
    }
    hass, entry, _ = _setup(cfg=cfg, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    # Nur 36 Stunden mit PV-Zeile: (3 − 1) kWh × 36 h
    assert c.data["self_kwh"] == 72.0
    assert c.data["savings"] == round(72 * 0.30, 2)
    # Einspeisung aller 60 Stunden wird vergütet
    assert c.data["export_kwh"] == 60.0
    assert c.days["2026-05-01"]["self_kwh"] == 0.0


# ── 0.6: Preisspeicher, Zählerwechsel, fehlende Einspeisung ───────────────────

END_UTC = datetime(2026, 5, 3, 10, 0, tzinfo=UTC)
STORE_KEY = "roi_tracker_v2_abc"
PV_CFG = {
    **BASE_CFG,
    "calc_mode": "pv",
    "consumption_sensor": None,
    "grid_import_sensor": None,
    "production_sensor": ["sensor.pv"],
    "price_sensor": None,
    "price_fixed": 0.30,
}


def test_history_reads_energy_in_kwh_and_leaves_price_units() -> None:
    """Ein Wh-Zähler mit 1000 Wh je Stunde ergibt 1,0 kWh."""
    calls = []

    def statistics_during_period(hass, start, end, ids, period, units, types):
        calls.append(units)
        factor = 0.001 if (units or {}).get("energy") == "kWh" else 1
        kind = next(iter(types))
        return {"sensor.wh": [{"start": START_UTC.timestamp(), kind: 1000.0 * factor}]}

    async def run(func, *args):
        return func(*args)

    recorder = types.ModuleType("homeassistant.components.recorder")
    recorder.get_instance = lambda hass: types.SimpleNamespace(async_add_executor_job=run)
    statistics = types.ModuleType("homeassistant.components.recorder.statistics")
    statistics.statistics_during_period = statistics_during_period
    modules = {
        "homeassistant.components": types.ModuleType("homeassistant.components"),
        "homeassistant.components.recorder": recorder,
        "homeassistant.components.recorder.statistics": statistics,
    }
    sys.modules.update(modules)
    try:
        read = sys.modules["rt.history"].async_get_statistics
        args = (None, START_UTC, END_UTC, {"sensor.wh"}, "hour")
        energy = asyncio.run(read(*args, "change"))
        price = asyncio.run(read(*args, "mean"))
    finally:
        for name in modules:
            sys.modules.pop(name)
    assert energy == {"sensor.wh": {START_UTC: 1.0}}
    assert price == {"sensor.wh": {START_UTC: 1000.0}}
    assert calls == [{"energy": "kWh"}, None]


def test_real_prices_survive_recalculation_and_change_of_price_sensor() -> None:
    rec = _standard_recorder()
    rec.mean.clear()
    rec.points["sensor.price"] = [(START_UTC - H, 0.40)]
    hass, entry, _ = _setup(cfg={**BASE_CFG, "price_fixed": 0.20}, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    assert c.data["savings"] == round(60 * 1.5 * 0.40, 2)

    # Der Recorder hat die Zustände gelöscht
    rec.points.clear()
    asyncio.run(c.async_recalculate())
    assert c.data["savings"] == 36.0
    assert c.missing_price_hours == 0

    # Wechsel auf einen anderen Sensor und auf reinen Festpreis
    hass.states["sensor.new"] = ha_stubs.State("0.10", {"unit_of_measurement": "EUR/kWh"})
    rec.fill_mean("sensor.new", 0.10, START_UTC, END_UTC)
    entry.options = {"price_sensor": "sensor.new"}
    assert asyncio.run(_run(hass, entry)).data["savings"] == 36.0
    entry.options = {"price_sensor": None, "price_fixed": 0.10}
    c = asyncio.run(_run(hass, entry))
    assert c.data["savings"] == 36.0

    # Ausdrücklich verworfen: Festpreis gilt überall
    asyncio.run(c.async_recalculate(reset_prices=True))
    assert c.data["savings"] == 9.0


def test_substitute_prices_are_not_remembered() -> None:
    """Ein korrigierter Festpreis wirkt weiterhin rückwirkend."""
    rec = _standard_recorder()
    rec.mean.clear()
    hass, entry, _ = _setup(cfg={**BASE_CFG, "price_fixed": 0.20}, recorder=rec)
    assert asyncio.run(_run(hass, entry)).data["savings"] == 18.0
    entry.options = {"price_fixed": 0.30}
    c = asyncio.run(_run(hass, entry))
    assert c.data["savings"] == 27.0
    assert c.missing_price_hours == 60


def test_price_with_unknown_unit_is_not_remembered() -> None:
    hass, entry, _ = _setup(recorder=_standard_recorder())
    del hass.states["sensor.price"]
    c = asyncio.run(_run(hass, entry))
    assert c.data["savings"] == 27.0
    assert ha_stubs.Store.DATA[STORE_KEY]["prices"] == {}


def test_upgrade_keeps_day_average_of_old_store_until_real_prices_exist() -> None:
    rec = _standard_recorder()
    rec.mean.clear()
    hass, entry, _ = _setup(cfg={**BASE_CFG, "price_fixed": 0.20}, recorder=rec)
    ha_stubs.Store.DATA[STORE_KEY] = {
        "config_hash": "0.5.1",
        "days": {"2026-05-01": {"self_kwh": 36.0, "savings": 18.0}},
    }
    # 01.05. aus dem Mittel (0,50 €), danach zuletzt bekannter Preis
    c = asyncio.run(_run(hass, entry))
    assert c.days["2026-05-01"]["savings"] == 18.0
    assert c.missing_price_hours == 60

    # Später nachgetragene Statistik hat Vorrang vor dem Mittel
    rec.fill_mean("sensor.price", 0.40, START_UTC, END_UTC)
    asyncio.run(c.async_recalculate())
    assert c.data["savings"] == 36.0
    assert c.missing_price_hours == 0


def test_upgrade_with_fixed_price_only_does_not_freeze_old_price() -> None:
    hass, entry, _ = _setup(
        cfg={**BASE_CFG, "price_sensor": None, "price_fixed": 0.30},
        recorder=_standard_recorder(),
    )
    ha_stubs.Store.DATA[STORE_KEY] = {
        "days": {"2026-05-01": {"self_kwh": 36.0, "savings": 18.0}}
    }
    assert asyncio.run(_run(hass, entry)).data["savings"] == 27.0


def test_export_meter_change_at_date() -> None:
    rec = FakeRecorder()
    rec.fill_hours("sensor.pv", 3.0, START_UTC, END_UTC)
    # Beide Zähler laufen durchgehend; je Seite darf nur einer zählen.
    rec.fill_hours("sensor.old", 1.0, START_UTC, END_UTC)
    rec.fill_hours("sensor.export", 2.0, START_UTC, END_UTC)
    rec.five["sensor.old"] = {END_UTC: 5.0}
    rec.five["sensor.export"] = {END_UTC: 0.5}
    rec.five["sensor.pv"] = {END_UTC: 0.75}
    cfg = {
        **PV_CFG,
        "export_sensor_previous": "sensor.old",
        "export_switch_date": "2026-05-02",
    }
    hass, entry, _ = _setup(cfg=cfg, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    # 01.05. (lokal): 24 h × 1 kWh alt; danach 36 h × 2 kWh neu; live 0,5 kWh
    assert c.days["2026-05-01"]["export_kwh"] == 24.0
    assert c.days["2026-05-02"]["export_kwh"] == 48.0
    assert c.data["export_kwh"] == 96.5
    assert c.data["self_kwh"] == 24 * 2 + 36 * 1 + 0.25
    assert c.missing_export_hours == 0


def test_pv_hours_without_export_row_are_reported_not_counted() -> None:
    rec = FakeRecorder()
    gap = START_UTC + 24 * H
    rec.fill_hours("sensor.pv", 3.0, START_UTC, gap + 10 * H)
    rec.fill_hours("sensor.pv", 0.0, gap + 10 * H, END_UTC)  # Nacht: keine Erzeugung
    rec.fill_hours("sensor.dis", 0.5, START_UTC, END_UTC)
    rec.fill_hours("sensor.chg", 0.0, START_UTC, END_UTC)
    rec.fill_hours("sensor.export", 1.0, START_UTC, gap)
    rec.five["sensor.pv"] = {END_UTC: 0.75}
    cfg = {
        **PV_CFG,
        "battery_charge_sensor": "sensor.chg",
        "battery_discharge_sensor": "sensor.dis",
    }
    hass, entry, _ = _setup(cfg=cfg, recorder=rec)
    c = asyncio.run(_run(hass, entry))
    # 24 h vollständig; 10 h mit Erzeugung ohne Einspeise-Zeile entfallen;
    # 26 h ohne Erzeugung zählen weiter (nur Batterie).
    assert c.data["self_kwh"] == 24 * 2.5 + 26 * 0.5
    assert c.missing_export_hours == 10
    assert c.export()["missing_export_hours"] == 10
    # Neustart: Zähler bleibt, wird nicht doppelt gezählt
    assert asyncio.run(_run(hass, entry)).missing_export_hours == 10
