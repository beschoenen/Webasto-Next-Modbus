"""Tests for the Unite "Charging enabled" switch and the bridge's charging hold."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from modbus_connection import IllegalDataAddressError
from modbus_connection.mock import MockModbusConnection, MockModbusUnit
from pytest_homeassistant.common import mock_restore_cache

from custom_components.webasto_next_modbus.const import MODEL_NEXT, MODEL_UNITE, get_register
from custom_components.webasto_next_modbus.hub import ModbusBridge, WebastoModbusError
from tests.conftest import HA_HOST, HA_PORT, HA_UNIT_ID, make_config_entry
from virtual_wallbox.simulator import Scenario, VirtualWallboxState, register_virtual_wallbox

CURRENT_LIMIT = 5004
SWITCH = "switch.wallbox_charging_enabled"
NUMBER = "number.wallbox_charging_current_limit"


def _bridge(unit: MockModbusUnit) -> ModbusBridge:
    return ModbusBridge(unit, host="wallbox", port=502, unit_id=255, model=MODEL_UNITE)


def _unit() -> MockModbusUnit:
    return MockModbusConnection().for_unit(255)


# --------------------------------------------------------------------------- #
# Bridge
# --------------------------------------------------------------------------- #


async def test_pause_writes_zero_and_keeps_the_wallbox_limit_for_resume() -> None:
    unit = _unit()
    unit.holding[CURRENT_LIMIT] = 16
    bridge = _bridge(unit)

    await bridge.async_pause_charging()

    assert bridge.charging_paused
    assert unit.holding[CURRENT_LIMIT] == 0
    assert await bridge.async_resume_charging(fallback_current=32) == 16
    assert not bridge.charging_paused
    assert unit.holding[CURRENT_LIMIT] == 16


async def test_current_written_while_paused_is_held_and_used_on_resume() -> None:
    unit = _unit()
    bridge = _bridge(unit)
    await bridge.async_pause_charging()
    await bridge.async_write_register(get_register("set_current_a"), 10)

    assert unit.holding[CURRENT_LIMIT] == 0
    assert bridge.requested_current == 10
    assert await bridge.async_resume_charging(fallback_current=32) == 10
    assert unit.holding[CURRENT_LIMIT] == 10


async def test_resume_without_a_usable_current_uses_the_fallback() -> None:
    unit = _unit()
    unit.fail_read(CURRENT_LIMIT, IllegalDataAddressError(2))
    bridge = _bridge(unit)
    await bridge.async_pause_charging()

    assert await bridge.async_resume_charging(fallback_current=16) == 16
    assert unit.holding[CURRENT_LIMIT] == 16


async def test_failed_pause_leaves_charging_enabled() -> None:
    unit = _unit()
    unit.fail_write(CURRENT_LIMIT, IllegalDataAddressError(2))
    bridge = _bridge(unit)

    with pytest.raises(WebastoModbusError):
        await bridge.async_pause_charging()

    assert not bridge.charging_paused


async def test_reassert_writes_zero_only_when_the_wallbox_changed_the_limit() -> None:
    unit = _unit()
    bridge = _bridge(unit)
    writes: list[int] = []
    unit.on_write(
        lambda event: writes.extend(event.values) if event.address == CURRENT_LIMIT else None
    )

    await bridge.async_reassert_charging_hold()  # not paused: nothing happens
    await bridge.async_pause_charging()
    writes.clear()

    await bridge.async_reassert_charging_hold()
    assert writes == []

    unit.holding[CURRENT_LIMIT] = 6  # plug-in or new connection
    await bridge.async_reassert_charging_hold()
    assert writes == [0]
    assert unit.holding[CURRENT_LIMIT] == 0


# --------------------------------------------------------------------------- #
# Entity in a real Home Assistant
# --------------------------------------------------------------------------- #

fake_modbus = pytest.mark.usefixtures("fake_modbus")


@pytest.fixture
def unite_wallbox() -> Generator[VirtualWallboxState]:
    scenario = Scenario(unit_id=HA_UNIT_ID, model=MODEL_UNITE, values={"charge_point_state": 0})
    with register_virtual_wallbox(host=HA_HOST, port=HA_PORT, scenario=scenario) as state:
        yield state


async def _setup(hass: HomeAssistant, model: str) -> None:
    entry = make_config_entry(model=model)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _poll(hass: HomeAssistant) -> None:
    entry = hass.config_entries.async_entries("webasto_next_modbus")[0]
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


@fake_modbus
async def test_switch_stops_and_holds_charging_on_the_unite(
    hass: HomeAssistant, unite_wallbox: VirtualWallboxState
) -> None:
    await _setup(hass, MODEL_UNITE)
    assert hass.states.get(SWITCH).state == STATE_ON
    await hass.services.async_call(
        "number", "set_value", {ATTR_ENTITY_ID: NUMBER, "value": 12}, blocking=True
    )

    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == STATE_OFF
    assert unite_wallbox.read_block("holding", CURRENT_LIMIT, 1) == [0]

    # The wallbox resets the limit on plug-in; the next poll writes 0 A again.
    unite_wallbox.write_register(CURRENT_LIMIT, 6)
    await _poll(hass)
    assert unite_wallbox.read_block("holding", CURRENT_LIMIT, 1) == [0]

    # A new limit while paused does not start charging.
    await hass.services.async_call(
        "number", "set_value", {ATTR_ENTITY_ID: NUMBER, "value": 14}, blocking=True
    )
    assert unite_wallbox.read_block("holding", CURRENT_LIMIT, 1) == [0]

    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == STATE_ON
    assert unite_wallbox.read_block("holding", CURRENT_LIMIT, 1) == [14]
    assert float(hass.states.get(NUMBER).state) == 14


@fake_modbus
async def test_paused_state_survives_a_restart(
    hass: HomeAssistant, unite_wallbox: VirtualWallboxState
) -> None:
    mock_restore_cache(hass, (State(SWITCH, STATE_OFF),))
    unite_wallbox.write_register(CURRENT_LIMIT, 16)

    await _setup(hass, MODEL_UNITE)
    assert hass.states.get(SWITCH).state == STATE_OFF
    await _poll(hass)

    assert unite_wallbox.read_block("holding", CURRENT_LIMIT, 1) == [0]


@fake_modbus
async def test_switch_write_failure_raises(
    hass: HomeAssistant, unite_wallbox: VirtualWallboxState
) -> None:
    await _setup(hass, MODEL_UNITE)
    entry = hass.config_entries.async_entries("webasto_next_modbus")[0]

    async def _fail() -> None:
        raise WebastoModbusError("boom")

    entry.runtime_data.bridge.async_pause_charging = _fail  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "switch", "turn_off", {ATTR_ENTITY_ID: SWITCH}, blocking=True
        )
    assert hass.states.get(SWITCH).state == STATE_ON


@fake_modbus
async def test_next_has_no_charging_enabled_switch(
    hass: HomeAssistant, wallbox: VirtualWallboxState
) -> None:
    await _setup(hass, MODEL_NEXT)

    assert hass.states.get(SWITCH) is None
    assert hass.states.get("button.wallbox_start_charging") is not None


async def test_failed_resume_keeps_the_hold() -> None:
    unit = _unit()
    bridge = _bridge(unit)
    await bridge.async_pause_charging()
    unit.fail_write(CURRENT_LIMIT, IllegalDataAddressError(2))

    with pytest.raises(WebastoModbusError):
        await bridge.async_resume_charging(fallback_current=16)

    assert bridge.charging_paused


@fake_modbus
async def test_failed_reassert_does_not_fail_the_poll(
    hass: HomeAssistant, unite_wallbox: VirtualWallboxState
) -> None:
    await _setup(hass, MODEL_UNITE)
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    entry = hass.config_entries.async_entries("webasto_next_modbus")[0]

    async def _fail() -> None:
        raise WebastoModbusError("boom")

    entry.runtime_data.bridge.async_reassert_charging_hold = _fail  # type: ignore[method-assign]
    await _poll(hass)

    assert entry.runtime_data.coordinator.last_update_success
    assert hass.states.get(SWITCH).state == STATE_OFF
