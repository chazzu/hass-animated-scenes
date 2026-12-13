"""The Animated Scenes integration."""

from functools import partial
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers.typing import ConfigType

from .animations import Animations, get_manager
from .const import CONF_ENTITY_TYPE, DOMAIN, ENTITY_ACTIVITY_SENSOR, ENTITY_SCENE
from .scene_config import (
    ADD_LIGHTS_TO_ANIMATION_SERVICE_SCHEMA,
    EXTRACT_COLORS_SERVICE_SCHEMA,
    REMOVE_LIGHTS_SERVICE_SCHEMA,
    START_SERVICE_SCHEMA,
    STOP_SERVICE_SCHEMA,
)
from .service import (
    add_lights_to_animation,
    extract_colors,
    remove_lights,
    start_animation,
    stop_animation,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, _: ConfigType) -> bool:
    """Set up the Animated Scenes integration.

    This registers the integration services (start/stop animations,
    add/remove lights, and extract colors from an image) and creates the
    shared Animations manager used by the platforms.

    Args:
        hass: The Home Assistant instance.
        _: The integration configuration (unused).

    Returns:
        True on successful setup.

    """
    manager = Animations(hass)
    hass.data[DOMAIN] = manager
    hass.services.async_register(
        DOMAIN,
        "start_animation",
        partial(start_animation, manager),
        schema=START_SERVICE_SCHEMA,  # type: ignore[arg-type, unused-ignore]
    )
    hass.services.async_register(
        DOMAIN,
        "stop_animation",
        partial(stop_animation, manager),
        schema=STOP_SERVICE_SCHEMA,  # type: ignore[arg-type, unused-ignore]
    )
    hass.services.async_register(
        DOMAIN,
        "remove_lights",
        partial(remove_lights, manager),
        schema=REMOVE_LIGHTS_SERVICE_SCHEMA,  # type: ignore[arg-type, unused-ignore]
    )
    hass.services.async_register(
        DOMAIN,
        "add_lights_to_animation",
        partial(add_lights_to_animation, manager),
        schema=ADD_LIGHTS_TO_ANIMATION_SERVICE_SCHEMA,  # type: ignore[arg-type, unused-ignore]
    )
    hass.services.async_register(
        DOMAIN,
        "extract_colors_from_image",
        extract_colors,
        schema=EXTRACT_COLORS_SERVICE_SCHEMA,  # type: ignore[arg-type, unused-ignore]
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry for the integration.

    Stores a copy of the entry data on the entry runtime data and forwards
    the config entry setup to the appropriate platform (switch for scene
    entities, sensor for activity sensors). Home Assistant always runs
    ``async_setup`` first, so the shared Animations manager already exists.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry to set up.

    Returns:
        True when the entry setup has been forwarded successfully.

    """
    entry.runtime_data = dict(entry.data)
    if entry.runtime_data.get(CONF_ENTITY_TYPE, ENTITY_SCENE) == ENTITY_SCENE:
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SWITCH])
    else:
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate legacy entries to persist their runtime entity type.

    Args:
        hass: Home Assistant instance managing the entry.
        entry: Config entry to migrate.

    Returns:
        True when the entry is supported and migration completed.

    """
    if entry.version > 2:
        return False
    data = dict(entry.data)
    data.setdefault(CONF_ENTITY_TYPE, ENTITY_SCENE)
    hass.config_entries.async_update_entry(entry, data=data, version=2)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and its platforms.

    Attempts to unload the platform(s) created for the provided config
    entry. The function determines which platform to unload based on the
    CONF_ENTITY_TYPE stored in the entry data.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry to unload.

    Returns:
        True if the platforms were unloaded successfully; False otherwise.

    """
    _LOGGER.info("Unloading: %s", entry.data)
    manager = get_manager(hass)
    unload_ok: bool = False
    entity_type = entry.data.get(CONF_ENTITY_TYPE, ENTITY_SCENE)
    if entity_type == ENTITY_SCENE:
        unload_ok = await hass.config_entries.async_unload_platforms(
            entry,
            [Platform.SWITCH],
        )
    if entity_type == ENTITY_ACTIVITY_SENSOR:
        unload_ok = await hass.config_entries.async_unload_platforms(
            entry,
            [Platform.SENSOR],
        )
    if unload_ok and manager and entity_type == ENTITY_SCENE:
        # Stop the name that was loaded; entry.data may already hold a renamed value.
        loaded_config = getattr(entry, "runtime_data", None) or entry.data
        name = loaded_config.get("name")
        if name is not None:
            await manager.stop_by_name(name)
    return unload_ok
