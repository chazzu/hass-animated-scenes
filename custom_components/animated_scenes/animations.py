"""Animated scenes animation engine.

This module provides the Animation and Animations classes which manage
running color/brightness animations for Home Assistant light entities.
It also provides color conversion helpers and safe light service calls.
"""

from __future__ import annotations

import asyncio
from asyncio import Task
from collections import deque
from collections.abc import Callable, Coroutine, Iterable
import colorsys
from dataclasses import dataclass
from functools import lru_cache
import logging
from random import choices, randrange, sample, uniform
from typing import Any, Literal

from homeassistant.components.light import (
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_RGBWW_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ATTR_WHITE,
    ATTR_XY_COLOR,
    DOMAIN as LIGHT_DOMAIN,
    ColorMode,
)
from homeassistant.const import (
    CONF_BRIGHTNESS,
    CONF_LIGHTS,
    CONF_NAME,
    EVENT_HOMEASSISTANT_STOP,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
)
from homeassistant.core import Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, IntegrationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.color import (
    color_hs_to_RGB,
    color_RGB_to_hs,
    color_rgb_to_rgbw,
    color_rgb_to_rgbww,
    color_RGB_to_xy,
    color_rgbw_to_rgb,
    color_rgbww_to_rgb,
    color_temperature_to_rgb,
    color_xy_to_RGB,
)
import voluptuous as vol

from .const import (
    ATTR_COLOR_TEMP,
    CONF_ANIMATE_BRIGHTNESS,
    CONF_ANIMATE_COLOR,
    CONF_ANIMATED_SCENE_SWITCH,
    CONF_CHANGE_AMOUNT,
    CONF_CHANGE_FREQUENCY,
    CONF_CHANGE_SEQUENCE,
    CONF_COLOR,
    CONF_COLOR_NEARBY_COLORS,
    CONF_COLOR_ONE_CHANGE_PER_TICK,
    CONF_COLOR_TYPE,
    CONF_COLORS,
    CONF_INCLUDE_OFF,
    CONF_PRIORITY,
    CONF_RESTORE,
    CONF_RESTORE_POWER,
    CONF_SKIP_RESTORE,
    CONF_TRANSITION,
    DOMAIN,
    EVENT_NAME_CHANGE,
    EVENT_STATE_STARTED,
    EVENT_STATE_STOPPED,
    EVENT_STATE_UPDATED,
    MAX_KELVIN,
    MIN_KELVIN,
)
from .scene_config import (
    ADD_LIGHTS_TO_ANIMATION_SERVICE_SCHEMA,
    REMOVE_LIGHTS_SERVICE_SCHEMA,
    START_SERVICE_SCHEMA,
    STOP_SERVICE_SCHEMA,
    normalize_scene_input,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

type ColorConfig = dict[str, Any]
type LightAttributes = dict[str, Any]
type NumberRange = list[int] | list[float]
type NumberConfig = int | float | NumberRange

# Marks light changes made by this integration so they are not treated as external.
ANIMATION_CONTEXT_PARENT_ID: str = Context().id

COLOR_ATTRIBUTES = frozenset(
    {
        ATTR_RGB_COLOR,
        ATTR_RGBW_COLOR,
        ATTR_RGBWW_COLOR,
        ATTR_XY_COLOR,
        ATTR_HS_COLOR,
        ATTR_COLOR_TEMP,
        ATTR_COLOR_TEMP_KELVIN,
    }
)

COLOR_MODES_SUPPORTING_COLOR = frozenset(
    {
        ColorMode.RGB,
        ColorMode.RGBW,
        ColorMode.RGBWW,
        ColorMode.HS,
        ColorMode.XY,
        ColorMode.COLOR_TEMP,
    }
)


def color_modes_support_color(modes: Iterable[str] | None) -> bool:
    """Return whether a light can accept a color service attribute.

    Missing or empty supported-color-mode lists are treated as unknown, so
    attributes are left intact. Brightness-only, white, and on/off lights
    are treated as not supporting color.
    """
    if modes is None:
        return True
    mode_set = set(modes)
    if not mode_set:
        return True
    return bool(mode_set & COLOR_MODES_SUPPORTING_COLOR)


def filter_unsupported_color_attributes(
    attributes: LightAttributes, modes: Iterable[str] | None
) -> LightAttributes:
    """Drop color attributes when the light cannot accept them."""
    if color_modes_support_color(modes):
        return attributes
    return {key: value for key, value in attributes.items() if key not in COLOR_ATTRIBUTES}


RESTORE_COLOR_ATTRIBUTES: dict[ColorMode, str] = {
    ColorMode.COLOR_TEMP: ATTR_COLOR_TEMP_KELVIN,
    ColorMode.HS: ATTR_HS_COLOR,
    ColorMode.RGB: ATTR_RGB_COLOR,
    ColorMode.RGBW: ATTR_RGBW_COLOR,
    ColorMode.RGBWW: ATTR_RGBWW_COLOR,
    ColorMode.XY: ATTR_XY_COLOR,
}


@dataclass
class LightSnapshot:
    """State captured in light-service order, shared with a subsequent restore."""

    state: State | None


type OperationKind = Literal["color", "capture", "restore"]
LIGHT_COMMAND_WARNING_SECONDS = 30
SHUTDOWN_RESTORE_TIMEOUT = 10


@dataclass
class LightOperation:
    """A light call or snapshot and the state a pending restore intends to apply."""

    run: Callable[[], Coroutine[Any, Any, None]]
    kind: OperationKind
    restore_snapshot: LightSnapshot | None = None
    finished: asyncio.Future[None] | None = None

    def finish(self) -> None:
        """Release a shutdown waiter when the restore completes or is discarded."""
        if self.finished is not None:
            self.finished.set_result(None)


def _convert_mireds_to_kelvin(mireds: int) -> int:
    """Convert mireds to kelvin, ensuring the result is within valid bounds."""
    if mireds <= 0:
        raise IntegrationError("Mireds must be a positive integer")
    kelvin = int(1000000 / mireds)
    if kelvin < MIN_KELVIN:
        kelvin = MIN_KELVIN
    elif kelvin > MAX_KELVIN:
        kelvin = MAX_KELVIN
    return kelvin


async def safe_call(
    hass: HomeAssistant, domain: str, service: str, attr: dict, blocking: bool = False
) -> None:
    """Call a Home Assistant service safely, logging exceptions.

    This wrapper calls the given service on the Home Assistant instance
    and logs a warning for Home Assistant service and schema errors. It
    intentionally suppresses those service-call failures to avoid stopping
    animations or cleanup when one light update fails.

    Args:
        hass: Home Assistant instance.
        domain: Service domain (e.g. "light").
        service: Service name (e.g. "turn_on").
        attr: Service data/attributes to pass to the service.
        blocking: Wait for the service handler to finish before returning.

    Returns:
        None

    """
    try:
        await hass.services.async_call(
            domain,
            service,
            attr,
            blocking=blocking,
            context=Context(parent_id=ANIMATION_CONTEXT_PARENT_ID),
        )
    except (HomeAssistantError, vol.Invalid) as e:
        _LOGGER.warning("Received an error calling service. %s: %s", type(e).__name__, e)


@lru_cache(maxsize=1024)
def _rgb_to_kelvin(rgb: tuple[int, int, int]) -> int:
    """Approximate the kelvin color temperature for an RGB triple.

    This finds the kelvin in [MIN_KELVIN, MAX_KELVIN] whose color_temperature_to_rgb
    result is closest (Euclidean) to the provided 0..255 RGB channels. It's
    not perfect but is sufficient for nearby-color perturbations.
    """
    target = tuple(float(c) for c in rgb)

    lo = MIN_KELVIN
    hi = MAX_KELVIN
    best_k = lo
    best_dist = float("inf")
    # coarse search then refine
    for k in range(lo, hi + 1, 100):
        r_f, g_f, b_f = color_temperature_to_rgb(float(k))
        dist = (r_f - target[0]) ** 2 + (g_f - target[1]) ** 2 + (b_f - target[2]) ** 2
        if dist < best_dist:
            best_dist = dist
            best_k = k
    # refine around best_k
    start = max(lo, best_k - 100)
    end = min(hi, best_k + 100)
    for k in range(start, end + 1):
        r_f, g_f, b_f = color_temperature_to_rgb(float(k))
        dist = (r_f - target[0]) ** 2 + (g_f - target[1]) ** 2 + (b_f - target[2]) ** 2
        if dist < best_dist:
            best_dist = dist
            best_k = k
    return best_k


class Animation:
    """Represent a running animation for a set of lights.

    Each Animation instance stores the configuration for the animation,
    the list of lights it controls, and the asyncio task that performs
    the ongoing updates.
    """

    def __init__(self, manager: Animations, config: dict[str, Any]) -> None:
        """Initialize an Animation.

        Args:
            manager: Runtime manager that owns this animation.
            config: Validated configuration for the animation (from the
                START service schema).

        Returns:
            None

        """
        self._name: str = config[CONF_NAME]
        self._active_lights: list[str] = []
        self._animate_brightness: bool = config[CONF_ANIMATE_BRIGHTNESS]
        self._animate_color: bool = config[CONF_ANIMATE_COLOR]
        self._global_brightness: NumberConfig | None = config[CONF_BRIGHTNESS]
        self._change_amount: NumberConfig | str = config[CONF_CHANGE_AMOUNT]
        self._change_frequency: NumberConfig = config[CONF_CHANGE_FREQUENCY]
        self._colors: list[ColorConfig] = config[CONF_COLORS]
        self._current_color_index: int = 0
        self._manager = manager
        self._hass = manager.hass
        self._include_off: bool = config[CONF_INCLUDE_OFF]
        self._lights: list[str] = config[CONF_LIGHTS]
        self._deferred_initial: dict[str, LightAttributes] = {}
        self._light_status: dict[str, Any] = {}
        self._priority: int = config[CONF_PRIORITY]
        self._restore: bool = config[CONF_RESTORE]
        self._restore_power: bool = config[CONF_RESTORE_POWER]
        self._restart_lights: set[str] = set()
        self._restart_owned_lights: set[str] = set()
        self._replaced: bool = False
        self._sequence: bool = config[CONF_CHANGE_SEQUENCE]
        self._task: Task | None = None
        self._transition: NumberConfig = config[CONF_TRANSITION]
        self._weights: list[int] = []

        self._change_mired_colors_to_kelvin()

        for color in self._colors:
            if "weight" in color:
                self._weights.append(color["weight"])

        self.add_lights(self._lights)

    @property
    def name(self) -> str:
        """Return the animation's configured name."""
        return self._name

    @property
    def lights(self) -> list[str]:
        """Return the list of lights configured for this animation."""
        return self._lights

    @property
    def priority(self) -> int:
        """Return the priority value for this animation."""
        return self._priority

    @property
    def restore(self) -> bool:
        """Whether this animation should restore previous light states."""
        return self._restore

    @property
    def restore_power(self) -> bool:
        """Whether this animation should restore power (turn off) states."""
        return self._restore_power

    def _change_mired_colors_to_kelvin(self) -> None:
        """Convert any colors in mireds to kelvin in place."""
        for color in self._colors[:]:
            if color[CONF_COLOR_TYPE] == ATTR_COLOR_TEMP:
                try:
                    kelvin = _convert_mireds_to_kelvin(color[CONF_COLOR])
                    _LOGGER.debug(
                        "Converted color temp %d mireds to %d kelvin", color[CONF_COLOR], kelvin
                    )
                    color[CONF_COLOR] = kelvin
                    color[CONF_COLOR_TYPE] = ATTR_COLOR_TEMP_KELVIN
                except IntegrationError as e:
                    _LOGGER.warning(
                        "Skipping invalid color temp %d mireds: %s",
                        color[CONF_COLOR],
                        e,
                    )
                    self._colors.remove(color)

    def add_light(self, entity_id: str) -> None:
        """Add a single light to this animation's active list.

        The light is only added if it meets the configured include-off
        policy and is not already present.

        Args:
            entity_id: The entity id of the light to add.

        Returns:
            None

        """
        if entity_id not in self._lights:
            self._lights.append(entity_id)
        state = self._hass.states.get(entity_id)
        if state is None:
            _LOGGER.warning("Entity %s not found, skipping", entity_id)
            return
        if entity_id not in self._active_lights and (
            state.state != "off"
            or self._include_off
            or self._manager.has_pending_restore_on(entity_id)
        ):
            self._active_lights.append(entity_id)

    def add_lights(self, ids: list) -> None:
        """Add multiple lights to the animation and store their states.

        Args:
            ids: Iterable of entity ids to add.

        Returns:
            None

        """
        for light in ids:
            self.add_light(light)
        self._manager.store_states(self._active_lights)

    async def animate(self) -> None:
        """Run the main animation loop.

        This coroutine runs until the animation is removed or the task is
        cancelled. On each iteration it updates the lights and sleeps for
        the configured frequency.

        Returns:
            None

        """
        try:
            if self._task:
                while self._manager.animations.get(self._name) is self and not self._task.done():
                    await self.update_lights()
                    frequency = self.get_change_frequency()
                    await asyncio.sleep(frequency)
        finally:
            _LOGGER.info("Animation '%s' has been stopped", self._name)
            if self._name not in self._manager.animations:
                _LOGGER.info(
                    "Animation '%s' was removed from list of active animations",
                    self._name,
                )
            elif self._task and self._task.done():
                _LOGGER.info("Animation '%s' was marked as done", self._name)
            await self.release()

    def build_light_attributes(self, light: str, initial: bool = False) -> LightAttributes:
        """Build the service data dict to update a light for this animation.

        Args:
            light: The entity id of the light to update.
            initial: If True, mark this as the initial update for the
                animation. Initial updates apply color when a color group
                is configured, and skip the one-change-per-tick
                brightness-only shortcut.

        Returns:
            A mapping containing service data like entity_id, transition,
            brightness and color attributes appropriate for the light.

        """
        if not initial and light in self._light_status and self._light_status[light]["change_one"]:
            color_or_brightness: int = randrange(1, 3, 1)
            if color_or_brightness == 2:
                return {
                    "entity_id": light,
                    "transition": self.get_transition(),
                    "brightness": self.get_static_or_random(
                        self._light_status[light]["brightness"]
                    ),
                }

        color = self._current_color_group()

        attributes = {
            "entity_id": light,
            "transition": self.get_transition(),
        }
        if (self._animate_color or initial) and color.get(CONF_COLOR_TYPE) is not None:
            if CONF_COLOR_NEARBY_COLORS in color and color[CONF_COLOR_NEARBY_COLORS] > 0:
                attributes[color[CONF_COLOR_TYPE]] = self.find_nearby_color(color)
                _LOGGER.debug(
                    "Light %s: picked nearby %s color %s from base %s",
                    light,
                    color[CONF_COLOR_TYPE],
                    attributes[color[CONF_COLOR_TYPE]],
                    color[CONF_COLOR],
                )
            else:
                attributes[color[CONF_COLOR_TYPE]] = color[CONF_COLOR]
        if self._animate_brightness and CONF_BRIGHTNESS in color:
            attributes["brightness"] = self.get_static_or_random(color[CONF_BRIGHTNESS])
        elif self._animate_brightness and self._global_brightness is not None:
            attributes["brightness"] = self.get_static_or_random(self._global_brightness)
        elif isinstance(self._global_brightness, int):
            attributes["brightness"] = self._global_brightness
        elif isinstance(self._global_brightness, list):
            _LOGGER.warning("Global brightness is a list but animate_brightness is False, ignoring")

        if CONF_BRIGHTNESS in color and color[CONF_COLOR_ONE_CHANGE_PER_TICK]:
            self._light_status[light] = {
                "change_one": color[CONF_COLOR_ONE_CHANGE_PER_TICK],
                "brightness": color[CONF_BRIGHTNESS],
            }
        return self._filter_attributes_for_light(light, attributes)

    def _current_color_group(self) -> ColorConfig:
        """Return the color group for this tick, or an empty mapping."""
        if not self._colors:
            return {}
        if self._sequence:
            if self._current_color_index >= len(self._colors):
                self._current_color_index = 0
            return self._colors[self._current_color_index]
        return self.pick_color()

    def _filter_attributes_for_light(
        self, light: str, attributes: LightAttributes
    ) -> LightAttributes:
        """Remove color attributes that this light cannot accept."""
        state = self._hass.states.get(light)
        modes = None if state is None else state.attributes.get(ATTR_SUPPORTED_COLOR_MODES)
        return filter_unsupported_color_attributes(attributes, modes)

    def _convert_to_rgb(self, color: ColorConfig) -> tuple[int, int, int] | None:
        """Determine a base RGB triple using Home Assistant color helpers.

        This helper converts the provided `color` configuration mapping into a
        canonical RGB triple (r, g, b) with integer components in the 0-255
        range which is suitable for perturbation in HLS space.

        Supported input color types (driven by `color[CONF_COLOR_TYPE]`):
        - ATTR_RGB_COLOR: expects (r, g, b) tuple of bytes.
        - ATTR_RGBW_COLOR: expects (r, g, b, w); converted via
          `color_rgbw_to_rgb`.
        - ATTR_RGBWW_COLOR: expects (r, g, b, cw, ww); converted via
          `color_rgbww_to_rgb` using `MIN_KELVIN`/`MAX_KELVIN` bounds.
        - ATTR_COLOR_TEMP_KELVIN: expects an integer kelvin; converted via
          `color_temperature_to_rgb`, which returns 0..255 channels.
        - ATTR_HS_COLOR: expects (h, s) and converted via `color_hs_to_RGB`.
        - ATTR_XY_COLOR: expects (x, y) and converted via `color_xy_to_RGB`.

        Returns:
            A tuple[int, int, int] with values in 0..255 on success, or
            `None` if conversion fails (invalid/malformed input). The caller
            should handle `None` (it will typically fall back to returning the
            original configured color).

        """
        ctype = color[CONF_COLOR_TYPE]
        if ctype == ATTR_RGB_COLOR:
            try:
                r, g, b = color[CONF_COLOR]
                return (int(r), int(g), int(b))
            except TypeError, ValueError, IndexError:
                return None

        if ctype == ATTR_RGBW_COLOR:
            try:
                r, g, b, w = color[CONF_COLOR]
                return color_rgbw_to_rgb(r, g, b, w)
            except TypeError, ValueError, IndexError:
                return None

        if ctype == ATTR_RGBWW_COLOR:
            try:
                # color[CONF_COLOR] is expected to be (r, g, b, cw, ww)
                r, g, b, cw, ww = color[CONF_COLOR]
                # Call with required min/max kelvin bounds.
                return color_rgbww_to_rgb(r, g, b, cw, ww, MIN_KELVIN, MAX_KELVIN)
            except TypeError, ValueError, IndexError:
                return None

        if ctype == ATTR_COLOR_TEMP_KELVIN:
            try:
                kelvin = int(color[CONF_COLOR])
                # Convert color temperature (kelvin) to an RGB triple
                r_f, g_f, b_f = color_temperature_to_rgb(float(kelvin))
                return (
                    int(min(max(r_f, 0), 255)),
                    int(min(max(g_f, 0), 255)),
                    int(min(max(b_f, 0), 255)),
                )
            except TypeError, ValueError:
                return None

        if ctype == ATTR_HS_COLOR:
            try:
                h, s = color[CONF_COLOR]
                # Home Assistant helper expects HS -> RGB (0..360, 0..100)
                r, g, b = color_hs_to_RGB(float(h), float(s))
                return (int(r), int(g), int(b))
            except TypeError, ValueError, IndexError:
                return None

        if ctype == ATTR_XY_COLOR:
            try:
                x, y = color[CONF_COLOR]
                r, g, b = color_xy_to_RGB(float(x), float(y))
                return (int(r), int(g), int(b))
            except TypeError, ValueError, IndexError:
                return None

        return None

    def _convert_back_to_original_color_type(
        self, color: ColorConfig, r: int, g: int, b: int
    ) -> Any:
        """Convert an RGB triple back to the original color representation.

        This helper takes the original `color` configuration mapping and an
        integer RGB triple (r, g, b) produced by perturbation. It returns a
        value matching the original color type expected by the caller:

        - For `ATTR_RGB_COLOR` returns a list [r, g, b].
        - For `ATTR_RGBW_COLOR` / `ATTR_RGBWW_COLOR` attempts to convert
          using Home Assistant helpers and preserves white-channel values
          from the original config if conversion fails.
        - For `ATTR_HS_COLOR` and `ATTR_XY_COLOR` returns HS/XY values
          derived from the RGB triple (rounded for readability).
        - For `ATTR_COLOR_TEMP_KELVIN` returns an integer kelvin via
          an approximate inverse search (may be approximate).

        On conversion failure the original configured color (if present)
        is returned; otherwise an empty list is returned.
        """
        ctype = color[CONF_COLOR_TYPE]
        if ctype == ATTR_RGB_COLOR:
            return [r, g, b]

        if ctype == ATTR_RGBW_COLOR:
            try:
                # color_rgb_to_rgbw expects r,g,b and returns (r,g,b,w)
                rgbw = color_rgb_to_rgbw(r, g, b)
                return list(rgbw)
            except TypeError, ValueError:
                # Preserve original white channel if conversion fails
                try:
                    whites = list(color[CONF_COLOR][3:4])
                except IndexError, TypeError, ValueError:
                    whites = []
                return [r, g, b, *whites]

        if ctype == ATTR_RGBWW_COLOR:
            try:
                # Call the helper with min/max kelvin bounds
                rgbww = color_rgb_to_rgbww(r, g, b, MIN_KELVIN, MAX_KELVIN)
                return list(rgbww)
            except TypeError, ValueError:
                try:
                    whites = list(color[CONF_COLOR][3:5])
                except IndexError, TypeError, ValueError:
                    whites = []
                return [r, g, b, *whites]

        if ctype == ATTR_HS_COLOR:
            try:
                h, s = color_RGB_to_hs(float(r), float(g), float(b))
                return [round(h, 1), round(s, 1)]
            except IndexError, TypeError, ValueError:
                return [r, g, b]

        if ctype == ATTR_XY_COLOR:
            try:
                x, y = color_RGB_to_xy(int(r), int(g), int(b))
                return [round(x, 4), round(y, 4)]
            except IndexError, TypeError, ValueError:
                return [r, g, b]

        if ctype == ATTR_COLOR_TEMP_KELVIN:
            try:
                kelvin = _rgb_to_kelvin((r, g, b))
                return int(kelvin)
            except IndexError, TypeError, ValueError:
                return [r, g, b]
        return color.get(CONF_COLOR) if CONF_COLOR in color else []

    def find_nearby_color(self, color: ColorConfig) -> Any:
        """Return a color near the configured color by applying a small random perturbation.

        The method accepts a color configuration dictionary (as used by the animation
        configuration) and returns a perturbed color in the same representation as the
        input. Supported input types include ATTR_RGB_COLOR, ATTR_RGBW_COLOR,
        ATTR_RGBWW_COLOR, ATTR_COLOR_TEMP_KELVIN, ATTR_HS_COLOR and ATTR_XY_COLOR.
        For color-temperature and white-capable types the implementation converts to an
        RGB base, perturbs the color in HLS space, then converts back to the original
        representation. If the color type is unsupported the original color is returned
        unchanged.

        Args:
            color: Mapping containing at least CONF_COLOR and CONF_COLOR_TYPE and
                   optionally CONF_COLOR_NEARBY_COLORS which controls perturbation amount.

        Returns:
            A perturbed color in the same format as the provided color (list for RGB/HS/XY,
            int for color temperature), or the original color if the type is unsupported.

        """
        # Raw configured color value (may be list/tuple or a single int).
        raw = color.get(CONF_COLOR) if CONF_COLOR in color else []

        modifier = color[CONF_COLOR_NEARBY_COLORS]
        ctype = color[CONF_COLOR_TYPE]
        if ctype not in {
            ATTR_RGB_COLOR,
            ATTR_RGBW_COLOR,
            ATTR_RGBWW_COLOR,
            ATTR_COLOR_TEMP_KELVIN,
            ATTR_HS_COLOR,
            ATTR_XY_COLOR,
        }:
            # Unsupported color types: return the configured color as-is
            return raw or []

        base_rgb = self._convert_to_rgb(color=color)

        if base_rgb is None:
            return raw or []

        # colorsys expects RGB values in the 0..1 range. Our stored
        # colors are bytes (0..255), so normalize first.
        r_n, g_n, b_n = (c / 255.0 for c in base_rgb)
        hue, light, sat = colorsys.rgb_to_hls(r_n, g_n, b_n)

        # Scale the modifier to a 0..1 range. The configured `modifier`
        # is a small integer (1-10); dividing by 100 produces a
        # reasonable perturbation amount for H/L/S channels.
        delta = modifier / 100.0
        hmod = uniform(hue - delta, hue + delta)
        lmod = uniform(light - delta, light + delta)
        smod = uniform(sat - delta, sat + delta)

        # Clamp perturbed H/L/S into valid 0..1 ranges before converting
        # back to RGB to avoid surprising results.
        # Hue is cyclic; wrap-around using modulo so small perturbations near
        # the 0/1 boundary remain adjacent rather than being clamped far away.
        hmod = hmod % 1.0
        lmod = min(max(lmod, 0.0), 1.0)
        smod = min(max(smod, 0.0), 1.0)

        # Convert back to RGB (0..1), scale to 0..255 and clamp to byte
        # range, returning integers.
        r_f, g_f, b_f = colorsys.hls_to_rgb(hmod, lmod, smod)
        r = int(min(max(r_f * 255.0, 0), 255))
        g = int(min(max(g_f * 255.0, 0), 255))
        b = int(min(max(b_f * 255.0, 0), 255))

        return self._convert_back_to_original_color_type(color=color, r=r, g=g, b=b)

    def get_active_lights(self) -> list[str]:
        """Return the list of active lights for this animation."""
        return self._active_lights

    def get_change_amount(self) -> float:
        """Return the change amount (possibly randomized).

        The configured change amount may be a fixed number a two-item
        range or 'all'; this helper returns a concrete numeric value.
        """
        active_count = len(self._active_lights)
        if isinstance(self._change_amount, str):
            if self._change_amount == "all":
                return active_count
            return 0
        return min(self.get_static_or_random(self._change_amount), active_count)

    def get_change_frequency(self) -> float:
        """Return the change frequency (possibly randomized)."""
        return self.get_static_or_random(self._change_frequency)

    def get_transition(self) -> float:
        """Return the transition time to use for light updates."""
        return self.get_static_or_random(self._transition)

    def get_static_or_random(self, value: NumberConfig, step: int = 1) -> float:
        """Return a concrete value from either a static or range value.

        If `value` is a list it will be treated as a two-element range and
        a random value within the range will be returned. Float ranges are
        rounded to tenths and clamped to their bounds. Integer ranges
        use the specified step.

        Args:
            value: Either a single value or a two-item sequence representing
                a range [min, max].
            step: Step size used when picking an integer in the range.

        Returns:
            A concrete numeric value (int or float).

        """
        if isinstance(value, list):
            if isinstance(value[0], float) or isinstance(value[1], float):
                low, high = value
                return min(high, max(low, round(uniform(low, high), 1)))
            # randrange's stop is exclusive. Add `step` to the stop value so
            # the configured upper bound can be selected when it aligns with
            # the step. This makes the integer range behave inclusively.
            return randrange(value[0], value[1] + step, step)
        return value

    def pick_color(self) -> ColorConfig:
        """Pick a color group according to configured weights."""
        if not self._colors:
            return {}
        weights = self._weights if len(self._weights) == len(self._colors) else None
        color: list = choices(self._colors, weights, k=1)
        return color.pop()

    def pick_lights(self, change_amount: int) -> list[str]:
        """Return a list of lights to change this tick.

        If `include_off` is disabled the method filters out lights that are
        currently off when selecting a random subset.
        """
        change_amount = max(0, min(change_amount, len(self._active_lights)))
        if not self._include_off:
            to_change: list = []
            randomized_list: list = sample(self._active_lights, k=change_amount)
            for light in randomized_list:
                state = self._hass.states.get(light)
                if state is not None and state.state != "off":
                    to_change.append(light)
                if len(to_change) >= change_amount:
                    return to_change
            return to_change
        return sample(self._active_lights, k=change_amount)

    async def release(self) -> None:
        """Release ownership of all lights and stop the animation.

        Restores any stored states as necessary and notifies Home
        Assistant that the animation stopped. A restart replacement does not
        announce the stop, because the scene keeps running under the same name.
        """
        try:
            for light in list(self._active_lights):
                await self._manager.release_light(
                    self,
                    light,
                    skip_ownership=light in self._restart_owned_lights,
                    skip_restore=light in self._restart_lights,
                    refresh=False,
                )
        finally:
            self._manager.release_animation(self)
            self._manager.refresh_listener()
            if not self._replaced:
                self._hass.bus.async_fire(
                    EVENT_NAME_CHANGE,
                    {"animation": self._name, "state": EVENT_STATE_STOPPED},
                )

    def keep_states_for_restart(self, lights: set[str], owned_lights: set[str]) -> None:
        """Skip restoring lights whose saved state carries into a restart.

        This also marks the animation as replaced, so releasing it does not
        announce a stop for a scene that keeps running.

        Args:
            lights: Entity ids that the replacement animation will keep using.
            owned_lights: Subset of ``lights`` the replacement will keep
                owning, so they are not handed to another animation first.

        Returns:
            None

        """
        self._restart_lights = lights
        self._restart_owned_lights = owned_lights
        self._replaced = True

    def remove_light(self, light: str) -> None:
        """Remove a light from this animation's configured and active lists."""
        self._deferred_initial.pop(light, None)
        if light in self._lights:
            self._lights.remove(light)
        if light in self._active_lights:
            self._active_lights.remove(light)

    async def update_light(
        self,
        entity_id: str,
        initial: bool = False,
        *,
        skip_if_busy: bool = False,
        defer_if_off: bool = False,
    ) -> None:
        """Update a single light if this animation owns it.

        Args:
            entity_id: The light entity id to update.
            initial: If True, indicate this is the initial update.
            skip_if_busy: Drop this periodic update if a write is still pending.
            defer_if_off: Preserve an off light during a dropped restart handoff.

        Returns:
            None

        """
        manager = self._manager
        if manager.get_animation_for_light(entity_id) is not self:
            _LOGGER.info(
                "Skipping light %s due to conflicting animation with higher priority, %s",
                entity_id,
                self._name,
            )
            return
        if skip_if_busy and manager.is_light_write_pending(entity_id):
            return
        attributes = self.build_light_attributes(entity_id, initial)

        async def apply() -> None:
            """Recheck power after preceding operations and apply the scene color."""
            # One-shots intentionally release ownership before their color finishes.
            if self._change_frequency and manager.get_animation_for_light(entity_id) is not self:
                return
            if not self._include_off or defer_if_off:
                state = self._hass.states.get(entity_id)
                if state is None or state.state == "off":
                    if initial and self._change_frequency:
                        self._deferred_initial[entity_id] = attributes
                    return
            deferred = self._deferred_initial.pop(entity_id, None)
            command = deferred if deferred is not None and not initial else attributes
            await safe_call(self._hass, LIGHT_DOMAIN, SERVICE_TURN_ON, command, blocking=True)

        manager.queue_light_operation(entity_id, LightOperation(apply, "color"))

    async def update_lights(self) -> None:
        """Select lights to update this tick and apply updates concurrently."""
        change_amount = self.get_change_amount()
        if change_amount <= 0 and self._change_amount != "all":
            return

        lights_to_change: list = self.pick_lights(int(change_amount))
        if self._sequence:
            self._current_color_index += 1
        if self._current_color_index >= len(self._colors):
            self._current_color_index = 0

        updates = [self.update_light(light, skip_if_busy=True) for light in lights_to_change]
        await asyncio.gather(*updates)

    async def start(self) -> None:
        """Perform initial updates and start the animation loop task.

        If no change frequency is configured the animation will release
        immediately after the initial update.
        """
        updates: list = [self.update_light(light, True) for light in self._active_lights]
        await asyncio.gather(*updates)
        if not self._change_frequency:
            await self.release()
            return
        if not self._task:
            # The loop reads self._task, so it must not start before assignment.
            self._task = self._hass.async_create_background_task(
                self.animate(),
                name=f"animated_scenes_{self._name}",
                eager_start=False,
            )
            self._hass.bus.async_fire(
                EVENT_NAME_CHANGE,
                {"animation": self._name, "state": EVENT_STATE_STARTED},
            )

    async def stop(self) -> None:
        """Cancel the animation task and wait for it to finish."""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                _LOGGER.info("Animation '%s' has been cancelled", self._name)
            # A task cancelled before its first step never runs animate()'s cleanup.
            if self._manager.animations.get(self._name) is self:
                await self.release()


class Animations:
    """Manager for all running animations in the system.

    Each Home Assistant instance has one manager tracking running animations, stored
    previous light states, and ownership of lights when multiple
    animations request the same entity.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the animations manager with empty state."""
        self.animations: dict[str, Animation] = {}
        self.states: dict[str, LightSnapshot] = {}
        self._external_light_listener: Callable[[], None] | None = None
        self._light_animations: dict[str, list[Animation]] = {}
        self._light_writes: dict[str, deque[LightOperation]] = {}
        self.light_owner: dict[str, Animation] = {}
        self._mutation_lock = asyncio.Lock()
        self._shutting_down = False
        self.hass: HomeAssistant = hass
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_handle_hass_stop)

    def is_light_write_pending(self, entity_id: str) -> bool:
        """Return whether a write to the light is queued or in progress."""
        return entity_id in self._light_writes

    def has_pending_restore_on(self, entity_id: str) -> bool:
        """Keep temporarily off lights eligible until an earlier restore can turn them on."""
        return any(
            operation.restore_snapshot
            and operation.restore_snapshot.state
            and operation.restore_snapshot.state.state == "on"
            for operation in self._light_writes.get(entity_id, ())
        )

    def queue_light_operation(self, entity_id: str, operation: LightOperation) -> None:
        """Run each light's operations in order without waiting under the mutation lock.

        Args:
            entity_id: Light whose service handler or snapshot is being scheduled.
            operation: Work to begin once earlier handlers have returned.
        """
        if (pending := self._light_writes.get(entity_id)) is not None:
            pending.append(operation)
            return

        pending = deque([operation])
        self._light_writes[entity_id] = pending

        warning_timer: asyncio.TimerHandle | None = None

        def warn_if_pending(task: Task[None], kind: OperationKind) -> None:
            """Report one slow light command while it retains its place in the queue."""
            if not task.done():
                _LOGGER.warning(
                    "Light %s: %s command still pending after %s seconds. "
                    "Later commands for this light will wait for it to finish.",
                    entity_id,
                    kind,
                    LIGHT_COMMAND_WARNING_SECONDS,
                )

        def advance(completed: Task[None] | None = None) -> None:
            """Consume completed work, including failures, before starting its successor."""
            nonlocal warning_timer
            if warning_timer is not None:
                warning_timer.cancel()
                warning_timer = None
            while True:
                if (
                    completed is not None
                    and not completed.cancelled()
                    and (error := completed.exception()) is not None
                ):
                    _LOGGER.error("Light operation failed for %s", entity_id, exc_info=error)
                if completed is not None:
                    pending.popleft().finish()
                if not pending:
                    del self._light_writes[entity_id]
                    return
                completed = self.hass.async_create_task(
                    pending[0].run(), f"animated_scenes_write_{entity_id}"
                )
                if not completed.done():
                    if pending[0].kind != "capture":
                        warning_timer = self.hass.loop.call_later(
                            LIGHT_COMMAND_WARNING_SECONDS,
                            warn_if_pending,
                            completed,
                            pending[0].kind,
                        )
                    completed.add_done_callback(advance)
                    return

        advance()

    async def _async_handle_hass_stop(self, _: Event) -> None:
        """Stop every running animation when Home Assistant shuts down.

        Args:
            _: The Home Assistant stop event (unused).

        Returns:
            None

        """
        async with self._mutation_lock:
            self._shutting_down = True
            for name in list(self.animations):
                await self._stop_by_name_unlocked(name)
        restores = [
            operation.finished
            for pending in self._light_writes.values()
            for operation in pending
            if operation.finished is not None
        ]
        if restores:
            _completed, unfinished = await asyncio.wait(restores, timeout=SHUTDOWN_RESTORE_TIMEOUT)
            if unfinished:
                _LOGGER.warning(
                    "Timed out waiting for %d light restores on shutdown", len(unfinished)
                )
                for pending in self._light_writes.values():
                    while len(pending) > 1:
                        pending.pop().finish()

    def build_attributes_from_state(self, state: State) -> LightAttributes:
        """Build a service data mapping to restore a previously stored state.

        Args:
            state: A Home Assistant state object for the light.

        Returns:
            A mapping of attributes appropriate for a light.turn_on service
            that will approximate the provided state.

        """
        attributes: LightAttributes = {
            "entity_id": state.entity_id,
            "transition": 1,
        }
        brightness = state.attributes.get("brightness")
        if brightness is not None:
            attributes["brightness"] = brightness
        if ATTR_COLOR_MODE in state.attributes:
            color_mode = state.attributes[ATTR_COLOR_MODE]
            if color_mode == ColorMode.WHITE:
                attributes[ATTR_WHITE] = attributes.pop("brightness", True)
            elif (color_attribute := RESTORE_COLOR_ATTRIBUTES.get(color_mode)) is not None:
                color_value = state.attributes.get(color_attribute)
                if color_value is not None:
                    attributes[color_attribute] = color_value
        else:
            exclusive_properties: list = [
                ATTR_RGB_COLOR,
                ATTR_RGBW_COLOR,
                ATTR_RGBWW_COLOR,
                ATTR_XY_COLOR,
                ATTR_HS_COLOR,
                ATTR_COLOR_TEMP_KELVIN,
            ]
            for attr in exclusive_properties:
                value = state.attributes.get(attr)
                if value:
                    attributes[attr] = value
                    break
        return attributes

    @callback
    def external_light_change(self, event: Event[EventStateChangedData]) -> None:
        """Schedule the async external change handler from the event loop.

        Args:
            event: State change event for a tracked light.

        Returns:
            None

        """
        new_state = event.data.get("new_state")
        if new_state is not None and new_state.context.parent_id == ANIMATION_CONTEXT_PARENT_ID:
            return
        self.hass.async_create_task(self._handle_external_light_change(event))

    async def _handle_external_light_change(self, event: Event[EventStateChangedData]) -> None:
        """Handle external state changes for tracked lights (async).

        When a light that was previously off is turned on externally this
        listener attempts to re-apply the animation for the light if an
        animation is responsible for it.
        """
        entity_id = event.data["entity_id"]
        if entity_id not in self._light_animations:
            return
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not (new_state and old_state):
            return
        if new_state.state == "on" and old_state.state == "off":
            if entity_id not in self.states:
                self.store_state(entity_id)
            animation = self.get_animation_for_light(entity_id)
            if animation:
                await animation.update_light(entity_id)

    def get_animation_for_light(self, entity_id: str) -> Animation | None:
        """Return the animation that currently owns a light, if any."""
        return self.light_owner.get(entity_id)

    def refresh_animation_for_light(self, entity_id: str) -> Animation | None:
        """Pick the highest-priority animation that targets the given light."""
        selected: Animation | None = None
        for animation in self._light_animations.get(entity_id, []):
            if entity_id in animation.lights and (
                selected is None or animation.priority > selected.priority
            ):
                selected = animation
        return selected

    def _track_animation_light(self, animation: Animation, light: str) -> None:
        """Track animation ownership and membership for a light."""
        current_owner = self.get_animation_for_light(light)
        if current_owner is None or current_owner.priority <= animation.priority:
            self.light_owner[light] = animation
        if light not in self._light_animations:
            self._light_animations[light] = []
        if animation in self._light_animations[light]:
            return
        self._light_animations[light].append(animation)

    async def start(self, data: dict[str, Any]) -> None:
        """Validate input and start a new animation from service data."""
        async with self._mutation_lock:
            if self._shutting_down:
                raise IntegrationError("Cannot start an animation while Home Assistant is stopping")
            await self._start_unlocked(data)

    async def _start_unlocked(self, data: dict[str, Any]) -> None:
        """Start an animation while the caller holds the mutation lock."""
        config = self.validate_start(data)
        id_name: str = data[CONF_NAME]
        preserved_states: dict[str, LightSnapshot] = {}
        if id_name in self.animations:
            _LOGGER.info("Animation '%s' was already running, so stopping it", id_name)
            previous = self.animations[id_name]
            next_lights = set(config[CONF_LIGHTS])
            preserved_states = {
                light: self.states[light]
                for light in previous.get_active_lights()
                if light in next_lights and light in self.states
            }
            # Skip the handoff only where no other scene outranks the restart.
            owned_lights = {
                light
                for light in preserved_states
                if all(
                    other.priority <= config[CONF_PRIORITY]
                    for other in self._light_animations.get(light, [])
                    if other is not previous
                )
            }
            previous.keep_states_for_restart(set(preserved_states), owned_lights)
            await previous.stop()
            self.states.update(preserved_states)
        _LOGGER.info("Starting animation '%s'", id_name)
        animation: Animation | None = None
        startup_complete = False
        try:
            animation = Animation(self, config)
            active_lights = animation.get_active_lights()
            unused_states = [
                light
                for light in preserved_states
                if light not in active_lights and light not in self._light_animations
            ]
            for light in unused_states:
                self.states.pop(light, None)
            if unused_states:
                self.refresh_listener()
            for light in active_lights:
                self._track_animation_light(animation, light)
            self.animations[id_name] = animation
            await self._hand_off_dropped_restart_lights(preserved_states, active_lights)
            await animation.start()
            startup_complete = True
        finally:
            if not startup_complete and animation is not None:
                await animation.release()

    async def _hand_off_dropped_restart_lights(
        self, preserved_states: dict[str, LightSnapshot], active_lights: list[str]
    ) -> None:
        """Give unowned lights the restart dropped to the next tracking scene.

        A restart releases its preserved lights without a handoff. When the
        replacement does not activate one of them (for example, it is off and
        ``include_off`` is false), another scene that tracks the light must take
        ownership, or it would stop driving the light until it is restarted.

        Args:
            preserved_states: Stored states the restart carried forward.
            active_lights: Lights the replacement animation activated.

        Returns:
            None

        """
        for light in preserved_states:
            if light in active_lights or self.get_animation_for_light(light) is not None:
                continue
            owner = self.refresh_animation_for_light(light)
            if owner is None:
                continue
            self.light_owner[light] = owner
            _LOGGER.info("Handing light %s to %s after restart", light, owner.name)
            await owner.update_light(light, initial=True, defer_if_off=True)

    async def stop(self, data: dict[str, Any]) -> None:
        """Stop a running animation identified by service data."""
        async with self._mutation_lock:
            await self._stop_unlocked(data)

    async def _stop_unlocked(self, data: dict[str, Any]) -> None:
        """Stop an animation while the caller holds the mutation lock."""
        config = self.validate_stop(data)
        id_name: str = config[CONF_NAME]
        _LOGGER.info("Stopping animation '%s'", id_name)
        if id_name in self.animations:
            await self.animations[id_name].stop()

    async def stop_by_name(self, name: str) -> None:
        """Stop or release an animation by its runtime name.

        Args:
            name: Animation name stored in ``self.animations``.

        Returns:
            None. Missing names are ignored because unload/reload cleanup can
            race with service-driven stops.

        """
        async with self._mutation_lock:
            await self._stop_by_name_unlocked(name)

    async def _stop_by_name_unlocked(self, name: str) -> None:
        """Stop a named animation while the caller holds the mutation lock."""
        animation = self.animations.get(name)
        if animation is not None:
            if isinstance(getattr(animation, "_task", None), Task):
                await animation.stop()
            else:
                await animation.release()
            self.animations.pop(name, None)

    def fire_animation_change(self, animation_name: str, state: str) -> None:
        """Notify Home Assistant that animation activity changed."""
        self.hass.bus.async_fire(
            EVENT_NAME_CHANGE,
            {"animation": animation_name, "state": state},
        )

    def refresh_listener(self) -> None:
        """Refresh the external state change listener used to track lights.

        The listener is registered when there are stored states and
        unregistered when the stored-states map becomes empty.
        """
        if self._external_light_listener is not None:
            try:
                self._external_light_listener()
            except ValueError as e:
                _LOGGER.info(
                    "Unable to remove external_light_listener. %s: %s",
                    type(e).__name__,
                    e,
                )
            self._external_light_listener = None
        if len(self.states) > 0:
            self._external_light_listener = async_track_state_change_event(
                self.hass, self.states.keys(), self.external_light_change
            )

    def release_animation(self, animation: Animation) -> None:
        """Remove an animation from the active map."""
        if self.animations.get(animation.name) is animation:
            self.animations.pop(animation.name, None)

    async def release_light(
        self,
        animation: Animation,
        entity_id: str,
        skip_ownership: bool = False,
        skip_restore: bool = False,
        refresh: bool = True,
    ) -> None:
        """Release ownership of a light for a given animation.

        This handles handing ownership to another animation, restoring
        the previous state, and cleaning up stored state.

        Args:
            animation: Animation releasing the light.
            entity_id: Light entity id to release.
            skip_ownership: Skip handing the light to another animation.
            skip_restore: Skip restoring the stored light state.
            refresh: Rebuild the state listener after releasing this light.

        Returns:
            None

        """
        animations_for_light = self._light_animations.get(entity_id, [])
        if animation in animations_for_light:
            animations_for_light.remove(animation)

        current_owner = self.light_owner.get(entity_id)
        if current_owner is not None and current_owner != animation:
            _LOGGER.info(
                "Not releasing light %s as it is owned by another animation %s",
                entity_id,
                current_owner.name,
            )
            return
        if animations_for_light and not skip_ownership:
            light_owner = self.refresh_animation_for_light(entity_id)
            if light_owner:
                self.light_owner[entity_id] = light_owner
                _LOGGER.info(
                    "Changing owner from %s to %s",
                    animation.name,
                    light_owner.name,
                )
                await light_owner.update_light(entity_id, initial=True)
                return
        if animation.restore and not skip_restore and entity_id in self.states:
            snapshot = self.states[entity_id]

            async def restore() -> None:
                """Restore the snapshot after earlier writes and state capture finish."""
                previous_state = snapshot.state
                if previous_state is None:
                    return
                if previous_state.state == "on":
                    await safe_call(
                        self.hass,
                        LIGHT_DOMAIN,
                        SERVICE_TURN_ON,
                        self.build_attributes_from_state(previous_state),
                        blocking=True,
                    )
                elif animation.restore_power:
                    await safe_call(
                        self.hass,
                        LIGHT_DOMAIN,
                        SERVICE_TURN_OFF,
                        {"entity_id": entity_id},
                        blocking=True,
                    )

            self.queue_light_operation(
                entity_id,
                LightOperation(
                    restore,
                    "restore",
                    snapshot,
                    self.hass.loop.create_future(),
                ),
            )
        self.states.pop(entity_id, None)
        self.light_owner.pop(entity_id, None)
        if not animations_for_light:
            self._light_animations.pop(entity_id, None)
        if refresh:
            self.refresh_listener()
        return

    async def add_lights_to_animation(self, data: dict[str, Any]) -> None:
        """Service handler to add lights to an already running animation.

        The service accepts either the animation name or a switch entity to
        identify the target animation and will raise IntegrationError if
        the target animation does not exist or input is invalid.
        """
        async with self._mutation_lock:
            await self._add_lights_to_animation_unlocked(data)

    async def _add_lights_to_animation_unlocked(self, data: dict[str, Any]) -> None:
        """Add lights while the caller holds the mutation lock."""
        config = ADD_LIGHTS_TO_ANIMATION_SERVICE_SCHEMA(dict(data))
        lights: list = config.get(CONF_LIGHTS)
        if (
            config.get(CONF_NAME, None) is not None
            and config.get(CONF_ANIMATED_SCENE_SWITCH, None) is not None
        ) or (
            config.get(CONF_NAME, None) is None
            and config.get(CONF_ANIMATED_SCENE_SWITCH, None) is None
        ):
            _LOGGER.error(
                "Animated Scene Name or Animated Scene Switch must be listed but not both"
            )
            raise IntegrationError(
                "Animated Scene Name or Animated Scene Switch must be listed but not both"
            )
        if config.get(CONF_NAME, None) is not None:
            name: str = config.get(CONF_NAME)
        else:
            switch_entity_id = config.get(CONF_ANIMATED_SCENE_SWITCH)
            registry_entry = er.async_get(self.hass).async_get(switch_entity_id)
            if registry_entry is None:
                _LOGGER.error("Animated Scene Switch %s was not found", switch_entity_id)
                raise IntegrationError(f"Animated Scene Switch {switch_entity_id} was not found")
            if registry_entry.platform != DOMAIN or registry_entry.config_entry_id is None:
                _LOGGER.error("Switch %s does not belong to Animated Scenes", switch_entity_id)
                raise IntegrationError(
                    f"Switch {switch_entity_id} does not belong to Animated Scenes"
                )
            config_entry = self.hass.config_entries.async_get_entry(registry_entry.config_entry_id)
            if config_entry is None or config_entry.domain != DOMAIN:
                _LOGGER.error(
                    "Animated Scene Switch %s has no resolvable config entry",
                    switch_entity_id,
                )
                raise IntegrationError(
                    f"Animated Scene Switch {switch_entity_id} has no resolvable config entry"
                )
            stored_name = config_entry.data.get(CONF_NAME)
            if not isinstance(stored_name, str) or not stored_name:
                _LOGGER.error(
                    "Animated Scene Switch %s has no configured scene name",
                    switch_entity_id,
                )
                raise IntegrationError(
                    f"Animated Scene Switch {switch_entity_id} has no configured scene name"
                )
            name = stored_name

        if name not in self.animations:
            _LOGGER.error("Tried to add a light to an animation that doesn't exist")
            raise IntegrationError(f"Animation {name} is not running")

        animation: Animation = self.animations[name]

        animation.add_lights(lights)
        active_lights = animation.get_active_lights()
        for light in lights:
            if light in active_lights:
                self._track_animation_light(animation, light)
        self.fire_animation_change(name, EVENT_STATE_UPDATED)

    async def remove_lights(self, data: dict[str, Any]) -> None:
        """Service handler to remove lights from animations and optionally restore."""
        async with self._mutation_lock:
            await self._remove_lights_unlocked(data)

    async def _remove_lights_unlocked(self, data: dict[str, Any]) -> None:
        """Remove lights while the caller holds the mutation lock."""
        config = REMOVE_LIGHTS_SERVICE_SCHEMA(dict(data))
        lights: list = config.get(CONF_LIGHTS)
        skip_restore: bool = config.get(CONF_SKIP_RESTORE)
        affected_animations: set[Animation] = set()
        updates: list = []
        for light in lights:
            if (pending := self._light_writes.get(light)) is not None:
                # The front operation is already running and can finish normally.
                running = pending.popleft()
                retained = []
                for operation in pending:
                    if operation.kind == "capture" or (
                        operation.kind == "restore" and not skip_restore
                    ):
                        retained.append(operation)
                    else:
                        operation.finish()
                pending.clear()
                pending.append(running)
                pending.extend(retained)
            tracked_animations = list(self._light_animations.get(light, []))
            owner = self.light_owner.get(light)
            if owner is not None and owner not in tracked_animations:
                tracked_animations.append(owner)
            for animation in tracked_animations:
                _LOGGER.info("Removing light '%s' from animation '%s'", light, animation.name)
                affected_animations.add(animation)
                animation.remove_light(light)
            self._light_animations.pop(light, None)
            if owner is not None:
                updates.append(self.release_light(owner, light, True, skip_restore, refresh=False))
            elif tracked_animations:
                self.states.pop(light, None)

        # Await each release in this task instead of gathering child tasks: the
        # lights are already removed above, so a caller cancelled at a gather
        # would skip their release and leak ownership, states and the listener.
        for update in updates:
            await update
        self.refresh_listener()
        for animation in affected_animations:
            if len(animation.get_active_lights()) == 0:
                await animation.stop()
            self.fire_animation_change(animation.name, EVENT_STATE_UPDATED)

    def store_state(self, light: str) -> None:
        """Store the current state of a light for later restoration."""
        if light in self.states:
            return
        snapshot = LightSnapshot(self.hass.states.get(light))
        self.states[light] = snapshot
        if self.is_light_write_pending(light):

            async def capture() -> None:
                """Read the actual state after any preceding scene or restore writes."""
                snapshot.state = self.hass.states.get(light)

            self.queue_light_operation(light, LightOperation(capture, "capture"))

    def store_states(self, lights: list) -> None:
        """Store the states for multiple lights and refresh the listener."""
        for light in lights:
            self.store_state(light)
        self.refresh_listener()

    def validate_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """Validate start service data against the START_SERVICE_SCHEMA.

        Raises IntegrationError if validation fails.
        """
        try:
            config = START_SERVICE_SCHEMA(normalize_scene_input(dict(data)))
        except vol.Invalid as err:
            _LOGGER.exception("Error with received configuration")
            raise IntegrationError("Service data did not match schema") from err
        return config

    def validate_stop(self, data: dict[str, Any]) -> dict[str, Any]:
        """Validate stop service data against the STOP_SERVICE_SCHEMA.

        Raises IntegrationError if validation fails.
        """
        try:
            config = STOP_SERVICE_SCHEMA(dict(data))
        except vol.Invalid as err:
            _LOGGER.exception("Error with received configuration")
            raise IntegrationError("Service data did not match schema") from err
        return config


def get_manager(hass: HomeAssistant) -> Animations | None:
    """Return the manager for this Home Assistant instance after domain setup."""
    return hass.data.get(DOMAIN)
