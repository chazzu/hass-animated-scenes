"""Config flow for the Animated Scenes integration.

This module implements the config and options flows used by Home
Assistant to configure Animated Scenes. It includes small helper
functions used to parse and validate user input from the UI.
"""

import copy
from functools import partial
import logging
from typing import Any

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    SOURCE_IMPORT,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_BRIGHTNESS, CONF_ICON, CONF_LIGHTS, CONF_NAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
import homeassistant.helpers.config_validation as cv
from homeassistant.util import uuid
import voluptuous as vol

from .animations import get_manager
from .color_analysis import ColorAnalysisError, extract_colors_from_image, extracted_color_summary
from .const import (
    ABORT_ACTIVITY_SENSOR_EXISTS,
    ABORT_ACTIVITY_SENSOR_NO_OPTIONS,
    ABORT_IMPORT_INVALID,
    ABORT_IMPORT_SCENE_NAME_EXISTS,
    BRIGHTNESS_MAX,
    BRIGHTNESS_MIN,
    COLOR_SELECTOR_IMAGE,
    COLOR_SELECTOR_RGB_UI,
    COLOR_SELECTOR_YAML,
    COMPONENT_COLOR_CONFIG_URL,
    CONF_ANIMATE_BRIGHTNESS,
    CONF_ANIMATE_COLOR,
    CONF_CHANGE_AMOUNT,
    CONF_CHANGE_FREQUENCY,
    CONF_CHANGE_SEQUENCE,
    CONF_COLOR,
    CONF_COLOR_ADD_COLOR,
    CONF_COLOR_DELETE_COLOR,
    CONF_COLOR_NEARBY_COLORS,
    CONF_COLOR_ONE_CHANGE_PER_TICK,
    CONF_COLOR_RGB_DICT,
    CONF_COLOR_SELECTOR_MODE,
    CONF_COLOR_WEIGHT,
    CONF_COLORS,
    CONF_ENTITY_TYPE,
    CONF_IMAGE_FILE,
    CONF_INCLUDE_OFF,
    CONF_MIN_SATURATION,
    CONF_MIN_VALUE,
    CONF_NUM_COLORS,
    CONF_PRIORITY,
    CONF_RESTORE,
    CONF_RESTORE_POWER,
    CONF_TRANSITION,
    DEFAULT_ANIMATE_BRIGHTNESS,
    DEFAULT_ANIMATE_COLOR,
    DEFAULT_BRIGHTNESS,
    DEFAULT_CHANGE_AMOUNT,
    DEFAULT_CHANGE_FREQUENCY,
    DEFAULT_CHANGE_SEQUENCE,
    DEFAULT_COLOR_ADD_COLOR,
    DEFAULT_COLOR_DELETE_COLOR,
    DEFAULT_COLOR_NEARBY_COLORS,
    DEFAULT_COLOR_ONE_CHANGE_PER_TICK,
    DEFAULT_COLOR_WEIGHT,
    DEFAULT_ICON,
    DEFAULT_MIN_SATURATION,
    DEFAULT_MIN_VALUE,
    DEFAULT_NUM_COLORS,
    DEFAULT_PRIORITY,
    DEFAULT_RESTORE,
    DEFAULT_RESTORE_POWER,
    DEFAULT_TRANSITION,
    DOMAIN,
    ENTITY_ACTIVITY_SENSOR,
    ENTITY_SCENE,
    ERROR_BRIGHTNESS_NOT_INT_OR_RANGE,
    ERROR_COLORS_IS_BLANK,
    ERROR_COLORS_MALFORMED,
    ERROR_IMAGE_ANALYSIS_FAILED,
    ERROR_SCENE_NAME_BLANK,
    ERROR_SCENE_NAME_EXISTS,
    NUM_COLORS_MAX,
    NUM_COLORS_MIN,
    PRIORITY_MAX,
    PRIORITY_MIN,
)
from .scene_config import (
    SCENE_DEFAULTS,
    build_colors_from_rgb_dict,
    clean_color_rgb_dict,
    is_int_or_list,
    list_or_int_to_str,
    normalize_scene_input,
    resolve_include_off,
    runtime_scene_config,
    scene_name_exists,
    validate_start_service_data,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)
COLOR_SELECTOR_OPTION_LIST = [
    selector.SelectOptionDict(label="Use RGB Selectors", value=COLOR_SELECTOR_RGB_UI),
    selector.SelectOptionDict(label="Configure via YAML", value=COLOR_SELECTOR_YAML),
    selector.SelectOptionDict(label="Extract colors from an image", value=COLOR_SELECTOR_IMAGE),
]
IMAGE_COLOR_DEFAULTS = {
    CONF_NUM_COLORS: DEFAULT_NUM_COLORS,
    CONF_MIN_VALUE: DEFAULT_MIN_VALUE,
    CONF_MIN_SATURATION: DEFAULT_MIN_SATURATION,
}
RGB_UI_COLOR_DEFAULTS = {
    CONF_BRIGHTNESS: DEFAULT_BRIGHTNESS,
    CONF_COLOR_NEARBY_COLORS: DEFAULT_COLOR_NEARBY_COLORS,
    CONF_COLOR_ONE_CHANGE_PER_TICK: DEFAULT_COLOR_ONE_CHANGE_PER_TICK,
    CONF_COLOR_WEIGHT: DEFAULT_COLOR_WEIGHT,
    CONF_COLOR_ADD_COLOR: DEFAULT_COLOR_ADD_COLOR,
    CONF_COLOR_DELETE_COLOR: DEFAULT_COLOR_DELETE_COLOR,
}


def _validate_yaml_runtime_data(data: dict[str, Any]) -> None:
    """Validate YAML color data using runtime fields only.

    Args:
        data: Scene configuration that may include config-flow-only fields.

    Raises:
        vol.Invalid: If the runtime service schema rejects the color data.

    """
    validate_start_service_data(runtime_scene_config(data))


def _validate_color_yaml_data(data: dict[str, Any]) -> str | None:
    """Return a color YAML validation error key, or None when valid.

    Args:
        data: Scene configuration containing YAML color data.

    Returns:
        Translation key for the validation error, or None when valid.

    """
    if data.get(CONF_COLORS) in (None, {}, []):
        return ERROR_COLORS_IS_BLANK
    if not isinstance(data.get(CONF_COLORS), list):
        return ERROR_COLORS_MALFORMED
    try:
        _validate_yaml_runtime_data(data)
    except vol.Invalid as err:
        _LOGGER.debug("Invalid YAML color payload: %s", err)
        return ERROR_COLORS_MALFORMED
    return None


def _validate_rgb_ui_runtime_data(data: dict[str, Any]) -> str | None:
    """Validate a completed RGB UI color dictionary through the runtime schema.

    Args:
        data: Completed scene configuration containing cleaned RGB UI colors.

    Returns:
        The malformed-colors error key when runtime validation fails, otherwise None.

    """
    runtime_data = dict(data)
    runtime_data[CONF_COLORS] = build_colors_from_rgb_dict(
        runtime_data.get(CONF_COLOR_RGB_DICT, {})
    )
    try:
        _validate_yaml_runtime_data(normalize_scene_input(runtime_data))
    except vol.Invalid as err:
        _LOGGER.debug("Invalid RGB UI color payload: %s", err)
        return ERROR_COLORS_MALFORMED
    return None


def _schema_default(
    user_input: dict[str, Any],
    default_dict: dict[str, Any],
    key: str,
    fallback_default: Any = None,
) -> Any:
    """Return a schema default from user input, stored defaults, or fallback."""
    return user_input.get(key, default_dict.get(key, fallback_default))


def _normalize_rgb_ui_color_input(color_data: dict[str, Any]) -> str | None:
    """Normalize submitted RGB UI color data.

    Args:
        color_data: Submitted color configuration data to validate and update.

    Returns:
        The translation key for the validation error, or ``None`` when valid.

    """
    if color_data.get(CONF_COLOR) is None:
        return ERROR_COLORS_IS_BLANK
    try:
        color_weight = round(color_data.get(CONF_COLOR_WEIGHT, DEFAULT_COLOR_WEIGHT))
        nearby_colors = round(color_data.get(CONF_COLOR_NEARBY_COLORS, DEFAULT_COLOR_NEARBY_COLORS))
    except ValueError, OverflowError:
        # NumberSelector range checks let NaN through, and round() rejects it.
        _LOGGER.debug(
            "Rejecting non-finite color weight %s or nearby colors %s",
            color_data.get(CONF_COLOR_WEIGHT),
            color_data.get(CONF_COLOR_NEARBY_COLORS),
        )
        return ERROR_COLORS_MALFORMED
    _LOGGER.debug(
        "Checking Brightness: %s, type: %s",
        color_data.get(CONF_BRIGHTNESS),
        type(color_data.get(CONF_BRIGHTNESS)),
    )
    brightness_check, brightness_value = is_int_or_list(
        color_data.get(CONF_BRIGHTNESS),
        BRIGHTNESS_MIN,
        BRIGHTNESS_MAX,
    )
    if not brightness_check:
        return ERROR_BRIGHTNESS_NOT_INT_OR_RANGE
    if brightness_value is None:
        brightness_value = DEFAULT_BRIGHTNESS
    color_data[CONF_BRIGHTNESS] = brightness_value
    color_data[CONF_COLOR_WEIGHT] = color_weight
    color_data[CONF_COLOR_NEARBY_COLORS] = nearby_colors
    for key, value in RGB_UI_COLOR_DEFAULTS.items():
        color_data.setdefault(key, value)
    return None


def _build_schema(
    user_input: dict[str, Any] | None,
    default_dict: dict[str, Any],
    options_flow: bool = False,
) -> vol.Schema:
    """Build a schema using the default_dict as a backup."""
    if user_input is None:
        user_input = {}
    default = partial(_schema_default, user_input, default_dict)

    build_schema = vol.Schema(
        {
            vol.Required(
                CONF_NAME,
                default=default(CONF_NAME),
            ): selector.TextSelector(selector.TextSelectorConfig()),
        }
    )
    if not options_flow:
        build_schema = build_schema.extend(
            {
                vol.Optional(
                    CONF_ICON,
                    default=default(CONF_ICON, DEFAULT_ICON),
                ): selector.IconSelector(selector.IconSelectorConfig()),
            }
        )
    build_schema = build_schema.extend(
        {
            vol.Optional(
                CONF_PRIORITY,
                default=default(CONF_PRIORITY, DEFAULT_PRIORITY),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=PRIORITY_MIN,
                    max=PRIORITY_MAX,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_CHANGE_FREQUENCY,
                default=list_or_int_to_str(
                    default(CONF_CHANGE_FREQUENCY, DEFAULT_CHANGE_FREQUENCY)
                ),
            ): selector.TextSelector(selector.TextSelectorConfig()),
            vol.Optional(
                CONF_TRANSITION,
                default=list_or_int_to_str(default(CONF_TRANSITION, DEFAULT_TRANSITION)),
            ): selector.TextSelector(selector.TextSelectorConfig()),
            vol.Optional(
                CONF_CHANGE_AMOUNT,
                default=list_or_int_to_str(default(CONF_CHANGE_AMOUNT, DEFAULT_CHANGE_AMOUNT)),
            ): selector.TextSelector(selector.TextSelectorConfig()),
            vol.Optional(
                CONF_BRIGHTNESS,
                default=list_or_int_to_str(default(CONF_BRIGHTNESS, DEFAULT_BRIGHTNESS)),
            ): selector.TextSelector(selector.TextSelectorConfig()),
            vol.Optional(
                CONF_CHANGE_SEQUENCE,
                default=default(CONF_CHANGE_SEQUENCE, DEFAULT_CHANGE_SEQUENCE),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Optional(
                CONF_ANIMATE_BRIGHTNESS,
                default=default(CONF_ANIMATE_BRIGHTNESS, DEFAULT_ANIMATE_BRIGHTNESS),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Optional(
                CONF_ANIMATE_COLOR,
                default=default(CONF_ANIMATE_COLOR, DEFAULT_ANIMATE_COLOR),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Optional(
                CONF_INCLUDE_OFF,
                default=default(CONF_INCLUDE_OFF, resolve_include_off(default_dict)),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Optional(
                CONF_RESTORE,
                default=default(CONF_RESTORE, DEFAULT_RESTORE),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Optional(
                CONF_RESTORE_POWER,
                default=default(CONF_RESTORE_POWER, DEFAULT_RESTORE_POWER),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Required(CONF_LIGHTS, default=default(CONF_LIGHTS, [])): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=[Platform.LIGHT], multiple=True),
            ),
        }
    )

    return build_schema.extend(
        {
            vol.Required(
                CONF_COLOR_SELECTOR_MODE,
                default=default(CONF_COLOR_SELECTOR_MODE, ""),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=COLOR_SELECTOR_OPTION_LIST,
                    multiple=False,
                    custom_value=False,
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        }
    )


def _build_color_yaml_schema(
    user_input: dict[str, Any] | None, default_dict: dict[str, Any]
) -> vol.Schema:
    """Build a color YAML schema using the default_dict as a backup."""
    if user_input is None:
        user_input = {}
    default = partial(_schema_default, user_input, default_dict)

    build_schema = vol.Schema({})

    colors_default = default(CONF_COLORS)
    if colors_default is None or colors_default == {}:
        build_schema = build_schema.extend(
            {
                vol.Required(CONF_COLORS): selector.ObjectSelector(),
            }
        )
    else:
        build_schema = build_schema.extend(
            {
                vol.Required(CONF_COLORS, default=colors_default): selector.ObjectSelector(),
            }
        )

    return build_schema


def _build_color_rgb_ui_schema(
    user_input: dict[str, Any] | None,
    default_dict: dict[str, Any],
    options_flow: bool = False,
    is_last_color: bool = False,
) -> vol.Schema:
    """Build a color RGB UI schema using the default_dict as a backup."""
    if user_input is None:
        user_input = {}
    default = partial(_schema_default, user_input, default_dict)

    color_default = default(CONF_COLOR)
    color_key = (
        vol.Required(CONF_COLOR, default=color_default)
        if color_default is not None
        else vol.Required(CONF_COLOR)
    )
    build_schema = vol.Schema(
        {
            color_key: selector.ColorRGBSelector(selector.ColorRGBSelectorConfig()),
            vol.Optional(
                CONF_BRIGHTNESS,
                default=list_or_int_to_str(default(CONF_BRIGHTNESS, DEFAULT_BRIGHTNESS)),
            ): selector.TextSelector(selector.TextSelectorConfig()),
            vol.Optional(
                CONF_COLOR_WEIGHT,
                default=default(CONF_COLOR_WEIGHT, DEFAULT_COLOR_WEIGHT),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=255,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_COLOR_ONE_CHANGE_PER_TICK,
                default=default(CONF_COLOR_ONE_CHANGE_PER_TICK, DEFAULT_COLOR_ONE_CHANGE_PER_TICK),
            ): selector.BooleanSelector(selector.BooleanSelectorConfig()),
            vol.Optional(
                CONF_COLOR_NEARBY_COLORS,
                default=default(CONF_COLOR_NEARBY_COLORS, DEFAULT_COLOR_NEARBY_COLORS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=10,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
    )
    if not options_flow or is_last_color:
        build_schema = build_schema.extend(
            {
                vol.Optional(
                    CONF_COLOR_ADD_COLOR,
                    default=default(CONF_COLOR_ADD_COLOR, DEFAULT_COLOR_ADD_COLOR),
                ): cv.boolean,
            }
        )

    if options_flow:
        build_schema = build_schema.extend(
            {
                vol.Required(
                    CONF_COLOR_DELETE_COLOR,
                    default=default(CONF_COLOR_DELETE_COLOR, DEFAULT_COLOR_DELETE_COLOR),
                ): cv.boolean,
            }
        )

    return build_schema


def _build_color_image_schema(
    user_input: dict[str, Any] | None, default_dict: dict[str, Any]
) -> vol.Schema:
    """Build the extract-from-image schema using default_dict as a backup.

    Args:
        user_input: Values submitted on the current form, if any.
        default_dict: Stored defaults used when a key is missing from user input.

    Returns:
        The voluptuous schema for the image color step.
    """
    if user_input is None:
        user_input = {}
    default = partial(_schema_default, user_input, default_dict)
    return vol.Schema(
        {
            vol.Required(CONF_IMAGE_FILE): selector.FileSelector(
                selector.FileSelectorConfig(accept="image/*")
            ),
            vol.Optional(
                CONF_NUM_COLORS,
                default=default(CONF_NUM_COLORS, DEFAULT_NUM_COLORS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=NUM_COLORS_MIN,
                    max=NUM_COLORS_MAX,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_MIN_VALUE,
                default=default(CONF_MIN_VALUE, DEFAULT_MIN_VALUE),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_MIN_SATURATION,
                default=default(CONF_MIN_SATURATION, DEFAULT_MIN_SATURATION),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
    )


def _extract_colors_from_upload(
    hass: HomeAssistant,
    file_id: str,
    num_colors: int,
    min_value: int,
    min_saturation: int,
) -> list[dict[str, Any]]:
    """Extract scene colors from a config-flow uploaded image.

    Args:
        hass: Home Assistant instance that holds the uploaded file.
        file_id: Temporary file upload identifier from FileSelector.
        num_colors: Maximum number of colors to keep.
        min_value: Minimum HSV value (0-100) a color must have.
        min_saturation: Minimum HSV saturation (0-100) a color must have.

    Returns:
        Color mappings in the YAML format used by Animated Scenes.

    Raises:
        ColorAnalysisError: If the image cannot be analyzed.
        ValueError: If the uploaded file id is missing.
        OSError: If the uploaded file cannot be read.
    """
    with process_uploaded_file(hass, file_id) as path:
        return extract_colors_from_image(
            path,
            num_colors=num_colors,
            min_value=min_value,
            min_saturation=min_saturation,
        )


def _color_yaml_placeholders(extracted_summary: str) -> dict[str, str]:
    """Return description placeholders for the YAML color step.

    Args:
        extracted_summary: Extra markdown appended after a successful image extract.

    Returns:
        Placeholder mapping for the color YAML form description.
    """
    return {
        "component_color_config_url": COMPONENT_COLOR_CONFIG_URL,
        "extracted_summary": extracted_summary,
    }


async def _async_extract_uploaded_colors(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Extract scene colors from a submitted image-step payload.

    Args:
        hass: Home Assistant instance that holds the uploaded file.
        user_input: Image-step values including the uploaded file id.

    Returns:
        A tuple of ``(colors, error_key)``. ``colors`` is set on success;
        ``error_key`` is set when extraction fails.
    """
    try:
        colors = await hass.async_add_executor_job(
            _extract_colors_from_upload,
            hass,
            user_input[CONF_IMAGE_FILE],
            _round_image_option(user_input.get(CONF_NUM_COLORS), DEFAULT_NUM_COLORS),
            _round_image_option(user_input.get(CONF_MIN_VALUE), DEFAULT_MIN_VALUE),
            _round_image_option(user_input.get(CONF_MIN_SATURATION), DEFAULT_MIN_SATURATION),
        )
    except ColorAnalysisError as err:
        _LOGGER.debug("Image color extraction failed: %s", err)
        return None, err.reason
    except (OSError, ValueError) as err:
        _LOGGER.debug("Image color extraction failed: %s", err)
        return None, ERROR_IMAGE_ANALYSIS_FAILED
    return colors, None


def _round_image_option(value: Any, fallback: int) -> int:
    """Return a rounded integer for a NumberSelector value.

    Args:
        value: Submitted selector value.
        fallback: Value to use when ``value`` is missing.

    Returns:
        The rounded integer, or ``fallback`` when rounding fails.
    """
    if value is None:
        return fallback
    try:
        return round(value)
    except TypeError, ValueError, OverflowError:
        return fallback


class AnimatedScenesConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial configuration flow for Animated Scenes.

    This class implements the steps shown to the user when creating an
    instance of the integration via the UI or importing YAML.
    """

    VERSION = 2

    def __init__(self) -> None:
        """Initialize."""
        self._data: dict[str, Any] = {}
        self._data[CONF_COLOR_RGB_DICT] = {}
        self._data[CONF_COLORS] = {}
        self._entry = None
        self._extracted_summary = ""

    def _activity_sensor_exists(self) -> bool:
        """Return whether an activity sensor config entry already exists.

        Returns:
            True when any Animated Scenes entry is an activity sensor.

        """
        return any(
            entry.data.get(CONF_ENTITY_TYPE, ENTITY_SCENE) == ENTITY_ACTIVITY_SENSOR
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step.

        Presents a menu to choose between creating an activity sensor or
        a scene entry, depending on whether an activity sensor already
        exists.
        """
        if self._activity_sensor_exists():
            return await self.async_step_scene(user_input=user_input)
        return self.async_show_menu(
            step_id="user",
            menu_options=["activity_sensor", "scene"],
        )

    async def async_step_activity_sensor(self, _: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create an activity sensor config entry immediately."""
        if self._activity_sensor_exists():
            return self.async_abort(reason=ABORT_ACTIVITY_SENSOR_EXISTS)
        self._data.update({CONF_NAME: "Activity Sensor", CONF_ENTITY_TYPE: ENTITY_ACTIVITY_SENSOR})
        return self.async_create_entry(title="Activity Sensor", data=self._data)

    async def async_step_scene(
        self, user_input: dict[str, Any] | None = None, yaml_import: bool = False
    ) -> ConfigFlowResult:
        """Handle the scene creation step.

        Validates and normalizes user input before continuing to color
        configuration steps or creating the config entry.
        """
        errors: dict[str, Any] = {}

        # Defaults
        defaults = {CONF_ICON: DEFAULT_ICON, **SCENE_DEFAULTS}

        if user_input is not None:
            self._data.update(user_input)
            self._data[CONF_NAME] = str(self._data[CONF_NAME]).strip()
            self._data.update({CONF_ENTITY_TYPE: ENTITY_SCENE})
            if not self._data[CONF_NAME]:
                errors["base"] = ERROR_SCENE_NAME_BLANK
            elif scene_name_exists(self.hass, self._data[CONF_NAME]):
                errors["base"] = ERROR_SCENE_NAME_EXISTS
            else:
                try:
                    self._data = normalize_scene_input(self._data)
                except vol.Invalid as err:
                    errors["base"] = str(err)
            for k, v in defaults.items():
                self._data.setdefault(k, v)
            if yaml_import:
                return self._async_finish_import(errors)
            if not errors:
                return await self._async_next_color_step()

        return self.async_show_form(
            step_id="scene",
            data_schema=_build_schema(user_input, defaults),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
        )

    async def _async_next_color_step(self) -> ConfigFlowResult:
        """Continue to the color step selected on the scene form.

        Returns:
            The next config-flow result for RGB UI, YAML, or image extraction.
        """
        mode = self._data.get(CONF_COLOR_SELECTOR_MODE, COLOR_SELECTOR_RGB_UI)
        if mode == COLOR_SELECTOR_RGB_UI:
            return await self.async_step_color_rgb_ui()
        if mode == COLOR_SELECTOR_IMAGE:
            return await self.async_step_color_image()
        return await self.async_step_color_yaml()

    async def async_step_color_image(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Extract scene colors from an uploaded image, then review them as YAML.

        Args:
            user_input: Submitted image and extraction options, if any.

        Returns:
            The next config-flow result for the image form or YAML review.
        """
        errors: dict[str, Any] = {}
        if user_input is not None:
            colors, error = await _async_extract_uploaded_colors(self.hass, user_input)
            if error or colors is None:
                errors["base"] = error or ERROR_IMAGE_ANALYSIS_FAILED
            else:
                self._data[CONF_COLORS] = colors
                self._data[CONF_COLOR_RGB_DICT] = {}
                self._data[CONF_COLOR_SELECTOR_MODE] = COLOR_SELECTOR_YAML
                self._extracted_summary = extracted_color_summary(colors)
                return await self.async_step_color_yaml()
        return self.async_show_form(
            step_id="color_image",
            data_schema=_build_color_image_schema(user_input, IMAGE_COLOR_DEFAULTS),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
        )

    async def async_step_color_yaml(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle color configuration when the user chooses YAML input.

        Args:
            user_input: Submitted YAML color configuration, if any.

        Returns:
            The next config-flow result for validation, form display, or entry creation.

        """
        errors: dict[str, Any] = {}

        if user_input is not None:
            self._data.update(user_input)
            if error := _validate_color_yaml_data(self._data):
                errors["base"] = error
            if not errors and scene_name_exists(self.hass, self._data[CONF_NAME]):
                errors["base"] = ERROR_SCENE_NAME_EXISTS
            if not errors:
                return self.async_create_entry(title=self._data[CONF_NAME], data=self._data)
        return self.async_show_form(
            step_id="color_yaml",
            data_schema=_build_color_yaml_schema(user_input, self._data),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
            description_placeholders=_color_yaml_placeholders(self._extracted_summary),
        )

    async def async_step_color_rgb_ui(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle color configuration when the user uses the RGB UI selectors."""
        errors: dict[str, Any] = {}

        if user_input is not None:
            if error := _normalize_rgb_ui_color_input(user_input):
                errors["base"] = error
            if not errors:
                color_uuid = uuid.random_uuid_hex()
                color_rgb_dict = {
                    **self._data.get(CONF_COLOR_RGB_DICT, {}),
                    color_uuid: user_input,
                }
                if user_input.get(CONF_COLOR_ADD_COLOR, False):
                    self._data[CONF_COLOR_RGB_DICT] = color_rgb_dict
                    return await self.async_step_color_rgb_ui()
                # Commit only after validation so a rejected color is not kept on retry.
                candidate_data = {
                    **self._data,
                    CONF_COLOR_RGB_DICT: clean_color_rgb_dict(color_rgb_dict),
                }
                if error := _validate_rgb_ui_runtime_data(candidate_data):
                    errors["base"] = error
                elif scene_name_exists(self.hass, self._data[CONF_NAME]):
                    errors["base"] = ERROR_SCENE_NAME_EXISTS
                else:
                    self._data = candidate_data
                    return self.async_create_entry(title=self._data[CONF_NAME], data=self._data)

        return self.async_show_form(
            step_id="color_rgb_ui",
            data_schema=_build_color_rgb_ui_schema(user_input, RGB_UI_COLOR_DEFAULTS),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
            description_placeholders={
                "color_count": str(len(self._data.get(CONF_COLOR_RGB_DICT, {})) + 1),
            },
        )

    def _async_finish_import(self, errors: dict[str, Any]) -> ConfigFlowResult:
        """Create the imported scene entry, or abort when it cannot be imported.

        Import flows have no user to answer a form, so every validation error
        ends the flow with a logged abort instead of leaving it pending.

        Args:
            errors: Validation errors from the scene step, keyed by ``base``.

        Returns:
            The created entry, or an abort result naming why the import failed.

        """
        name = self._data.get(CONF_NAME)
        if (error := errors.get("base")) == ERROR_SCENE_NAME_EXISTS:
            _LOGGER.warning(
                "Not importing YAML animated scene %s: a scene with this name already exists",
                name,
            )
            return self.async_abort(reason=ABORT_IMPORT_SCENE_NAME_EXISTS)
        if error:
            _LOGGER.warning("Not importing YAML animated scene %s: %s", name, error)
            return self.async_abort(reason=ABORT_IMPORT_INVALID)
        self._data.update({CONF_COLOR_SELECTOR_MODE: COLOR_SELECTOR_YAML})
        return self.async_create_entry(title=self._data[CONF_NAME], data=self._data)

    async def async_step_import(
        self, import_config: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import a config entry from configuration.yaml.

        Args:
            import_config: Legacy YAML scene configuration validated by the
                switch platform schema.

        Returns:
            The created entry, or an abort when the scene was already imported
            or cannot be imported.

        """
        if not import_config:
            _LOGGER.warning("Not importing YAML animated scene: no configuration was given")
            return self.async_abort(reason=ABORT_IMPORT_INVALID)
        import_config.update({CONF_ENTITY_TYPE: ENTITY_SCENE})
        _LOGGER.debug("[async_step_import] import_config: %s", import_config)
        # The YAML name identifies the imported entry even after a UI rename.
        await self.async_set_unique_id(str(import_config.get(CONF_NAME)))
        self._abort_if_unique_id_configured()
        return await self.async_step_scene(user_input=import_config, yaml_import=True)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options callback."""
        return AnimatedScenesOptionsFlowHandler(config_entry)


class AnimatedScenesOptionsFlowHandler(OptionsFlow):
    """Handle scene options while storing updates back into config entry data."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize."""
        self.config = config_entry
        self._data = dict(config_entry.data)
        rgb_dict = self._data.get(CONF_COLOR_RGB_DICT, {})
        self._data[CONF_COLOR_RGB_DICT] = copy.deepcopy(rgb_dict)
        self._rgb_ui_color_keys = list(rgb_dict)
        self._rgb_ui_color_values = list(rgb_dict.values())
        self._rgb_ui_color_max = len(self._rgb_ui_color_keys)
        self._rgb_ui_color_index = 0
        self._extracted_summary = ""

    async def _async_stop_previous_animation_if_renamed(self, previous_name: str | None) -> None:
        """Stop an active scene using the name captured before a rename.

        Args:
            previous_name: Scene name stored before the options update.

        """
        new_name = self._data.get(CONF_NAME)
        manager = get_manager(self.hass)
        if (
            manager
            and previous_name
            and previous_name != new_name
            and previous_name in manager.animations
        ):
            await manager.stop_by_name(previous_name)

    def _async_save_entry(self) -> None:
        """Store the edited scene data and keep the entry title in sync.

        A YAML-imported entry created before imports recorded their YAML name
        keeps that name in its title, so it is recorded as the unique id before
        a rename overwrites the title. This keeps the YAML scene from being
        imported again on the next restart.
        """
        update: dict[str, Any] = {
            "data": self._data,
            "options": self.config.options,
            "title": self._data[CONF_NAME],
        }
        if (
            self.config.source == SOURCE_IMPORT
            and self.config.unique_id is None
            and not any(
                entry.unique_id == self.config.title
                for entry in self.hass.config_entries.async_entries(DOMAIN)
            )
        ):
            update["unique_id"] = self.config.title
        self.hass.config_entries.async_update_entry(self.config, **update)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if self._data.get(CONF_ENTITY_TYPE, ENTITY_SCENE) == ENTITY_ACTIVITY_SENSOR:
            return self.async_abort(reason=ABORT_ACTIVITY_SENSOR_NO_OPTIONS)
        return await self.async_step_scene(user_input=user_input)

    async def async_step_scene(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the scene options step in the options flow.

        Validate and normalize the provided options and either proceed to
        color configuration steps or update the entry data.
        """
        errors: dict[str, Any] = {}

        # Defaults
        defaults = {CONF_ICON: DEFAULT_ICON, **SCENE_DEFAULTS}

        if user_input is not None:
            self._data.update(user_input)
            self._data[CONF_NAME] = str(self._data[CONF_NAME]).strip()
            self._data.update({CONF_ENTITY_TYPE: ENTITY_SCENE})
            if not self._data[CONF_NAME]:
                errors["base"] = ERROR_SCENE_NAME_BLANK
            elif scene_name_exists(self.hass, self._data[CONF_NAME], self.config.entry_id):
                errors["base"] = ERROR_SCENE_NAME_EXISTS
            else:
                try:
                    self._data = normalize_scene_input(self._data)
                except vol.Invalid as err:
                    errors["base"] = str(err)
            for k, v in defaults.items():
                self._data.setdefault(k, v)
            if not errors:
                return await self._async_next_color_step()

        return self.async_show_form(
            step_id="scene",
            data_schema=_build_schema(user_input, self._data, options_flow=True),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
            description_placeholders={"scene_name": self._data[CONF_NAME]},
        )

    async def _async_next_color_step(self) -> ConfigFlowResult:
        """Continue to the color step selected on the scene form.

        Returns:
            The next options-flow result for RGB UI, YAML, or image extraction.
        """
        mode = self._data.get(CONF_COLOR_SELECTOR_MODE, COLOR_SELECTOR_RGB_UI)
        if mode == COLOR_SELECTOR_RGB_UI:
            return await self.async_step_color_rgb_ui()
        if mode == COLOR_SELECTOR_IMAGE:
            return await self.async_step_color_image()
        return await self.async_step_color_yaml()

    async def async_step_color_image(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Extract scene colors from an uploaded image, then review them as YAML.

        Args:
            user_input: Submitted image and extraction options, if any.

        Returns:
            The next options-flow result for the image form or YAML review.
        """
        errors: dict[str, Any] = {}
        if user_input is not None:
            colors, error = await _async_extract_uploaded_colors(self.hass, user_input)
            if error or colors is None:
                errors["base"] = error or ERROR_IMAGE_ANALYSIS_FAILED
            else:
                self._data[CONF_COLORS] = colors
                self._data[CONF_COLOR_RGB_DICT] = {}
                self._data[CONF_COLOR_SELECTOR_MODE] = COLOR_SELECTOR_YAML
                self._extracted_summary = extracted_color_summary(colors)
                return await self.async_step_color_yaml()
        return self.async_show_form(
            step_id="color_image",
            data_schema=_build_color_image_schema(user_input, IMAGE_COLOR_DEFAULTS),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
        )

    async def async_step_color_yaml(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle color configuration in YAML mode within the options flow.

        Args:
            user_input: Submitted YAML color configuration, if any.

        Returns:
            The next options-flow result for validation, form display, or entry update.

        """
        errors: dict[str, Any] = {}

        if user_input is not None:
            self._data.update(user_input)
            if error := _validate_color_yaml_data(self._data):
                errors["base"] = error
            if not errors and scene_name_exists(
                self.hass, self._data[CONF_NAME], self.config.entry_id
            ):
                errors["base"] = ERROR_SCENE_NAME_EXISTS
            if not errors:
                self._data.update({CONF_COLOR_RGB_DICT: {}})
                previous_name = self.config.data.get(CONF_NAME)
                self._async_save_entry()
                await self._async_stop_previous_animation_if_renamed(previous_name)
                await self.hass.config_entries.async_reload(self.config.entry_id)
                return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="color_yaml",
            data_schema=_build_color_yaml_schema(user_input, self._data),  # type: ignore[arg-type, unused-ignore]
            errors=errors,
            description_placeholders=_color_yaml_placeholders(self._extracted_summary),
        )

    async def async_step_color_rgb_ui(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle color configuration using the RGB UI selectors in options."""
        errors: dict[str, Any] = {}

        if self._rgb_ui_color_index + 1 <= self._rgb_ui_color_max:
            color_data = copy.deepcopy(self._rgb_ui_color_values[self._rgb_ui_color_index])
        else:
            color_data = {}

        if user_input is not None:
            color_data.update(user_input)
            if error := _normalize_rgb_ui_color_input(color_data):
                errors["base"] = error
            if not errors:
                color_key = (
                    self._rgb_ui_color_keys[self._rgb_ui_color_index]
                    if self._rgb_ui_color_index + 1 <= self._rgb_ui_color_max
                    else uuid.random_uuid_hex()
                )
                color_rgb_dict = {
                    **self._data.get(CONF_COLOR_RGB_DICT, {}),
                    color_key: color_data,
                }
                if self._rgb_ui_color_index + 1 < self._rgb_ui_color_max or color_data.get(
                    CONF_COLOR_ADD_COLOR, False
                ):
                    self._data[CONF_COLOR_RGB_DICT] = color_rgb_dict
                    self._rgb_ui_color_index += 1
                    return await self.async_step_color_rgb_ui()
                # Commit only after validation so a rejected color is not kept on retry.
                candidate_data = {
                    **self._data,
                    CONF_COLORS: {},
                    CONF_COLOR_RGB_DICT: clean_color_rgb_dict(color_rgb_dict),
                }
                if not candidate_data[CONF_COLOR_RGB_DICT]:
                    errors["base"] = ERROR_COLORS_IS_BLANK
                elif error := _validate_rgb_ui_runtime_data(candidate_data):
                    errors["base"] = error
                elif scene_name_exists(self.hass, candidate_data[CONF_NAME], self.config.entry_id):
                    errors["base"] = ERROR_SCENE_NAME_EXISTS
                if not errors:
                    self._data = candidate_data
                    previous_name = self.config.data.get(CONF_NAME)
                    self._async_save_entry()
                    await self._async_stop_previous_animation_if_renamed(previous_name)
                    await self.hass.config_entries.async_reload(self.config.entry_id)
                    return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="color_rgb_ui",
            data_schema=_build_color_rgb_ui_schema(  # type: ignore[arg-type, unused-ignore]
                user_input,
                color_data,
                options_flow=True,
                is_last_color=(self._rgb_ui_color_index + 1 >= self._rgb_ui_color_max),
            ),
            errors=errors,
            description_placeholders={
                "component_color_config_url": COMPONENT_COLOR_CONFIG_URL,
                "color_count": str(self._rgb_ui_color_index + 1),
                # Added colors extend the stored list, so never show "#2 of 1".
                "color_max": str(max(self._rgb_ui_color_max, self._rgb_ui_color_index + 1)),
            },
        )
