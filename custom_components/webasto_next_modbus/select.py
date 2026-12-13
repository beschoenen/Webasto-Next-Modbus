"""Select platform for Webasto Next Modbus integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.select import SelectEntity
from homeassistant.const import CONF_HOST, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import WebastoConfigEntry
from .const import (
    DOMAIN,
    MODEL_UNITE,
    UNITE_AUTHORIZATION_MODES,
    UNITE_LED_DIMMING_API_TO_OPTION,
    UNITE_LED_DIMMING_OPTION_TO_API,
    UNITE_OPERATION_MODES,
)
from .entity import (
    WebastoRestEntity,
    WebastoUniteSettingEntity,
    pending_expired,
    pending_started,
)
from .rest_client import RestClientError, RestData
from .rest_coordinator import WebastoRestCoordinator

PARALLEL_UPDATES = 0


@dataclass(frozen=True)
class UniteSettingSelectDefinition:
    """A Unite setting with fixed options (Home Assistant option to API value)."""

    key: str
    field_key: str
    value_fn: Callable[[RestData], str | None]
    option_to_api: dict[str, str]
    entity_category: EntityCategory | None = EntityCategory.CONFIG


UNITE_SETTING_SELECTS: list[UniteSettingSelectDefinition] = [
    UniteSettingSelectDefinition(
        # Who can start a session. Not a config entity, so it shows on
        # dashboards: with accept_all or auto_start, turning free charging
        # off does not keep others from charging, and with ocpp_list only
        # the OCPP backend can start a session.
        "authorization_mode",
        "authorizationMode.mode",
        lambda d: d.authorization_mode,
        {option: api for api, option in UNITE_AUTHORIZATION_MODES.items()},
        entity_category=None,
    ),
    UniteSettingSelectDefinition(
        "operation_mode",
        "installationSettings.operationMode",
        lambda d: d.operation_mode,
        {option: api for api, option in UNITE_OPERATION_MODES.items()},
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WebastoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Webasto select entities."""
    runtime = entry.runtime_data

    host = entry.data[CONF_HOST]

    entities: list[SelectEntity] = []

    # The Unite's LED dimming level is an enum via REST (the Next uses a 0-100
    # brightness number instead, handled by the number platform).
    if (rest := runtime.rest_coordinator) is not None and runtime.model == MODEL_UNITE:
        entities.append(
            WebastoLedDimming(
                rest,
                host,
                runtime.device_name,
                runtime.coordinator.device_model_name,
            )
        )
        entities.extend(
            WebastoUniteSettingSelect(
                rest,
                host,
                definition,
                runtime.device_name,
                runtime.coordinator.device_model_name,
            )
            for definition in UNITE_SETTING_SELECTS
        )

    async_add_entities(entities)


class WebastoLedDimming(WebastoRestEntity, SelectEntity):
    """Select entity for the Unite's LED dimming level via REST API."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: WebastoRestCoordinator,
        host: str,
        device_name: str,
        model_name: str,
    ) -> None:
        super().__init__(coordinator, host, "led_dimming", device_name, model_name)
        # HA-facing options are lowercase slugs (translation keys must be); the
        # wallbox's camelCase API values are mapped in/out below.
        self._attr_options = list(UNITE_LED_DIMMING_OPTION_TO_API)
        self._pending_option: str | None = None
        self._pending_since = 0.0
        self._update_from_rest()

    def _update_from_rest(self) -> None:
        """Derive the state from the latest REST data."""

        rest_data = self.rest_data
        api_value = None if rest_data is None else rest_data.led_dimming_level
        current = UNITE_LED_DIMMING_API_TO_OPTION.get(api_value) if api_value else None
        # Drop the optimistic value once the wallbox confirms it via REST.
        if self._pending_option is not None and (
            current == self._pending_option or pending_expired(self._pending_since)
        ):
            self._pending_option = None

        if self._pending_option is not None:
            self._attr_current_option = self._pending_option
        else:
            self._attr_current_option = current

    def _handle_coordinator_update(self) -> None:
        self._update_from_rest()
        super()._handle_coordinator_update()

    async def async_select_option(self, option: str) -> None:
        """Set the LED dimming level via REST API."""

        self._pending_option = option
        self._pending_since = pending_started()
        self._attr_current_option = option
        if self.hass is not None:
            self.async_write_ha_state()

        try:
            await self.rest_client.set_led_dimming_level(UNITE_LED_DIMMING_OPTION_TO_API[option])
        except (RestClientError, ValueError) as err:
            self._pending_option = None
            self._update_from_rest()
            if self.hass is not None:
                self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_led_dimming_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        # Re-fetch the REST data now (regular polling is throttled) so the UI
        # shows the level the wallbox actually has.
        await self.coordinator.async_refresh_after_write()


class WebastoUniteSettingSelect(WebastoUniteSettingEntity, SelectEntity):
    """A Unite setting with fixed options, changed over REST."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WebastoRestCoordinator,
        host: str,
        definition: UniteSettingSelectDefinition,
        device_name: str,
        model_name: str,
    ) -> None:
        self._definition = definition
        self._attr_options = list(definition.option_to_api)
        self._attr_entity_category = definition.entity_category
        super().__init__(
            coordinator,
            host,
            definition.key,
            definition.field_key,
            definition.value_fn,
            device_name,
            model_name,
        )

    def _show(self, value: str | None) -> None:
        self._attr_current_option = value

    async def async_select_option(self, option: str) -> None:
        """Write the selected option to the wallbox."""
        await self._async_write(option, self._definition.option_to_api[option])
