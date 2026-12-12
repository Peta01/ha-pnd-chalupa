"""Senzory spotřeby."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PndConfigEntry
from .coordinator import PndCoordinator
from .tariff import Breakdown
from .entity import PndEntity


@dataclass(frozen=True, kw_only=True)
class PndSensorDescription(SensorEntityDescription):
    value_fn: Callable[[PndCoordinator], Any]
    attrs_fn: Callable[[PndCoordinator], dict[str, Any]] | None = None


def _r(c: PndCoordinator, fn: Callable[[Breakdown], float], nd: int = 3) -> float | None:
    res = c.period.result
    return None if res is None else round(fn(res), nd)


def _period_attrs(c: PndCoordinator) -> dict[str, Any]:
    p = c.period
    return {
        "od": p.start.isoformat() if p.start else None,
        "do": p.end.isoformat() if p.end else None,
        "data_kompletni": p.complete,
        "data_do": c.data.last_end.isoformat() if c.data and c.data.last_end else None,
    }


def _price_attrs(c: PndCoordinator) -> dict[str, Any]:
    attrs = _period_attrs(c)
    res = c.period.result
    if res is not None:
        attrs.update({
            "kwh_vt": round(res.kwh_vt, 3),
            "kwh_nt": round(res.kwh_nt, 3),
            "energie_bez_dph": round(res.energy_czk, 2),
            "stale_platby_bez_dph": round(res.fixed_czk, 2),
            "celkem_bez_dph": round(res.total_excl_vat, 2),
            "dph": res.vat,
            "dni": round(res.days, 3),
            "chybi_cenik": res.missing_prices,
        })
    if c.period.error:
        attrs["chyba"] = c.period.error
    return attrs


def _price(c: PndCoordinator) -> float | None:
    res = c.period.result
    if res is None or res.missing_prices:
        return None  # neúplný ceník -> raději nic než špatná cena
    return round(res.total, 2)


# Pozn.: bez state_class – součty za uzavřená období, ne rostoucí čítač.
# Pro Energy dashboard slouží externí statistika pnd_chalupa:odber_<ELM>.
SENSORS = (
    PndSensorDescription(
        key="period_kwh",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda c: _r(c, lambda r: r.kwh),
        attrs_fn=_period_attrs,
    ),
    PndSensorDescription(
        key="period_kwh_vt",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda c: _r(c, lambda r: r.kwh_vt),
    ),
    PndSensorDescription(
        key="period_kwh_nt",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda c: _r(c, lambda r: r.kwh_nt),
    ),
    PndSensorDescription(
        key="period_price",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="CZK",
        suggested_display_precision=2,
        value_fn=_price,
        attrs_fn=_price_attrs,
    ),
    PndSensorDescription(
        key="last_day_kwh",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda c: c.data.last_day_kwh if c.data else None,
        attrs_fn=lambda c: {"den": c.data.last_day.isoformat()
                            if c.data and c.data.last_day else None},
    ),
    PndSensorDescription(
        key="month_kwh",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value_fn=lambda c: c.data.month_kwh if c.data else None,
    ),
    PndSensorDescription(
        key="last_data",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.data.last_end if c.data else None,
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: PndConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    c = entry.runtime_data
    async_add_entities(PndSensor(c, d) for d in SENSORS)


class PndSensor(PndEntity, SensorEntity):
    entity_description: PndSensorDescription

    def __init__(self, coordinator: PndCoordinator, description: PndSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        # výpočet za období jde i z uložených dat, když PND zrovna nejde
        if self.entity_description.key.startswith("period_"):
            return True
        return super().available

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.coordinator) if fn else None
