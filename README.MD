# Animated Scenes

[![Integration Usage][integration-usage-shield]][integration-usage]

[![GitHub Downloads][downloads-shield]][releases]
[![GitHub Latest Downloads][downloads-latest-shield]][releases]
[![GitHub Release][releases-shield]][releases]
[![GitHub Release Date][release-date-shield]][releases]
[![GitHub Activity][commits-shield]][commits]
[![Coverage][coverage-shield]][coverage]
[![License][license-shield]](LICENSE)
[![hacs][hacsbadge]][hacs]

Animated Scenes is a custom Home Assistant integration for creating light animations that you can turn on and off like switches.

Each animated scene can:

- Save the current light state before the animation starts.
- Restore lights when the animation stops.
- Add or remove lights while an animation is running.
- Let higher-priority animations take control when multiple animations include the same light.

Animated scenes are not Home Assistant scene entities. They are switch entities that start and stop an animation.

## HACS Installation

1. In HACS, add this custom repository:

   ```text
   https://github.com/chazzu/hass-animated-scenes
   ```

1. Download Animated Scenes from HACS.
1. Restart Home Assistant.
1. Go to **Settings > Devices & Services**.
1. Select **Add Integration**.
1. Search for **Animated Scenes**.

## Create An Animated Scene

1. Go to **Settings > Devices & Services**.
1. Open **Animated Scenes**.
1. Select **Add Device**.
1. If asked to choose, select **Create a New Animated Scene**. (This menu only appears until an activity sensor exists.)
1. Fill in the scene options and select the lights to animate.
1. Choose a color selector mode:
   - **Use RGB Selectors** for simple RGB color selection in the Home Assistant UI.
   - **Configure via YAML** for advanced color types such as RGBW, RGBWW, XY, HS, and color temperature.
   - **Extract colors from an image** to build a palette from a photo, then review and edit the YAML on the next step.
1. Submit the color step to create the switch. In the RGB selector step, check **Add Another Color** and submit to add more colors before finishing.

The integration creates one switch entity per animated scene. Turning that switch on starts the animation. Turning it off stops the animation.

To edit a scene later, open the scene entry from **Settings > Devices & Services > Animated Scenes** and use **Configure**.

## Scene Options

| Option | What it does |
| --- | --- |
| `name` | The scene name. This is also the animation name used by services. |
| `priority` | Higher-priority animations win when multiple animations want the same light. Any whole number from `-1,000,000,000` to `1,000,000,000`. |
| `transition` | How long each light transition takes, in seconds. |
| `change_frequency` | How many seconds to wait between changes. Use a number or a range like `[2, 5]`, from `0.1` to `3600`. Use `0` to change the lights once and then stop. A range starting at `0` starts at `0.1` instead. |
| `change_amount` | How many lights change each tick. Use a number, a range like `[1, 3]`, or `all`. |
| `include_off` | When enabled, lights that are off are included in the animation and turned on. When disabled, off lights are skipped. Existing scenes and service calls may still use `ignore_off`; that name continues to work and means the same thing. |
| `restore` | Restore previous light state when the animation ends. |
| `restore_power` | Turn lights that were originally off back off when restoring. |
| `change_sequence` | Use colors in the listed order instead of choosing randomly. |
| `brightness` | Brightness used only when `animate_brightness` is off. Use a single number from `0` to `255`. When `animate_brightness` is on, each color's own `brightness` is used instead (255 if the color has none). |
| `animate_brightness` | Continue changing brightness while the animation runs. |
| `animate_color` | Continue changing colors while the animation runs. |
| `lights` | The lights included in the animation. |

For fractional frequency and transition ranges, sampled times are rounded to tenths of a second and kept within the configured bounds.

Set `change_frequency: 0` to change the lights once and then stop. Normal restore settings still apply: with `restore: true`, the lights immediately return to their previous settings, and `restore_power` controls whether lights that were off turn back off. Set `restore: false` to keep the new colors.

When a higher-priority scene stops, or a higher-priority one-shot scene (`change_frequency: 0`) finishes, the light is handed back to the lower-priority running scene, which requests its color immediately. For each light, Animated Scenes waits for the previous light service call to finish before applying a handoff or restore. While a call is pending, periodic updates for that light are skipped. If the call is still pending after 30 seconds, Animated Scenes logs one warning with the light’s entity ID and continues waiting. If the light is off and the returning scene has `include_off: false`, it stays off. On the next turn-on, the returning scene applies its handoff color once, even when `animate_color` is disabled.

## Color Configuration

For simple RGB animations, use the **Use RGB Selectors** color mode. You can add multiple colors (check **Add Another Color**) and set each color's brightness, weight, nearby-color behavior, and one-change-per-tick behavior from the UI.

### YAML

Use **Extract colors from an image** to upload a photo. The integration finds the most prominent colors, drops those that are too dark or gray (HSV value below 50 or saturation below 30 by default), and keeps the requested number of remaining colors sorted by hue. Weights reflect how much of the image each color covered. You can edit the resulting YAML before saving.

Use **Configure via YAML** when you need a color format other than RGB or want to paste a complete color list.

Each YAML color item supports these optional fields:

```yaml
weight: 10
brightness: [70, 255]
one_change_per_tick: true
nearby_colors: 0
```

| Field | What it does |
| --- | --- |
| `weight` | Higher values make that color more likely to be selected. |
| `brightness` | A brightness value from `0` to `255`, or a range like `[70, 255]`. |
| `one_change_per_tick` | The first update of a light always applies the color. Once a light has used a color with this option, it keeps the behavior for the rest of the animation, even if later updates pick other colors. After that, about half of that light's updates change only its brightness, using this color's `brightness` (even when `animate_brightness` is off), and keep the current color. The other updates pick a color as usual. |
| `nearby_colors` | For RGB, RGBW, RGBWW, HS, XY, and color temperature colors, choose a nearby color instead of the exact color. Use `0` to disable, or `1` through `10` to increase the variation. |

<details>
<summary>Color format examples</summary>

### RGB

```yaml
- color_type: rgb_color
  color: [255, 0, 0]
  brightness: [70, 255]
  weight: 10
```

### RGBW

```yaml
- color_type: rgbw_color
  color: [255, 0, 0, 0]
```

### RGBWW

```yaml
- color_type: rgbww_color
  color: [255, 0, 0, 0, 0]
```

### XY

```yaml
- color_type: xy_color
  color: [0.3127, 0.3291]
```

### HS

```yaml
- color_type: hs_color
  color: [200.0, 75.0]
```

### Color Temperature

```yaml
- color_type: color_temp_kelvin
  color: 4500
```

### Example Color List

```yaml
- color_type: rgb_color
  color: [247, 95, 28]
  one_change_per_tick: true
- color_type: rgb_color
  color: [255, 154, 0]
  one_change_per_tick: true
  weight: 5
- color_type: rgb_color
  color: [136, 30, 228]
  one_change_per_tick: true
- color_type: rgb_color
  color: [133, 226, 31]
  one_change_per_tick: true
```

</details>

## Use Animated Scenes In Automations

For most dashboards, voice assistants, and automations, use the animated scene switch directly.

Example:

```yaml
alias: Start spooky lights at sunset
mode: single
triggers:
  - trigger: sun
    event: sunset
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.animated_scenes_spooky
```

You can also call Animated Scenes services directly when you want to build an animation dynamically from an automation.

## Services

Animated Scenes provides these services:

- `animated_scenes.start_animation`
- `animated_scenes.stop_animation`
- `animated_scenes.remove_lights`
- `animated_scenes.add_lights_to_animation`
- `animated_scenes.extract_colors_from_image`

### Start An Animation

```yaml
action: animated_scenes.start_animation
data:
  name: Spooky
  lights:
    - light.living_room_1
    - light.living_room_2
  change_frequency: 1
  change_amount: all
  transition: 1
  colors:
    - color_type: rgb_color
      color: [255, 0, 0]
      brightness: [70, 255]
```

The `name` is the animation ID. Use the same name to stop it later.

`start_animation` and new UI scenes share the same defaults: `priority: 100`, `restore_power: true`, and `change_amount: 1`. Existing scenes keep their saved values.

A color without its own `brightness` uses 255. When `animate_brightness` is off, the top-level `brightness` (a single number) applies; a range is ignored in that mode.

### Stop An Animation

```yaml
action: animated_scenes.stop_animation
data:
  name: Spooky
```

### Remove Lights From Animations

Use `remove_lights` when you want to take manual control of lights that are currently animated.

```yaml
action: animated_scenes.remove_lights
data:
  lights:
    - light.living_room_1
    - light.living_room_2
  skip_restore: true
```

Removing a light discards scene color changes still waiting to be sent to it. A call already running on the light can still finish. If `skip_restore` is true, the integration also skips restoring the light to its pre-animation state.

### Add Lights To A Running Animation

Add lights by animation name:

```yaml
action: animated_scenes.add_lights_to_animation
data:
  name: Spooky
  lights:
    - light.living_room_3
```

Or add lights by selecting an Animated Scenes switch:

```yaml
action: animated_scenes.add_lights_to_animation
data:
  animated_scene_switch: switch.animated_scenes_spooky
  lights:
    - light.living_room_3
```

Use either `name` or `animated_scene_switch`, not both.

### Extract Colors From An Image

`extract_colors_from_image` analyzes a photo and returns a color list in the same YAML shape as `start_animation`. Relative paths are resolved from the Home Assistant config directory. Capture the response in an automation to start a scene from the palette:

```yaml
action: animated_scenes.extract_colors_from_image
data:
  image_path: www/sunset.jpg
  num_colors: 8
response_variable: palette
```

```yaml
action: animated_scenes.start_animation
data:
  name: Sunset
  lights:
    - light.living_room_1
  colors: "{{ palette.colors }}"
```

You can also run the analyzer from a checkout of this repository:

```bash
python -m custom_components.animated_scenes.color_analysis ./sunset.jpg 8
```

That prints YAML and writes `color_blocks.png`, a weighted preview of the extracted colors.

## Validation Limits

Animated Scenes validates UI configuration and service calls before starting an animation.

| Field | Allowed values |
| --- | --- |
| `transition` | `0` to `6553` seconds, or a two-item range like `[0.5, 2]`. |
| `change_frequency` | `0` changes the lights once and then stops. Otherwise, a number or a range like `[2, 5]`, from `0.1` to `3600` seconds. A range starting at `0` starts at `0.1` instead. |
| `priority` | Any whole number from `-1,000,000,000` to `1,000,000,000`. |
| `change_amount` | An integer, a two-item range like `[1, 3]`, or `all`. Values above the active light count change every active light without replacing the saved value. |
| `brightness` | Top-level: a single number from `0` to `255`; it is used only when `animate_brightness` is off (a range is ignored). Per color: `0` to `255`, or a two-item range like `[70, 255]`. |
| `colors` | At least one color is required. In random mode (`change_sequence` off) the total color `weight` must be positive; in sequence mode, zero weights are allowed. |
| `lights` | At least one light is required. |

When a scene is reloaded, removed, or unloaded, any matching running animation is stopped and its light ownership is released.

## Activity Sensor

You can create an activity sensor from **Settings > Devices & Services > Animated Scenes > Add Device** by choosing **Create the Activity Sensor**.

The sensor state is the number of active animations. It also exposes these attributes:

- `active`: running animation names.
- `active_lights`: lights currently owned by animations.

The sensor updates when animations start, stop, or change light ownership.

Example script to stop all running animations:

```yaml
alias: Stop all Animated Scenes animations
mode: single
sequence:
  - variables:
      animations: "{{ state_attr('sensor.animated_scenes_activity_sensor', 'active') or [] }}"
  - repeat:
      for_each: "{{ animations }}"
      sequence:
        - action: animated_scenes.stop_animation
          data:
            name: "{{ repeat.item }}"
```

## Diagnostics

Animated Scenes supports Home Assistant diagnostics downloads from the integration entry. Diagnostics include redacted config-entry data and runtime counts such as active animations, active lights, and stored light states.

## Development

- Use Python 3.14. The integration requires Home Assistant 2026.3 or newer.
- Install local development dependencies with `./.venv/bin/python -m pip install --group dev -e .`.
- Run tests with `./.venv/bin/pytest`.
- Run linting and formatting checks with `./.venv/bin/prek run -a`.


[integration-usage-shield]: https://img.shields.io/badge/dynamic/json?color=41BDF5&logo=home-assistant&label=integration%20usage&suffix=%20installs&cacheSeconds=15600&url=https%3A%2F%2Fanalytics.home-assistant.io%2Fcustom_integrations.json&query=%24.animated_scenes.total&style=for-the-badge
[integration-usage]: https://analytics.home-assistant.io/custom_integrations.json
[commits-shield]: https://img.shields.io/github/last-commit/chazzu/hass-animated-scenes?style=for-the-badge
[commits]: https://github.com/chazzu/hass-animated-scenes/commits/main
[hacs]: https://hacs.xyz
[hacsbadge]: https://img.shields.io/badge/HACS-Custom-orange.svg?style=for-the-badge
[license-shield]: https://img.shields.io/github/license/chazzu/hass-animated-scenes.svg?style=for-the-badge
[downloads-latest-shield]: https://img.shields.io/github/downloads-pre/chazzu/hass-animated-scenes/latest/total?style=for-the-badge
[downloads-shield]: https://img.shields.io/github/downloads/chazzu/hass-animated-scenes/total?style=for-the-badge&label=total%20downloads
[release-date-shield]: https://img.shields.io/github/release-date/chazzu/hass-animated-scenes?display_date=published_at&style=for-the-badge
[releases-shield]: https://img.shields.io/github/v/release/chazzu/hass-animated-scenes?style=for-the-badge
[releases]: https://github.com/chazzu/hass-animated-scenes/releases
[coverage]: https://htmlpreview.github.io/?https://github.com/chazzu/hass-animated-scenes/blob/python-coverage-comment-action-data/htmlcov/index.html
[coverage-shield]: https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/chazzu/hass-animated-scenes/python-coverage-comment-action-data/endpoint.json&style=for-the-badge
