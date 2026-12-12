"""Volba období (od/do), za které se počítá spotřeba a cena."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import PndConfigEntry
from .entity import PndEntity


async def async_setup_entry(hass: HomeAssistant, entry: PndConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    c = entry.runtime_data
    async_add_entities([PeriodBound(c, "period_start"), PeriodBound(c, "period_end")])


class PeriodBound(PndEntity, DateTimeEntity, RestoreEntity):
    @property
    def _is_start(self) -> bool:
        return self._attr_translation_key == "period_start"

    @property
    def native_value(self) -> datetime | None:
        p = self.coordinator.period
        return p.start if self._is_start else p.end

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state in ("unknown", "unavailable"):
            return
        value = dt_util.parse_datetime(last.state)
        if value is not None:
            await self.async_set_value(value)

    async def async_set_value(self, value: datetime) -> None:
        if self._is_start:
            await self.coordinator.async_set_period(start=value)
        else:
            await self.coordinator.async_set_period(end=value)
