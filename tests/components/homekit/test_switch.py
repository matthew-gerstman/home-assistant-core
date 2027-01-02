"""Test the switches that hand a light to its adaptive lighting schedule."""

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    setup_test_component_platform,
)

from homeassistant.components.homekit import HomeKit
from homeassistant.components.homekit.accessories import HomeBridge, HomeDriver
from homeassistant.components.homekit.const import (
    CONF_ADAPTIVE_LIGHTING,
    CONF_ENTITY_CONFIG,
    CONF_FILTER,
    CONF_RGB_BELOW_KELVIN,
    DOMAIN,
)
from homeassistant.components.homekit.type_lights import Light
from homeassistant.components.light import (
    DOMAIN as LIGHT_DOMAIN,
    ColorMode,
    LightEntityStateAttribute,
)
from homeassistant.const import (
    CONF_NAME,
    CONF_PLATFORM,
    CONF_PORT,
    EVENT_CALL_SERVICE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .test_adaptive_lighting import TRANSITION_CONTROL_WRITE, _write_control
from .util import PATH_HOMEKIT

from tests.components.light.common import MockLight

ROOM_SWITCH = "switch.room_adaptive_lighting"
KITCHEN_SWITCH = "switch.kitchen_adaptive_lighting"
KITCHEN = "light.kitchen"
LAMP = "light.lamp"
PURPLE = (119, 3, 255)
PICKED = 2000

# The fixture replaces it.
ORIGINAL_GET_ACCESSORY = HomeKit.async_get_accessory


class _Home:
    """Two bulbs in a room, bridged with adaptive lighting."""

    def __init__(self, hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
        """Start without accessories."""
        self.hass = hass
        self.freezer = freezer
        self.accessories: dict[str, Light] = {}
        self.entry: MockConfigEntry | None = None

    async def call(self, domain: str, service: str, **data: Any) -> None:
        """Call an action and let what follows from it happen."""
        await self.hass.services.async_call(domain, service, data, blocking=True)
        await self.hass.async_block_till_done()

    async def wait(self, seconds: float) -> None:
        """Let time pass."""
        self.freezer.tick(seconds)
        async_fire_time_changed(self.hass)
        await self.hass.async_block_till_done()

    async def settle(self) -> None:
        """Let a report complete and the curve reach the light."""
        for _ in range(4):
            await self.wait(1.5)

    async def scene(self, entities: dict[str, Any]) -> None:
        """Run a scene made of these states."""
        await self.call("scene", "apply", entities=entities)
        await self.settle()

    def kelvin(self, entity_id: str = KITCHEN) -> int | None:
        """Return the temperature a light shows."""
        return self.hass.states.get(entity_id).attributes.get(
            LightEntityStateAttribute.COLOR_TEMP_KELVIN
        )


@pytest.fixture
async def home(
    hass: HomeAssistant, hk_driver: HomeDriver, freezer: FrozenDateTimeFactory
) -> AsyncGenerator[_Home]:
    """Set up the lights, their schedules and the switches."""
    home = _Home(hass, freezer)
    bulbs = [
        MockLight(name, STATE_ON, {ColorMode.COLOR_TEMP, ColorMode.RGB})
        for name in ("Kitchen", "Lamp")
    ]
    for bulb in bulbs:
        bulb._attr_color_mode = ColorMode.COLOR_TEMP
        bulb._attr_color_temp_kelvin = 3000
        bulb._attr_brightness = 255
        bulb._attr_min_color_temp_kelvin = 2000
        bulb._attr_max_color_temp_kelvin = 6500
    setup_test_component_platform(hass, LIGHT_DOMAIN, bulbs)
    assert await async_setup_component(
        hass,
        LIGHT_DOMAIN,
        {
            LIGHT_DOMAIN: [
                {CONF_PLATFORM: "test"},
                {
                    CONF_PLATFORM: "group",
                    CONF_NAME: "Room",
                    "entities": [KITCHEN, LAMP],
                },
            ]
        },
    )
    assert await async_setup_component(hass, "scene", {})
    await hass.async_block_till_done()

    config = {CONF_ADAPTIVE_LIGHTING: True}
    bridge = HomeBridge(hass, hk_driver, "bridge")
    hk_driver.add_accessory(bridge)
    for aid, entity_id in enumerate((KITCHEN, "light.room"), 2):
        acc = Light(hass, hk_driver, entity_id, entity_id, aid, config)
        bridge.add_accessory(acc)
        acc.run()
        home.accessories[entity_id] = acc

    home.entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_NAME: "bridge", CONF_PORT: 12345},
        options={
            CONF_FILTER: {"include_domains": [LIGHT_DOMAIN]},
            CONF_ENTITY_CONFIG: {
                KITCHEN: config,
                "light.room": config,
                LAMP: {},
                "light.warm": {**config, CONF_RGB_BELOW_KELVIN: 2200},
                "switch.other": {},
            },
        },
    )
    home.entry.add_to_hass(hass)
    with (
        patch(f"{PATH_HOMEKIT}.HomeKit.async_start"),
        patch(f"{PATH_HOMEKIT}.async_port_is_available", return_value=True),
        patch(
            f"{PATH_HOMEKIT}.HomeKit.async_get_accessory",
            side_effect=home.accessories.get,
        ),
    ):
        assert await hass.config_entries.async_setup(home.entry.entry_id)
        await hass.async_block_till_done()
        yield home
        for acc in home.accessories.values():
            acc.async_stop()


async def _start_schedule(home: _Home, entity_id: str = KITCHEN) -> int:
    """Switch adaptive lighting on in the Home app and return its temperature."""
    await _write_control(
        home.hass, home.accessories[entity_id], TRANSITION_CONTROL_WRITE
    )
    await home.settle()
    kelvin = home.kelvin()
    assert kelvin not in (None, 3000, PICKED)
    return kelvin


async def test_one_switch_for_each_light_with_the_option(
    hass: HomeAssistant, home: _Home, entity_registry: er.EntityRegistry
) -> None:
    """Lights without the option, or that cannot be left alone, have none."""
    assert set(hass.states.async_entity_ids("switch")) == {ROOM_SWITCH, KITCHEN_SWITCH}
    entry = entity_registry.async_get(KITCHEN_SWITCH)
    # Keeps the switches themselves out of the bridge.
    assert entry.entity_category is EntityCategory.CONFIG


async def test_the_switch_needs_a_schedule(hass: HomeAssistant, home: _Home) -> None:
    """Only the Home app can give a light its schedule, and it can take it back."""
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_UNAVAILABLE)

    await _start_schedule(home)
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_ON)
    assert hass.states.is_state(ROOM_SWITCH, STATE_UNAVAILABLE)

    await _write_control(hass, home.accessories[KITCHEN], "")
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_UNAVAILABLE)


@pytest.mark.parametrize(
    "picked", [{"color_temp_kelvin": PICKED}, {"rgb_color": PURPLE}]
)
async def test_the_switch_resumes_the_schedule(
    hass: HomeAssistant, home: _Home, picked: dict[str, Any]
) -> None:
    """A light changed elsewhere reads off and is handed back by switching on."""
    scheduled = await _start_schedule(home)

    await home.call("light", "turn_on", entity_id=KITCHEN, **picked)
    await home.settle()
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_OFF)
    assert home.kelvin() != scheduled

    await home.call("switch", "turn_on", entity_id=KITCHEN_SWITCH)
    await home.settle()
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_ON)
    assert home.kelvin() == pytest.approx(scheduled, abs=20)


async def test_switching_off_leaves_the_light_as_it_is(
    hass: HomeAssistant, home: _Home
) -> None:
    """The schedule is kept, but no longer written."""
    await _start_schedule(home)
    await home.call("switch", "turn_off", entity_id=KITCHEN_SWITCH)
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_OFF)
    shown = home.kelvin()

    await home.wait(3 * 3600)
    await home.settle()
    assert home.kelvin() == shown
    assert home.accessories[KITCHEN].has_curve


@pytest.mark.parametrize("is_on", [True, False])
@pytest.mark.parametrize(
    "picked", [{"color_temp_kelvin": PICKED}, {"rgb_color": PURPLE}]
)
@pytest.mark.parametrize("switch_first", [True, False])
async def test_a_scene_hands_the_light_to_its_schedule(
    hass: HomeAssistant,
    home: _Home,
    is_on: bool,
    picked: dict[str, Any],
    switch_first: bool,
) -> None:
    """The scene has no colour, whatever was picked before gives way."""
    scheduled = await _start_schedule(home)
    await home.call("light", "turn_on", entity_id=KITCHEN, **picked)
    await home.settle()
    if not is_on:
        await home.call("light", "turn_off", entity_id=KITCHEN)
        await home.wait(600)

    entities = {
        KITCHEN: {"state": STATE_ON, "brightness": 255},
        KITCHEN_SWITCH: STATE_ON,
    }
    if switch_first:
        entities = dict(reversed(entities.items()))
    await home.scene(entities)

    assert home.kelvin() == pytest.approx(scheduled, abs=60)
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_ON)


async def test_the_switch_does_not_turn_a_light_on(
    hass: HomeAssistant, home: _Home
) -> None:
    """It decides what the light follows, not whether it is lit."""
    await _start_schedule(home)
    await home.call("light", "turn_off", entity_id=KITCHEN)
    await home.call("switch", "turn_off", entity_id=KITCHEN_SWITCH)
    calls: list[str] = []
    hass.bus.async_listen(
        EVENT_CALL_SERVICE, lambda event: calls.append(event.data["domain"])
    )

    await home.call("switch", "turn_on", entity_id=KITCHEN_SWITCH)
    await home.wait(300)

    assert hass.states.is_state(KITCHEN, STATE_OFF)
    assert LIGHT_DOMAIN not in calls


async def test_a_scene_keeps_the_colour_of_another_light(
    hass: HomeAssistant, home: _Home
) -> None:
    """One bulb of a room takes a colour while the switch of another is on."""
    scheduled = await _start_schedule(home)
    await _start_schedule(home, "light.room")
    await home.scene(
        {
            "light.room": {"state": STATE_ON, "brightness": 255},
            LAMP: {"state": STATE_ON, "brightness": 255, "rgb_color": PURPLE},
            KITCHEN_SWITCH: STATE_ON,
        }
    )
    await home.wait(600)
    await home.settle()

    assert home.kelvin() == pytest.approx(scheduled, abs=60)
    assert hass.states.get(LAMP).attributes["rgb_color"] == PURPLE
    # The room does not follow as a whole.
    assert hass.states.is_state(ROOM_SWITCH, STATE_OFF)

    await home.scene({ROOM_SWITCH: STATE_ON})
    assert home.kelvin(LAMP) == pytest.approx(scheduled, abs=60)
    assert hass.states.is_state(ROOM_SWITCH, STATE_ON)


async def test_a_room_that_was_off_follows_from_a_scene(
    hass: HomeAssistant, home: _Home
) -> None:
    """Every member takes the schedule, though they come on one by one."""
    scheduled = await _start_schedule(home, "light.room")
    await home.call(
        "light", "turn_on", entity_id="light.room", color_temp_kelvin=PICKED
    )
    await home.settle()
    await home.call("light", "turn_off", entity_id="light.room")
    await home.wait(600)

    await home.scene(
        {
            "light.room": {"state": STATE_ON, "brightness": 255},
            ROOM_SWITCH: STATE_ON,
        }
    )
    assert home.kelvin(KITCHEN) == pytest.approx(scheduled, abs=60)
    assert home.kelvin(LAMP) == pytest.approx(scheduled, abs=60)


async def test_the_entry_unloads(hass: HomeAssistant, home: _Home) -> None:
    """The switches go with the bridge and come back with it."""
    await _start_schedule(home)
    assert await hass.config_entries.async_unload(home.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_UNAVAILABLE)

    assert await hass.config_entries.async_setup(home.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(KITCHEN_SWITCH, STATE_ON)


async def test_the_accessory_of_a_light_is_found(
    hass: HomeAssistant, home: _Home, hk_driver: HomeDriver
) -> None:
    """A bridge looks it up by its ID, accessory mode has a single one."""
    acc = home.accessories[KITCHEN]
    homekit = MagicMock(spec=HomeKit, driver=None, bridge=None, aid_storage=None)

    def find(entity_id: str) -> Light | None:
        return ORIGINAL_GET_ACCESSORY(homekit, entity_id)

    assert find(KITCHEN) is None

    homekit.driver = hk_driver
    homekit.aid_storage = MagicMock()
    homekit.aid_storage.get_allocated_aid_for_entity_id = {KITCHEN: acc.aid}.get
    homekit.bridge = hk_driver.accessory
    assert find(KITCHEN) is acc
    assert find(LAMP) is None

    homekit.bridge = None
    homekit.driver = MagicMock(accessory=acc)
    assert find(KITCHEN) is acc
    assert find(LAMP) is None
