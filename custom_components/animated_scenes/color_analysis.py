"""Extract prominent scene colors from an image.

The algorithm follows the approach from
https://github.com/chazzu/hass-animated-scenes/issues/39:

1. Resize the image so clustering stays cheap.
2. Quantize to more clusters than requested.
3. Drop colors that are too dark or desaturated in HSV.
4. Keep the most prominent remaining colors and sort them by hue.

Pillow's median-cut quantizer is used instead of scikit-learn so the
integration does not need extra scientific packages. Home Assistant
already depends on Pillow.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import colorsys
from pathlib import Path
import sys
from typing import Any, TextIO

from PIL import Image, ImageDraw, UnidentifiedImageError

from .const import (
    CONF_COLOR,
    CONF_COLOR_ONE_CHANGE_PER_TICK,
    CONF_COLOR_RGB,
    CONF_COLOR_TYPE,
    CONF_COLOR_WEIGHT,
    DEFAULT_MIN_SATURATION,
    DEFAULT_MIN_VALUE,
    DEFAULT_NUM_COLORS,
    ERROR_IMAGE_ANALYSIS_FAILED,
    ERROR_IMAGE_NOT_ENOUGH_COLORS,
    NUM_COLORS_MAX,
    NUM_COLORS_MIN,
)

ANALYSIS_SIZE = 150
MAX_PALETTE_SIZE = 256
PREVIEW_WIDTH = 500
PREVIEW_HEIGHT = 100


class ColorAnalysisError(ValueError):
    """Raised when an image cannot be turned into scene colors."""

    def __init__(self, message: str, reason: str = ERROR_IMAGE_ANALYSIS_FAILED) -> None:
        """Initialize the error with a translation key.

        Args:
            message: Human-readable explanation.
            reason: Config-flow / service translation key for the failure.
        """
        super().__init__(message)
        self.reason = reason


def extract_colors_from_image(
    image_path: Path | str,
    num_colors: int = DEFAULT_NUM_COLORS,
    min_value: int = DEFAULT_MIN_VALUE,
    min_saturation: int = DEFAULT_MIN_SATURATION,
) -> list[dict[str, Any]]:
    """Return weighted RGB scene colors extracted from ``image_path``.

    Args:
        image_path: Path to a raster image readable by Pillow.
        num_colors: Maximum number of colors to return.
        min_value: Minimum HSV value (0-100) a color must have to be kept.
        min_saturation: Minimum HSV saturation (0-100) a color must have.

    Returns:
        Color mappings in the YAML format used by Animated Scenes.

    Raises:
        ColorAnalysisError: If the image cannot be read or no colors pass
            the HSV filter.
    """
    if num_colors < NUM_COLORS_MIN or num_colors > NUM_COLORS_MAX:
        raise ColorAnalysisError(
            f"Number of colors must be between {NUM_COLORS_MIN} and {NUM_COLORS_MAX}"
        )
    image = _load_rgb_image(Path(image_path))
    image = image.resize((ANALYSIS_SIZE, ANALYSIS_SIZE), Image.Resampling.LANCZOS)

    filtered: list[dict[str, Any]] = []
    palette_size = min(max(num_colors * 3, num_colors), MAX_PALETTE_SIZE)
    while palette_size <= MAX_PALETTE_SIZE:
        filtered = _colors_from_quantized_image(
            image,
            palette_size=palette_size,
            min_value=min_value,
            min_saturation=min_saturation,
        )
        if len(filtered) >= num_colors:
            break
        next_size = min(palette_size + num_colors, MAX_PALETTE_SIZE)
        if next_size == palette_size:
            break
        palette_size = next_size

    if not filtered:
        raise ColorAnalysisError(
            "No colors passed the brightness and saturation filters. "
            "Try a more colorful image or lower the minimum value/saturation.",
            reason=ERROR_IMAGE_NOT_ENOUGH_COLORS,
        )

    selected = filtered[:num_colors]
    selected.sort(key=lambda color: _rgb_to_hsv(color[CONF_COLOR])[0])
    return selected


def format_colors_as_yaml(colors: Sequence[dict[str, Any]]) -> str:
    """Return YAML for an Animated Scenes color list.

    Args:
        colors: Color mappings produced by ``extract_colors_from_image``.

    Returns:
        A YAML string matching the integration's color configuration.
    """
    lines: list[str] = []
    for color_info in colors:
        lines.append(f"- {CONF_COLOR_TYPE}: {color_info[CONF_COLOR_TYPE]}")
        lines.append(f"  {CONF_COLOR}:")
        lines.extend(f"    - {value}" for value in color_info[CONF_COLOR])
        lines.append(f"  {CONF_COLOR_ONE_CHANGE_PER_TICK}: true")
        lines.append(f"  {CONF_COLOR_WEIGHT}: {color_info[CONF_COLOR_WEIGHT]:.2f}")
    return "\n".join(lines)


def create_color_block_image(
    colors: Sequence[dict[str, Any]], output_image_path: Path | str
) -> None:
    """Write a preview image of color blocks sized by weight.

    Args:
        colors: Color mappings produced by ``extract_colors_from_image``.
        output_image_path: Destination path for the PNG preview.

    Raises:
        ColorAnalysisError: If ``colors`` is empty.
    """
    if not colors:
        raise ColorAnalysisError("Cannot create a preview from an empty color list")
    total_weight = sum(float(color_info[CONF_COLOR_WEIGHT]) for color_info in colors)
    if total_weight <= 0:
        raise ColorAnalysisError("Cannot create a preview when all color weights are 0")

    block_image = Image.new("RGB", (PREVIEW_WIDTH, PREVIEW_HEIGHT))
    draw = ImageDraw.Draw(block_image)
    current_x = 0
    for index, color_info in enumerate(colors):
        if index == len(colors) - 1:
            block_width = PREVIEW_WIDTH - current_x
        else:
            block_width = int((float(color_info[CONF_COLOR_WEIGHT]) / total_weight) * PREVIEW_WIDTH)
        color = tuple(int(value) for value in color_info[CONF_COLOR])
        draw.rectangle([current_x, 0, current_x + block_width, PREVIEW_HEIGHT], fill=color)
        current_x += block_width
    Path(output_image_path).parent.mkdir(parents=True, exist_ok=True)
    block_image.save(output_image_path)


def extracted_color_summary(colors: Sequence[dict[str, Any]]) -> str:
    """Return a short hex summary of extracted colors for UI placeholders.

    Args:
        colors: Color mappings produced by ``extract_colors_from_image``.

    Returns:
        A human-readable summary, or an empty string when there are no colors.
    """
    if not colors:
        return ""
    swatches = ", ".join(
        f"#{int(color[CONF_COLOR][0]):02x}"
        f"{int(color[CONF_COLOR][1]):02x}"
        f"{int(color[CONF_COLOR][2]):02x}"
        for color in colors
    )
    return f"\n\nExtracted {len(colors)} colors from the image: {swatches}"


def _load_rgb_image(image_path: Path) -> Image.Image:
    """Open an image and convert it to RGB.

    Args:
        image_path: Path to the source image.

    Returns:
        An RGB Pillow image.

    Raises:
        ColorAnalysisError: If the file cannot be opened as an image.
    """
    try:
        with Image.open(image_path) as image:
            image.load()
            if image.mode in {"RGBA", "LA"}:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[3])
                return background
            return image.convert("RGB")
    except FileNotFoundError as err:
        raise ColorAnalysisError(f"Image not found: {image_path}") from err
    except (OSError, UnidentifiedImageError, ValueError) as err:
        raise ColorAnalysisError(f"Could not read image: {image_path}") from err


def _colors_from_quantized_image(
    image: Image.Image,
    palette_size: int,
    min_value: int,
    min_saturation: int,
) -> list[dict[str, Any]]:
    """Quantize ``image`` and return HSV-filtered scene colors by weight.

    Args:
        image: RGB source image, already resized.
        palette_size: Number of median-cut clusters to request.
        min_value: Minimum HSV value (0-100).
        min_saturation: Minimum HSV saturation (0-100).

    Returns:
        Filtered colors sorted by descending weight.
    """
    quantized = image.quantize(
        colors=palette_size,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    palette = quantized.getpalette()
    counts = quantized.getcolors()
    if palette is None or counts is None:
        return []

    total_pixels = max(sum(count for count, _index in counts), 1)
    colors: list[dict[str, Any]] = []
    for count, index in counts:
        if not isinstance(index, int):
            continue
        base = index * 3
        rgb = [int(palette[base]), int(palette[base + 1]), int(palette[base + 2])]
        _hue, saturation, value = _rgb_to_hsv(rgb)
        if value * 100 < min_value or saturation * 100 < min_saturation:
            continue
        weight = round(count / total_pixels * 100, 2)
        if weight <= 0:
            continue
        colors.append(
            {
                CONF_COLOR_TYPE: CONF_COLOR_RGB,
                CONF_COLOR: rgb,
                CONF_COLOR_ONE_CHANGE_PER_TICK: True,
                CONF_COLOR_WEIGHT: weight,
            }
        )
    colors.sort(key=lambda color: float(color[CONF_COLOR_WEIGHT]), reverse=True)
    return colors


def _rgb_to_hsv(color: Sequence[int]) -> tuple[float, float, float]:
    """Convert an 8-bit RGB triple to HSV.

    Args:
        color: Sequence of red, green, and blue values from 0 to 255.

    Returns:
        Hue, saturation, and value in the 0-1 range used by ``colorsys``.
    """
    red, green, blue = (value / 255.0 for value in color)
    return colorsys.rgb_to_hsv(red, green, blue)


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Parse command-line arguments for the color extraction helper.

    Args:
        argv: Command-line arguments, not including the program name.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Extract prominent colors from an image and print Animated Scenes YAML. "
            "Based on the script shared in GitHub issue 39."
        )
    )
    parser.add_argument("image_path", type=Path, help="Path to the image to analyze")
    parser.add_argument(
        "num_colors",
        nargs="?",
        type=int,
        default=DEFAULT_NUM_COLORS,
        help=f"Number of colors to extract (default: {DEFAULT_NUM_COLORS})",
    )
    parser.add_argument(
        "--min-value",
        type=int,
        default=DEFAULT_MIN_VALUE,
        help=f"Minimum HSV value 0-100 (default: {DEFAULT_MIN_VALUE})",
    )
    parser.add_argument(
        "--min-saturation",
        type=int,
        default=DEFAULT_MIN_SATURATION,
        help=f"Minimum HSV saturation 0-100 (default: {DEFAULT_MIN_SATURATION})",
    )
    parser.add_argument(
        "--preview",
        type=Path,
        default=Path("color_blocks.png"),
        help="Where to write the weighted color-block preview PNG",
    )
    parser.add_argument(
        "--no-preview",
        action="store_true",
        help="Do not write a preview image",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, stdout: TextIO | None = None) -> int:
    """Run color extraction as a command-line tool.

    Args:
        argv: Command-line arguments without the program name. Defaults to
            ``sys.argv[1:]``.
        stdout: Stream to write YAML to. Defaults to ``sys.stdout``.

    Returns:
        Process exit code. ``0`` on success, ``1`` on a user-facing error.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    output = sys.stdout if stdout is None else stdout
    try:
        colors = extract_colors_from_image(
            args.image_path,
            num_colors=args.num_colors,
            min_value=args.min_value,
            min_saturation=args.min_saturation,
        )
    except ColorAnalysisError as err:
        sys.stderr.write(f"{err}\n")
        return 1
    output.write(format_colors_as_yaml(colors) + "\n")
    if not args.no_preview:
        create_color_block_image(colors, args.preview)
        output.write(f"Color block image saved to {args.preview}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
