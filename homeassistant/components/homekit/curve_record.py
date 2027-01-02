"""What the adaptive lighting schedules last wrote to each light.

A light can be changed outside HomeKit, from its own app or a wall switch. The
schedules compare what it reports with what they sent, and leave it alone once
it shows a colour or a temperature that is not theirs.
"""

from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial

from homeassistant.components.light import (
    ColorMode,
    LightEntityCapabilityAttribute,
    LightEntityStateAttribute,
)
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from homeassistant.util.color import color_temperature_kelvin_to_mired
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

DATA_CURVE_RECORDS: HassKey[dict[str, CurveRecord]] = HassKey(f"{DOMAIN}_curve_records")

# Sent when a light starts or stops following its schedule.
SIGNAL_CURVE_CHANGED = f"{DOMAIN}_curve_changed"

# Lights round the temperature they are sent.
TOLERANCE_MIREDS = 5

# Overlapping schedules and polled lights report one of the last few points.
REMEMBERED_POINTS = 6

# A light may report a value on its way to the one it was just sent.
SETTLE_TIME = timedelta(seconds=5)

# A light HomeKit switched on may never come on.
TAKE_OVER_TIME = timedelta(seconds=60)

COLOUR_MODES = {
    ColorMode.HS,
    ColorMode.XY,
    ColorMode.RGB,
    ColorMode.RGBW,
    ColorMode.RGBWW,
}


class CurveRecord:
    """The points sent to one light, and whether it was changed since."""

    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        """Create the record of a light no schedule has written to."""
        self._on_change = on_change
        self._points: deque[float] = deque(maxlen=REMEMBERED_POINTS)
        self._sent_at: datetime | None = None
        self._take_over_until: datetime | None = None
        self._released = False

    @property
    def taking_over(self) -> bool:
        """Whether the next point replaces whatever the light shows."""
        return (
            self._take_over_until is not None
            and dt_util.utcnow() < self._take_over_until
        )

    @callback
    def reset(self, *, take_over: bool) -> None:
        """Follow the schedule again, whatever the light shows if taking over."""
        self._points.clear()
        self._sent_at = None
        self._take_over_until = dt_util.utcnow() + TAKE_OVER_TIME if take_over else None
        self._set_released(False)

    @callback
    def release(self) -> None:
        """Leave the light alone, whatever it shows."""
        self._take_over_until = None
        self._set_released(True)

    @callback
    def _set_released(self, released: bool) -> None:
        """Note whether the light is left alone."""
        if released == self._released:
            return
        self._released = released
        if self._on_change:
            self._on_change()

    def follows(self, state: State) -> bool:
        """Return whether the light is not left alone, without noting a change."""
        return not self._released and (
            state.state != STATE_ON or self.taking_over or not self._changed(state)
        )

    @callback
    def may_write(self, state: State) -> bool:
        """Return whether the light still shows what a schedule left on it."""
        if state.state == STATE_UNAVAILABLE:
            # A light that lost power comes back with a default of its own.
            self.reset(take_over=False)
            return False
        if self._released:
            return False
        if state.state != STATE_ON or self.taking_over or not self._changed(state):
            return True
        if not self._sent_at or dt_util.utcnow() - self._sent_at >= SETTLE_TIME:
            self._set_released(True)
        return False

    @callback
    def note_sent(self, state: State, kelvin: int) -> None:
        """Remember a point, held to the range of the light."""
        attributes = state.attributes
        if not self._points and (
            shown := attributes.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN)
        ):
            # Still reported if the write does not reach the light.
            self._points.append(color_temperature_kelvin_to_mired(shown))
        if warmest := attributes.get(
            LightEntityCapabilityAttribute.MIN_COLOR_TEMP_KELVIN
        ):
            kelvin = max(kelvin, warmest)
        if coldest := attributes.get(
            LightEntityCapabilityAttribute.MAX_COLOR_TEMP_KELVIN
        ):
            kelvin = min(kelvin, coldest)
        self._points.append(color_temperature_kelvin_to_mired(kelvin))
        self._sent_at = dt_util.utcnow()
        self._take_over_until = None

    def _changed(self, state: State) -> bool:
        """Return whether the light shows something no schedule sent."""
        attributes = state.attributes
        if attributes.get(LightEntityStateAttribute.COLOR_MODE) in COLOUR_MODES:
            return True
        kelvin = attributes.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN)
        if not kelvin or not self._points:
            return False
        shown = color_temperature_kelvin_to_mired(kelvin)
        return all(abs(shown - point) > TOLERANCE_MIREDS for point in self._points)


@callback
def async_get_curve_record(hass: HomeAssistant, entity_id: str) -> CurveRecord:
    """Return the record the schedules of every bridge share for a light."""
    records = hass.data.setdefault(DATA_CURVE_RECORDS, {})
    if entity_id not in records:
        records[entity_id] = CurveRecord(
            partial(async_dispatcher_send, hass, SIGNAL_CURVE_CHANGED)
        )
    return records[entity_id]
