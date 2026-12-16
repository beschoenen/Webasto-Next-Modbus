"""Switch platform for Webasto Next Modbus integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.const import CONF_HOST, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import WebastoConfigEntry
from .const import DOMAIN, MODEL_UNITE, RegisterDefinition, get_switch_registers
from .coordinator import WebastoDataCoordinator
from .entity import (
    WebastoRegisterEntity,
    WebastoRestEntity,
    WebastoUniteSettingEntity,
    pending_expired,
    pending_started,
)
from .hub import ModbusBridge
from .rest_client import RestClientError, RestData
from .rest_coordinator import WebastoRestCoordinator

PARALLEL_UPDATES = 0


@dataclass(frozen=True)
class UniteSettingSwitchDefinition:
    """An on/off Unite setting and how the wallbox writes on and off."""

    key: str
    field_key: str
    value_fn: Callable[[RestData], bool | None]
    on_value: str
    off_value: str
    enabled_default: bool = True


# The on/off values are the ones the wallbox itself reports for each field.
UNITE_SETTING_SWITCHES: list[UniteSettingSwitchDefinition] = [
    UniteSettingSwitchDefinition(
        "off_peak_charging", "generalSettings.ecoCharge", lambda d: d.off_peak_charging, "1", "0"
    ),
    UniteSettingSwitchDefinition(
        "off_peak_weekends",
        "generalSettings.ecoChargeWeekends",
        lambda d: d.off_peak_weekends,
        "1",
        "0",
        enabled_default=False,
    ),
    UniteSettingSwitchDefinition(
        "unbalanced_load_detection",
        "installationSettings.unbalancedLoadDetection",
        lambda d: d.unbalanced_load_detection,
        "1",
        "0",
        enabled_default=False,
    ),
    UniteSettingSwitchDefinition(
        "lockable_cable",
        "installationSettings.lockableCable",
        lambda d: d.lockable_cable,
        "1",
        "0",
    ),
    UniteSettingSwitchDefinition(
        "wifi_hotspot",
        "wifiHotspotSettings.enable",
        lambda d: d.wifi_hotspot_enabled,
        "true",
        "false",
    ),
    UniteSettingSwitchDefinition(
        "continue_charging_after_power_loss",
        "ocppConfigurations.continueChargingAfterPowerLoss",
        lambda d: d.continue_charging_after_power_loss,
        "True",
        "False",
        enabled_default=False,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WebastoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Webasto switch entities."""
    runtime = entry.runtime_data

    host = entry.data[CONF_HOST]

    entities: list[SwitchEntity] = [
        WebastoPhaseSwitch(
            runtime.coordinator,
            runtime.bridge,
            host,
            register,
            runtime.device_name,
        )
        for register in get_switch_registers(runtime.model)
    ]

    # Free charging is a REST setting (Next and Unite).
    if (rest := runtime.rest_coordinator) is not None:
        entities.append(
            WebastoFreeChargingSwitch(
                rest,
                host,
                runtime.device_name,
                runtime.coordinator.device_model_name,
            )
        )
        if runtime.model == MODEL_UNITE:
            entities.extend(
                WebastoUniteSettingSwitch(
                    rest,
                    host,
                    definition,
                    runtime.device_name,
                    runtime.coordinator.device_model_name,
                )
                for definition in UNITE_SETTING_SWITCHES
            )

    async_add_entities(entities)


class WebastoPhaseSwitch(WebastoRegisterEntity, SwitchEntity):
    """Switch the wallbox between single- and three-phase charging via Modbus.

    Writes the phase-switch holding register (1 = three-phase, 0 = single-phase)
    and reflects the active phase count read back from ``number_of_phases``. The
    register is undocumented and firmware-dependent, so the entity is treated as
    assumed-state.
    """

    _attr_device_class = SwitchDeviceClass.SWITCH
    _attr_assumed_state = True

    _THREE_PHASE = 1
    _SINGLE_PHASE = 0

    def __init__(
        self,
        coordinator: WebastoDataCoordinator,
        bridge: ModbusBridge,
        host: str,
        register: RegisterDefinition,
        device_name: str,
    ) -> None:
        super().__init__(coordinator, bridge, host, register, device_name)
        self._pending_state: bool | None = None
        self._pending_since = 0.0
        self._attr_is_on = self._readback_is_three_phase()

    def _readback_is_three_phase(self) -> bool | None:
        """Return the active phase mode from ``number_of_phases``, if available."""
        data = self.coordinator.data or {}
        raw = data.get("number_of_phases")
        if raw is None:
            return None
        return int(raw) == self._THREE_PHASE

    def _handle_coordinator_update(self) -> None:
        readback = self._readback_is_three_phase()
        # Drop the optimistic value once the wallbox reports the new mode.
        if self._pending_state is not None and (
            readback == self._pending_state or pending_expired(self._pending_since)
        ):
            self._pending_state = None
        if self._pending_state is not None:
            self._attr_is_on = self._pending_state
        elif readback is not None:
            self._attr_is_on = readback
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs: object) -> None:
        """Switch to three-phase charging."""
        await self._async_set_phase(three_phase=True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Switch to single-phase charging."""
        await self._async_set_phase(three_phase=False)

    async def _async_set_phase(self, three_phase: bool) -> None:
        previous_pending = self._pending_state
        previous_is_on = self._attr_is_on
        self._pending_state = three_phase
        self._pending_since = pending_started()
        self._attr_is_on = three_phase
        if self.hass is not None:
            self.async_write_ha_state()
        try:
            await self._async_write_register(
                self._THREE_PHASE if three_phase else self._SINGLE_PHASE
            )
        except HomeAssistantError:
            # The mode was never applied: drop the optimistic state again.
            self._pending_state = previous_pending
            self._attr_is_on = previous_is_on
            if self.hass is not None:
                self.async_write_ha_state()
            raise
        await self.coordinator.async_request_refresh()


class WebastoFreeChargingSwitch(WebastoRestEntity, SwitchEntity):
    """Switch entity for Free Charging mode via REST API."""

    _attr_has_entity_name = True
    _attr_device_class = SwitchDeviceClass.SWITCH
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: WebastoRestCoordinator,
        host: str,
        device_name: str,
        model_name: str,
    ) -> None:
        """Initialize the Free Charging switch."""
        super().__init__(coordinator, host, "free_charging", device_name, model_name)
        self._pending_state: bool | None = None
        self._pending_since = 0.0
        self._attr_is_on: bool | None = None
        self._update_from_rest()

    def _update_from_rest(self) -> None:
        """Derive the state from the latest REST data."""
        rest_data = self.rest_data
        current = None if rest_data is None else rest_data.free_charging_enabled
        # Drop the optimistic value once the wallbox confirms it via REST.
        if self._pending_state is not None and (
            current == self._pending_state or pending_expired(self._pending_since)
        ):
            self._pending_state = None

        if self._pending_state is not None:
            self._attr_is_on = self._pending_state
        else:
            self._attr_is_on = current

    def _handle_coordinator_update(self) -> None:
        self._update_from_rest()
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable free charging."""
        await self._set_free_charging(enabled=True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable free charging."""
        await self._set_free_charging(enabled=False)

    async def _set_free_charging(self, enabled: bool) -> None:
        """Set free charging state via REST API."""

        self._pending_state = enabled
        self._pending_since = pending_started()
        self._attr_is_on = enabled
        self.async_write_ha_state()

        try:
            await self.rest_client.set_free_charging(enabled)
        except (RestClientError, ValueError) as err:
            self._pending_state = None
            self._update_from_rest()
            self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_free_charging_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        # Re-fetch the REST data now (regular polling is throttled) so the UI
        # shows the state the wallbox actually has.
        await self.coordinator.async_refresh_after_write()


class WebastoUniteSettingSwitch(WebastoUniteSettingEntity, SwitchEntity):
    """An on/off setting of the Unite, changed over REST."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WebastoRestCoordinator,
        host: str,
        definition: UniteSettingSwitchDefinition,
        device_name: str,
        model_name: str,
    ) -> None:
        self._definition = definition
        super().__init__(
            coordinator,
            host,
            definition.key,
            definition.field_key,
            definition.value_fn,
            device_name,
            model_name,
            enabled_default=definition.enabled_default,
        )

    def _show(self, value: bool | None) -> None:
        self._attr_is_on = value

    async def async_turn_on(self, **kwargs: object) -> None:
        """Turn the setting on."""
        await self._async_write(True, self._definition.on_value)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Turn the setting off."""
        await self._async_write(False, self._definition.off_value)
