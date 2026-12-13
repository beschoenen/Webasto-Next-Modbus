"""Shared entity helpers for the Webasto Next Modbus integration."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Final

from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    MANUFACTURER,
    MODEL,
    RegisterDefinition,
)
from .coordinator import WebastoDataCoordinator
from .hub import ModbusBridge, WebastoModbusError
from .rest_client import RestClient, RestClientError, RestData
from .rest_coordinator import WebastoRestCoordinator

# How long an optimistic value is shown when the wallbox does not report it
# back. A write can be accepted but not applied (an undocumented register, a
# REST setting the firmware ignores); the entity must then show the real state
# again instead of the requested one forever.
PENDING_STATE_TIMEOUT: Final = 90.0


def pending_started() -> float:
    """Return the timestamp to store when an optimistic value is set."""

    return time.monotonic()


def pending_expired(since: float) -> bool:
    """Return True when an optimistic value set at ``since`` is too old."""

    return time.monotonic() - since > PENDING_STATE_TIMEOUT


def build_device_info(
    unique_prefix: str,
    device_name: str,
    model_name: str,
    host: str,
) -> DeviceInfo:
    """Build the DeviceInfo shared by all entities of a wallbox.

    Firmware/hardware versions and MAC addresses come from the REST API and
    are pushed to the device registry by the REST coordinator once known.
    """
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return DeviceInfo(
        identifiers={(DOMAIN, unique_prefix)},
        manufacturer=MANUFACTURER,
        model=model_name or MODEL,
        name=device_name,
        configuration_url=f"https://{url_host}",
    )


class WebastoRegisterEntity(CoordinatorEntity[WebastoDataCoordinator]):
    """Base entity bound to a Modbus register definition."""

    def __init__(
        self,
        coordinator: WebastoDataCoordinator,
        bridge: ModbusBridge,
        host: str,
        register: RegisterDefinition,
        device_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._bridge = bridge
        self._register = register
        self._unique_prefix = coordinator.device_slug
        self._device_name = device_name

        self._attr_has_entity_name = True
        self._attr_translation_key = register.translation_key or register.key
        self._attr_unique_id = f"{self._unique_prefix}-{register.key}"
        self._attr_device_info = build_device_info(
            self._unique_prefix, self._device_name, coordinator.device_model_name, host
        )

        if register.entity_category:
            with suppress(ValueError):
                self._attr_entity_category = EntityCategory(register.entity_category)
        self._attr_entity_registry_enabled_default = register.entity_registry_enabled_default

    @property
    def register(self) -> RegisterDefinition:
        """Expose the wrapped register definition."""

        return self._register

    async def _async_write_register(self, value: int) -> None:
        """Write a value to the backing Modbus register."""

        try:
            await self._bridge.async_write_register(self._register, value)
        except WebastoModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    def get_coordinator_value(self) -> Any:
        """Helper returning the latest coordinator value for this register."""

        return self.coordinator.data.get(self._register.key)


class WebastoRestEntity(CoordinatorEntity[WebastoRestCoordinator]):
    """Base entity for data from the optional REST API."""

    def __init__(
        self,
        coordinator: WebastoRestCoordinator,
        host: str,
        entity_key: str,
        device_name: str,
        model_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._entity_key = entity_key
        self._unique_prefix = coordinator.device_slug
        self._device_name = device_name

        self._attr_has_entity_name = True
        self._attr_translation_key = entity_key
        self._attr_unique_id = f"{self._unique_prefix}-rest-{entity_key}"
        self._attr_device_info = build_device_info(
            self._unique_prefix, self._device_name, model_name, host
        )

    @property
    def rest_data(self) -> RestData | None:
        """Return the latest REST data, if any was fetched yet."""
        return self.coordinator.data

    @property
    def rest_client(self) -> RestClient:
        """Return the REST client used for writes."""
        return self.coordinator.client

    @property
    def available(self) -> bool:
        """Available while the last REST poll succeeded and data exists."""
        return super().available and self.coordinator.data is not None


class WebastoUniteSettingEntity(WebastoRestEntity):
    """Base for a Unite setting that Home Assistant can change over REST.

    Subclasses show a value with ``_show`` and call ``_async_write`` with the
    Home Assistant value and the value in the wallbox's own representation.
    The requested value is shown until the wallbox reports it, or until
    ``PENDING_STATE_TIMEOUT`` passes when the wallbox does not apply it.
    """

    _attr_entity_category: EntityCategory | None = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: WebastoRestCoordinator,
        host: str,
        key: str,
        field_key: str,
        value_fn: Callable[[RestData], Any],
        device_name: str,
        model_name: str,
        *,
        enabled_default: bool = True,
    ) -> None:
        super().__init__(coordinator, host, key, device_name, model_name)
        self._field_key = field_key
        self._value_fn = value_fn
        self._attr_entity_registry_enabled_default = enabled_default
        self._pending: Any = None
        self._pending_since = 0.0
        self._refresh_state()

    def _show(self, value: Any) -> None:
        """Set the entity's state attribute from a value (None is unknown)."""

        raise NotImplementedError

    def _refresh_state(self) -> None:
        rest_data = self.rest_data
        current = None if rest_data is None else self._value_fn(rest_data)
        if self._pending is not None and (
            current == self._pending or pending_expired(self._pending_since)
        ):
            self._pending = None
        self._show(current if self._pending is None else self._pending)

    def _handle_coordinator_update(self) -> None:
        self._refresh_state()
        super()._handle_coordinator_update()

    async def _async_write(self, value: Any, api_value: str) -> None:
        """Send a new value to the wallbox and re-read the settings."""

        self._pending = value
        self._pending_since = pending_started()
        self._show(value)
        if self.hass is not None:
            self.async_write_ha_state()

        try:
            await self.rest_client.set_unite_setting(self._field_key, api_value)
        except (RestClientError, ValueError) as err:
            self._pending = None
            self._refresh_state()
            if self.hass is not None:
                self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_setting_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        # Regular polling is throttled: re-fetch now so the UI shows the
        # value the wallbox actually has.
        await self.coordinator.async_refresh_after_write()
