"""Service handlers for the Animated Scenes integration.

Service registration binds each handler to its Home Assistant instance's manager.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import cast

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
from homeassistant.exceptions import ServiceValidationError

from .animations import Animations
from .color_analysis import ColorAnalysisError, extract_colors_from_image
from .const import (
    CONF_COLORS,
    CONF_IMAGE_PATH,
    CONF_MIN_SATURATION,
    CONF_MIN_VALUE,
    CONF_NUM_COLORS,
    DEFAULT_MIN_SATURATION,
    DEFAULT_MIN_VALUE,
    DEFAULT_NUM_COLORS,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)


async def start_animation(manager: Animations, call: ServiceCall) -> None:
    """Start an animation using the provided service call data."""
    _LOGGER.info("Starting animated lights...")
    await manager.start(call.data)


async def stop_animation(manager: Animations, call: ServiceCall) -> None:
    """Stop an animation using the provided service call data."""
    _LOGGER.info("Stopping animated lights...")
    await manager.stop(call.data)


async def remove_lights(manager: Animations, call: ServiceCall) -> None:
    """Remove one or more lights from their animations."""
    _LOGGER.info("Removing lights from animations...")
    await manager.remove_lights(call.data)


async def add_lights_to_animation(manager: Animations, call: ServiceCall) -> None:
    """Add lights to an existing animation using the service data."""
    _LOGGER.info("Adding lights to animation...")
    await manager.add_lights_to_animation(call.data)


def resolve_image_path(hass: HomeAssistant, image_path: str) -> Path:
    """Resolve an image path relative to the Home Assistant config directory.

    Args:
        hass: Home Assistant instance whose config directory is the default root.
        image_path: Absolute path, ``~``-prefixed path, or path relative to
            the config directory.

    Returns:
        The resolved existing file path.

    Raises:
        ServiceValidationError: If the path does not exist or is not a file.
    """
    path = Path(image_path).expanduser()
    if not path.is_absolute():
        path = Path(hass.config.path(str(path)))
    try:
        path = path.resolve(strict=True)
    except OSError as err:
        raise ServiceValidationError(f"Image not found: {image_path}") from err
    if not path.is_file():
        raise ServiceValidationError(f"Image not found: {image_path}")
    return path


async def extract_colors(call: ServiceCall) -> ServiceResponse:
    """Extract Animated Scenes colors from an image on disk.

    Args:
        call: Service call containing ``image_path`` and optional extraction
            options.

    Returns:
        A mapping with ``colors`` in start-animation YAML form and ``count``.

    Raises:
        ServiceValidationError: If the image cannot be read or yields no colors.
    """
    image_path = resolve_image_path(call.hass, str(call.data[CONF_IMAGE_PATH]))
    num_colors = int(call.data.get(CONF_NUM_COLORS, DEFAULT_NUM_COLORS))
    min_value = int(call.data.get(CONF_MIN_VALUE, DEFAULT_MIN_VALUE))
    min_saturation = int(call.data.get(CONF_MIN_SATURATION, DEFAULT_MIN_SATURATION))
    try:
        colors = await call.hass.async_add_executor_job(
            extract_colors_from_image,
            image_path,
            num_colors,
            min_value,
            min_saturation,
        )
    except ColorAnalysisError as err:
        raise ServiceValidationError(str(err)) from err
    _LOGGER.info("Extracted %s colors from %s", len(colors), image_path)
    return cast("ServiceResponse", {CONF_COLORS: colors, "count": len(colors)})
