"""Switches that hand a light to its adaptive lighting schedule.

HomeKit cannot say that a light changed elsewhere should follow its schedule
again. A switch can be saved in a scene next to the light, which has no colour
value for it.
"""

from collections.abc import Callable
from typing import Any, override

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF, STATE_ON, EntityCategory
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
    split_entity_id,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.entityfilter import FILTER_SCHEMA
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started

from .const import (
    CONF_ADAPTIVE_LIGHTING,
    CONF_ENTITY_CONFIG,
    CONF_FILTER,
    CONF_RGB_BELOW_KELVIN,
)
from .curve_record import SIGNAL_CURVE_CHANGED, async_get_curve_record
from .models import HomeKitConfigEntry
from .type_lights import Light

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a switch for each bridged light with adaptive lighting."""
    bridged = FILTER_SCHEMA(entry.options.get(CONF_FILTER, {})).get_filter()
    lights = [
        entity_id
        for entity_id, config in entry.options.get(CONF_ENTITY_CONFIG, {}).items()
        if split_entity_id(entity_id)[0] == LIGHT_DOMAIN
        and config.get(CONF_ADAPTIVE_LIGHTING)
        # These do not report the temperature they were sent.
        and CONF_RGB_BELOW_KELVIN not in config
        and bridged(entity_id)
    ]

    @callback
    def _async_add_switches(hass: HomeAssistant) -> None:
        """Add the switches once the lights they are named after are there."""
        async_add_entities(
            AdaptiveLightingSwitch(hass, entry, light) for light in lights
        )

    entry.async_on_unload(async_at_started(hass, _async_add_switches))


class AdaptiveLightingSwitch(SwitchEntity):
    """Whether a light follows the schedule the Home app gave it."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "adaptive_lighting"

    def __init__(
        self, hass: HomeAssistant, entry: HomeKitConfigEntry, light: str
    ) -> None:
        """Create the switch of one light."""
        self._homekit = entry.runtime_data.homekit
        self._light = light
        self._tracked: set[str] = set()
        self._cancel_tracking: Callable[[], None] | None = None
        registered = er.async_get(hass).async_get(light)
        self._attr_unique_id = (
            f"{entry.entry_id}_{registered.id if registered else light}"
            "_adaptive_lighting"
        )
        state = hass.states.get(light)
        self._attr_translation_placeholders = {
            "light": state.name
            if state
            else split_entity_id(light)[1].replace("_", " ")
        }

    @override
    async def async_added_to_hass(self) -> None:
        """Follow the light, its members and its schedule."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_CURVE_CHANGED, self._async_refresh
            )
        )
        self.async_on_remove(self._async_stop_tracking)
        self._async_update_attrs()

    @callback
    def _async_stop_tracking(self) -> None:
        """Stop following the light and its members."""
        if self._cancel_tracking:
            self._cancel_tracking()
            self._cancel_tracking = None

    @callback
    def _async_handle_light_change(self, event: Event[EventStateChangedData]) -> None:
        """Note a change the light takes along when it goes off.

        It shows no colour while it is off. Read as following, a scene would
        skip the switch, and the light would come back with that change.
        """
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if (
            old_state is not None
            and old_state.state == STATE_ON
            and new_state is not None
            and new_state.state == STATE_OFF
            and (accessory := self._accessory)
            and accessory.has_curve
            and old_state.entity_id in accessory.curve_members
        ):
            async_get_curve_record(self.hass, old_state.entity_id).may_write(old_state)
        self._async_refresh()

    @callback
    def _async_refresh(self) -> None:
        """Write the state if it is not what was last written."""
        before = (self._attr_available, self._attr_is_on)
        self._async_update_attrs()
        if before != (self._attr_available, self._attr_is_on):
            self.async_write_ha_state()

    @callback
    def _async_update_attrs(self) -> None:
        """Read whether there is a schedule and whether the light follows it."""
        accessory = self._accessory
        tracked = {self._light} | (accessory.curve_members if accessory else set())
        if tracked != self._tracked:
            # A group can gain and lose members.
            self._async_stop_tracking()
            self._tracked = tracked
            self._cancel_tracking = async_track_state_change_event(
                self.hass, tracked, self._async_handle_light_change
            )
        self._attr_available = accessory is not None and accessory.has_curve
        self._attr_is_on = accessory is not None and accessory.follows_curve

    @property
    def _accessory(self) -> Light | None:
        """The accessory of the light, which a reload replaces."""
        accessory = self._homekit.async_get_accessory(self._light)
        return accessory if isinstance(accessory, Light) else None

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Let the schedule replace whatever the light shows."""
        if accessory := self._accessory:
            accessory.async_follow_curve()

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Leave the light as it is until it is handed back."""
        if accessory := self._accessory:
            accessory.async_leave_curve()
