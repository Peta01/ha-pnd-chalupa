"""Společný základ entit."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PndCoordinator


class PndEntity(CoordinatorEntity[PndCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: PndCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.elm}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.elm)},
            name=coordinator.config_entry.title,
            manufacturer="ČEZ Distribuce",
            model=f"PND – elektroměr {coordinator.elm}",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://pnd.cezdistribuce.cz/",
        )
