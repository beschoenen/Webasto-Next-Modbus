"""Switch platform for Webasto Next Modbus integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.const import CONF_HOST, STATE_OFF, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import WebastoConfigEntry
from .const import (
    DOMAIN,
    MODEL_UNITE,
    SIGNAL_REGISTER_WRITTEN,
    RegisterDefinition,
    get_switch_registers,
)
from .coordinator import WebastoDataCoordinator
from .entity import (
    WebastoRegisterEntity,
    WebastoRestEntity,
    WebastoUniteSettingEntity,
    build_device_info,
    pending_expired,
    pending_started,
)
from .hub import CURRENT_LIMIT_KEY, ModbusBridge, WebastoModbusError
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

    # The Unite has no start/stop-session register (5006): charging is
    # stopped and started through the current limit (5004) instead.
    if runtime.model == MODEL_UNITE:
        entities.append(
            WebastoChargingEnabledSwitch(
                runtime.coordinator,
                runtime.bridge,
                host,
                runtime.device_name,
                runtime.max_current,
            )
        )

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


class WebastoChargingEnabledSwitch(
    CoordinatorEntity[WebastoDataCoordinator], RestoreEntity, SwitchEntity
):
    """Start and stop charging on the Unite through the current limit (5004).

    Off writes 0 A and keeps it there: the Unite resets the limit on plug-in
    and on a new Modbus connection, so the coordinator writes 0 A again after
    each poll. On writes the last requested current back. Current-limit writes
    made while off (number entity, set_current action, blueprints) are kept
    for the resume and do not start charging. The state survives a restart.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "charging_enabled"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: WebastoDataCoordinator,
        bridge: ModbusBridge,
        host: str,
        device_name: str,
        max_current: int,
    ) -> None:
        super().__init__(coordinator)
        self._bridge = bridge
        self._max_current = max_current
        self._unique_prefix = coordinator.device_slug
        self._attr_unique_id = f"{self._unique_prefix}-charging_enabled"
        self._attr_device_info = build_device_info(
            self._unique_prefix, device_name, coordinator.device_model_name, host
        )
        self._attr_is_on = not bridge.charging_paused

    async def async_added_to_hass(self) -> None:
        """Restore the hold: a paused wallbox stays paused after a restart."""

        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == STATE_OFF:
            # No write here: the wallbox may still be booting. The next poll
            # writes 0 A (async_reassert_charging_hold).
            self._bridge.set_charging_paused(True)
        self._attr_is_on = not self._bridge.charging_paused
        self.async_write_ha_state()

    def _handle_coordinator_update(self) -> None:
        self._attr_is_on = not self._bridge.charging_paused
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs: object) -> None:
        """Resume charging with the last requested current."""

        try:
            current = await self._bridge.async_resume_charging(self._max_current)
        except WebastoModbusError as err:
            raise _write_failed(err) from err
        # Show the written limit on the current-limit number entity.
        async_dispatcher_send(
            self.hass, SIGNAL_REGISTER_WRITTEN, self._unique_prefix, CURRENT_LIMIT_KEY, current
        )
        self._attr_is_on = True
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: object) -> None:
        """Stop charging and hold the current limit at 0 A."""

        try:
            await self._bridge.async_pause_charging()
        except WebastoModbusError as err:
            raise _write_failed(err) from err
        self._attr_is_on = False
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()


def _write_failed(err: WebastoModbusError) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="write_failed",
        translation_placeholders={"error": str(err)},
    )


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
