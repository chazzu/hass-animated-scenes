"""Switch platform for the Animated Scenes integration.

This module provides a switch entity that represents an animated scene
so that scenes can be managed from the Home Assistant UI or via YAML
imports. The switch delegates start/stop operations to the runtime
manager.
"""

import copy
import logging
from typing import Any

from homeassistant.components.switch import ENTITY_ID_FORMAT, SwitchEntity
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import CONF_BRIGHTNESS, CONF_ICON, CONF_LIGHTS, CONF_NAME, MATCH_ALL
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import slugify
import voluptuous as vol

from .animations import get_manager
from .const import (
    COLOR_SELECTOR_RGB_UI,
    CONF_ANIMATE_BRIGHTNESS,
    CONF_ANIMATE_COLOR,
    CONF_CHANGE_AMOUNT,
    CONF_CHANGE_FREQUENCY,
    CONF_CHANGE_SEQUENCE,
    CONF_COLOR_RGB_DICT,
    CONF_COLOR_SELECTOR_MODE,
    CONF_COLORS,
    CONF_IGNORE_OFF,
    CONF_INCLUDE_OFF,
    CONF_PLATFORM,
    CONF_PRIORITY,
    CONF_RESTORE,
    CONF_RESTORE_POWER,
    CONF_TRANSITION,
    DOMAIN,
    EVENT_NAME_CHANGE,
    EVENT_STATE_STARTED,
    EVENT_STATE_STOPPED,
    INTEGRATION_NAME,
)
from .entity import integration_device_info
from .scene_config import (
    START_SERVICE_CONFIG,
    apply_include_off_alias,
    build_colors_from_rgb_dict,
    runtime_scene_config,
    scene_name_exists,
    validate_start_service_weights,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

EXTRA_STATE_ATTRIBUTE_KEYS = (
    CONF_PRIORITY,
    CONF_CHANGE_FREQUENCY,
    CONF_TRANSITION,
    CONF_CHANGE_AMOUNT,
    CONF_BRIGHTNESS,
    CONF_CHANGE_SEQUENCE,
    CONF_ANIMATE_BRIGHTNESS,
    CONF_ANIMATE_COLOR,
    CONF_INCLUDE_OFF,
    CONF_RESTORE,
    CONF_RESTORE_POWER,
    CONF_LIGHTS,
    CONF_COLORS,
)

PLATFORM_SCHEMA_PART = vol.Schema(
    {
        vol.Required(CONF_PLATFORM): DOMAIN,
    }
)

PLATFORM_SCHEMA = vol.All(
    apply_include_off_alias,
    PLATFORM_SCHEMA_PART.extend(START_SERVICE_CONFIG),
    validate_start_service_weights,
)


def _yaml_scene_already_imported(hass: HomeAssistant, name: str | None) -> bool:
    """Return whether a legacy YAML scene already has a config entry.

    An imported entry records its YAML name as its unique id, so it still
    matches after the scene is renamed in the UI. Older imported entries kept
    the YAML name as their title until a rename, and any scene entry using the
    name blocks the import as a duplicate.

    Args:
        hass: Home Assistant instance containing config entries.
        name: Scene name from the YAML configuration.

    Returns:
        True when the scene must not be imported again.

    """
    if name is None:
        return False
    return scene_name_exists(hass, name) or any(
        name in (entry.unique_id, entry.title)
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    _: AddEntitiesCallback,
    __: DiscoveryInfoType | None = None,
) -> None:
    """Set up the platform from legacy YAML configuration.

    This will create a config flow entry to import the YAML configuration
    into the UI-driven config entries system if the scene is not already
    registered.
    """
    name = config.get(CONF_NAME, None)
    already_imported = _yaml_scene_already_imported(hass, name)
    _LOGGER.debug(
        "[async_setup_platform] config name: %s, already imported: %s",
        name,
        already_imported,
    )
    async_create_issue(
        hass,
        DOMAIN,
        f"deprecated_yaml_{DOMAIN}",
        is_fixable=False,
        is_persistent=False,
        issue_domain=DOMAIN,
        severity=IssueSeverity.WARNING,
        translation_key="deprecated_yaml",
        translation_placeholders={
            "domain": DOMAIN,
            "integration_title": INTEGRATION_NAME,
        },
    )
    if not already_imported:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data=config,
            )
        )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Animated Scene switch for a config entry.

    Instantiate and register the `AnimatedSceneSwitch` entity for the
    provided config entry.
    """
    config = config_entry.runtime_data
    unique_id: str = config_entry.entry_id
    async_add_entities([AnimatedSceneSwitch(hass, config, unique_id)])


class AnimatedSceneSwitch(SwitchEntity):
    """Switch entity representing a single animated scene.

    The switch exposes the scene configuration as attributes and forwards
    turn_on/turn_off operations to the runtime manager.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})
    # Animation start/stop events drive every state change, so polling is unneeded.
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, config: ConfigType, unique_id: str) -> None:
        """Initialize the AnimatedSceneSwitch entity.

        Store the provided configuration and prepare derived animation fields
        immediately so the entity can be turned on as soon as Home Assistant
        adds it.
        """
        _LOGGER.debug("[AnimatedSceneSwitch init] config: %s", config)
        self.hass: HomeAssistant = hass
        self._config = config
        self._attr_name: str = config[CONF_NAME]
        self._attr_icon: str = config[CONF_ICON]
        self._attr_is_on: bool = False
        self.entity_id = ENTITY_ID_FORMAT.format(slugify(f"{DOMAIN}_{self._attr_name}"))
        self._attr_unique_id: str = unique_id
        self._animation_config: dict[str, Any] = self._build_animation_config()

    def _build_animation_config(self) -> dict[str, Any]:
        """Build runtime animation configuration from config-entry data.

        Returns:
            A deep-copied service configuration with entity-only metadata and
            UI-only color selector fields removed.

        """
        animation_config = copy.deepcopy(self._config)
        if animation_config.get(CONF_COLOR_SELECTOR_MODE, None) == COLOR_SELECTOR_RGB_UI:
            animation_config[CONF_COLORS] = build_colors_from_rgb_dict(
                animation_config.get(CONF_COLOR_RGB_DICT, {})
            )
        return runtime_scene_config(animation_config)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the switch's extra state attributes.

        The attributes expose the animation configuration options for
        inspection in the UI.
        """
        attributes = {
            key: (
                self._animation_config[key]
                if key in self._animation_config
                else self._config.get(key)
            )
            for key in EXTRA_STATE_ATTRIBUTE_KEYS
        }
        # Keep the previous attribute name so templates keep working.
        attributes[CONF_IGNORE_OFF] = attributes[CONF_INCLUDE_OFF]
        return attributes

    @property
    def is_on(self) -> bool:
        """Return whether the animated scene is currently active.

        Returns:
            True when the switch has observed a start event or was turned on
            locally; false after a stop event or local turn-off.

        """
        return self._attr_is_on

    @property
    def device_info(self) -> DeviceInfo:
        """Return integration device metadata for this switch.

        Returns:
            A device registry payload grouping Animated Scenes entities under
            one integration device.

        """
        return integration_device_info()

    async def async_added_to_hass(self) -> None:
        """Subscribe the switch to animation lifecycle events.

        Also syncs the on/off state with a scene already running under this
        name, such as one started by a service before this entry was set up.

        Returns:
            None. The listener removal callback is registered with Home
            Assistant so it is cleaned up automatically when the entity unloads.

        """
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_NAME_CHANGE, self._handle_animation_event)
        )
        manager = get_manager(self.hass)
        self._attr_is_on = manager is not None and self._attr_name in manager.animations

    @callback
    def _handle_animation_event(self, event: Event) -> None:
        """Update switch state when this scene starts or stops.

        Args:
            event: Home Assistant event containing the animation name and
                lifecycle state.

        Returns:
            None. Unrelated animation events are ignored.

        """
        if event.data.get("animation") != self._attr_name:
            return
        state = event.data.get("state")
        if state == EVENT_STATE_STARTED:
            self._attr_is_on = True
        elif state == EVENT_STATE_STOPPED:
            self._attr_is_on = False
        else:
            return
        self.async_write_ha_state()

    async def async_turn_on(self, **_: Any) -> None:
        """Turn the switch on and start the corresponding animation.

        If the switch is already on this is a no-op.

        Raises:
            IntegrationError: If the stored scene config cannot start; the error
                propagates from the manager's start call and the switch stays off.

        """
        if not self._attr_is_on:
            manager = get_manager(self.hass)
            if manager:
                # A start failure propagates so callers and traces see it; the
                # switch was off before this call and stays off.
                await manager.start(self._animation_config)
                self._attr_is_on = self._attr_name in manager.animations
            else:
                _LOGGER.warning(
                    "[async_turn_on] Animations manager is not initialized; ignoring turn on"
                )

    async def async_turn_off(self, **_: Any) -> None:
        """Turn the switch off and stop the corresponding animation."""
        self._attr_is_on = False
        manager = get_manager(self.hass)
        if manager:
            await manager.stop({"name": self._attr_name})
