"""Tests for image color extraction."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from PIL import Image
import pytest

from custom_components.animated_scenes.color_analysis import (
    ColorAnalysisError,
    create_color_block_image,
    extract_colors_from_image,
    extracted_color_summary,
    format_colors_as_yaml,
    main,
)
from custom_components.animated_scenes.const import (
    CONF_COLOR,
    CONF_COLOR_ONE_CHANGE_PER_TICK,
    CONF_COLOR_RGB,
    CONF_COLOR_TYPE,
    CONF_COLOR_WEIGHT,
    ERROR_IMAGE_NOT_ENOUGH_COLORS,
    NUM_COLORS_MAX,
)


def _write_rgb_blocks(path: Path, blocks: list[tuple[tuple[int, int, int], int]]) -> None:
    """Write a 150x150 image of vertical color blocks.

    Args:
        path: Destination image path.
        blocks: ``(rgb, width)`` pairs. Widths must sum to 150.
    """
    image = Image.new("RGB", (150, 150))
    left = 0
    for color, width in blocks:
        for x in range(left, left + width):
            for y in range(150):
                image.putpixel((x, y), color)
        left += width
    image.save(path)


def test_extract_colors_from_primary_blocks(tmp_path: Path) -> None:
    """Keep the most prominent vivid colors and sort them by hue."""
    image_path = tmp_path / "primaries.png"
    _write_rgb_blocks(
        image_path,
        [
            ((255, 0, 0), 75),
            ((0, 255, 0), 45),
            ((0, 0, 255), 30),
        ],
    )

    colors = extract_colors_from_image(image_path, num_colors=3)

    assert len(colors) == 3
    rgb_values = [tuple(color[CONF_COLOR]) for color in colors]
    assert rgb_values[0][0] > 200 and rgb_values[0][1] < 40 and rgb_values[0][2] < 40
    assert rgb_values[1][1] > 200 and rgb_values[1][0] < 40 and rgb_values[1][2] < 40
    assert rgb_values[2][2] > 200 and rgb_values[2][0] < 40 and rgb_values[2][1] < 40
    assert all(color[CONF_COLOR_TYPE] == CONF_COLOR_RGB for color in colors)
    assert all(color[CONF_COLOR_ONE_CHANGE_PER_TICK] is True for color in colors)
    assert (
        colors[0][CONF_COLOR_WEIGHT] > colors[1][CONF_COLOR_WEIGHT] > colors[2][CONF_COLOR_WEIGHT]
    )


def test_extract_colors_filters_dark_and_gray(tmp_path: Path) -> None:
    """Reject images that only contain dark or desaturated pixels."""
    image_path = tmp_path / "gray.png"
    Image.new("RGB", (150, 150), (20, 20, 20)).save(image_path)

    with pytest.raises(ColorAnalysisError) as err:
        extract_colors_from_image(image_path, num_colors=3)

    assert err.value.reason == ERROR_IMAGE_NOT_ENOUGH_COLORS


def test_extract_colors_rejects_missing_file(tmp_path: Path) -> None:
    """Raise a color-analysis error when the image path does not exist."""
    with pytest.raises(ColorAnalysisError, match="Image not found"):
        extract_colors_from_image(tmp_path / "missing.png")


def test_extract_colors_rejects_invalid_count(tmp_path: Path) -> None:
    """Reject a requested color count outside the supported range."""
    image_path = tmp_path / "red.png"
    Image.new("RGB", (10, 10), (255, 0, 0)).save(image_path)

    with pytest.raises(ColorAnalysisError, match="Number of colors"):
        extract_colors_from_image(image_path, num_colors=NUM_COLORS_MAX + 1)


def test_format_and_summary_helpers() -> None:
    """Format extracted colors as YAML and a hex summary."""
    colors = [
        {
            CONF_COLOR_TYPE: CONF_COLOR_RGB,
            CONF_COLOR: [255, 0, 0],
            CONF_COLOR_ONE_CHANGE_PER_TICK: True,
            CONF_COLOR_WEIGHT: 60.5,
        },
        {
            CONF_COLOR_TYPE: CONF_COLOR_RGB,
            CONF_COLOR: [0, 0, 255],
            CONF_COLOR_ONE_CHANGE_PER_TICK: True,
            CONF_COLOR_WEIGHT: 39.5,
        },
    ]

    yaml_text = format_colors_as_yaml(colors)
    summary = extracted_color_summary(colors)

    assert "- color_type: rgb_color" in yaml_text
    assert "weight: 60.50" in yaml_text
    assert summary == "\n\nExtracted 2 colors from the image: #ff0000, #0000ff"
    assert extracted_color_summary([]) == ""


def test_create_color_block_image_and_cli(tmp_path: Path) -> None:
    """Write a preview PNG and print YAML from the command-line helper."""
    image_path = tmp_path / "sunset.png"
    preview_path = tmp_path / "preview.png"
    _write_rgb_blocks(
        image_path,
        [
            ((255, 80, 0), 90),
            ((80, 0, 255), 60),
        ],
    )
    stdout = StringIO()

    exit_code = main(
        [str(image_path), "2", "--preview", str(preview_path)],
        stdout=stdout,
    )

    output = stdout.getvalue()
    assert exit_code == 0
    assert "color_type: rgb_color" in output
    assert preview_path.is_file()
    assert Image.open(preview_path).size == (500, 100)


def test_cli_reports_analysis_errors(tmp_path: Path) -> None:
    """Return a non-zero exit code when the CLI cannot analyze an image."""
    stdout = StringIO()

    exit_code = main([str(tmp_path / "missing.png"), "3", "--no-preview"], stdout=stdout)

    assert exit_code == 1
    assert stdout.getvalue() == ""


def test_create_color_block_image_rejects_empty_colors(tmp_path: Path) -> None:
    """Refuse to write a preview when there are no colors."""
    with pytest.raises(ColorAnalysisError, match="empty color list"):
        create_color_block_image([], tmp_path / "empty.png")


def test_create_color_block_image_rejects_zero_weights(tmp_path: Path) -> None:
    """Refuse to write a preview when every color has zero weight."""
    with pytest.raises(ColorAnalysisError, match="weights are 0"):
        create_color_block_image(
            [
                {
                    CONF_COLOR_TYPE: CONF_COLOR_RGB,
                    CONF_COLOR: [255, 0, 0],
                    CONF_COLOR_WEIGHT: 0,
                }
            ],
            tmp_path / "zero.png",
        )


def test_extract_colors_reads_rgba_and_invalid_files(tmp_path: Path) -> None:
    """Composite transparent images onto white and reject non-image files."""
    rgba_path = tmp_path / "rgba.png"
    Image.new("RGBA", (40, 40), (255, 0, 0, 255)).save(rgba_path)
    colors = extract_colors_from_image(rgba_path, num_colors=2)
    assert colors[0][CONF_COLOR][0] > 200

    junk_path = tmp_path / "not-an-image.png"
    junk_path.write_text("not an image", encoding="utf-8")
    with pytest.raises(ColorAnalysisError, match="Could not read image"):
        extract_colors_from_image(junk_path)


def test_extract_colors_retries_when_fewer_than_requested(tmp_path: Path) -> None:
    """Keep retrying with a larger palette when few colors survive filtering."""
    image_path = tmp_path / "two.png"
    _write_rgb_blocks(image_path, [((255, 0, 0), 90), ((0, 0, 255), 60)])

    colors = extract_colors_from_image(image_path, num_colors=8)

    assert 1 <= len(colors) <= 8
